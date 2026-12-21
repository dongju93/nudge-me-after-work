"""애플리케이션 설정.

`.env` 파일 또는 환경 변수에서 값을 읽어 타입 검증된 `Settings` 객체로 노출한다.
pydantic-settings는 `fastapi[standard]`의 전이 의존성이므로 별도 설치가 필요 없다.
"""

from functools import lru_cache
from typing import Annotated
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError


class Settings(BaseSettings):
    """환경 설정 단일 소스.

    기본값이 없는 필드(ntfy/webhook/admin 관련)는 `.env`에 반드시 존재해야 하며,
    누락 시 앱 기동 시점에 `ValidationError`로 즉시 실패한다 — 잘못된 설정으로
    조용히 뜨는 것보다 부팅에서 터지는 편이 운영상 안전하다.
    """

    # env_file: 로컬/배포 공통으로 `.env`에서 로드. extra="ignore"는 선언하지 않은
    # 환경 변수(shell/systemd가 주입하는 것 포함)가 있어도 검증 에러 없이 무시한다.
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # 로컬 SQLite 파일. 운영 컨테이너에서는 sqlite:////data/nudge.db로 덮어쓴다.
    database_url: str = "sqlite:///./data/nudge.db"

    # ntfy 발행 대상 (F-04). base_url은 ntfy 서버 루트, topic은 구독 주제.
    ntfy_base_url: str  # 예: https://ntfy.example.com
    ntfy_topic: str
    ntfy_access_token: str  # ntfy publish용 Bearer 토큰

    # ntfy 액션 버튼이 호출할 외부 접근 가능 URL과 검증 토큰 (F-05).
    webhook_base_url: str  # 예: https://nudge.example.com
    webhook_token: str  # 버튼 요청의 Bearer 토큰(구 알림은 ?token=)과 상수 시간 비교

    # 관리 화면 HTTP Basic 인증 비밀번호 (F-08).
    admin_password: str

    # Logfire 관측 토큰. 로컬/CI/라즈베리파이에서 선택적으로 주입한다. 토큰이 없으면
    # configure가 전송하지 않도록(send_to_logfire="if-token-present") main.py에서
    # 처리하므로, 부재해도 기동은 실패하지 않는다.
    logfire_token: str | None = None

    # ntfy 웹 앱에서 버튼을 누를 때 브라우저가 webhook을 교차 출처로 호출한다. 그 웹 앱의
    # origin(scheme://host[:port], 경로 없이)을 쉼표로 나열한다. 비우면 CORS를 열지
    # 않는다 — iOS/Android ntfy 앱은 브라우저가 아니라 CORS와 무관하다.
    # NoDecode: pydantic-settings가 list 필드를 JSON으로 파싱하지 않게 하고 아래
    # validator가 쉼표 구분 문자열을 직접 나눈다(.env에 JSON을 쓰지 않아도 되게).
    cors_allow_origins: Annotated[list[str], NoDecode] = []

    # 시각 판단 기준 시간대. 모든 요일/시각 비교는 이 값으로 계산한다.
    timezone: str = "Asia/Seoul"

    # 최초 알림 트리거 유예 창(분). start_time 이후 이 시간 안에만 최초 발송한다 (F-06).
    # 0 이하면 최초 알림이 영영 발송되지 않으므로 기동 시점에 거절한다.
    trigger_grace_minutes: int = Field(default=10, ge=1)

    @field_validator("ntfy_base_url", "webhook_base_url")
    @classmethod
    def validate_base_url(cls, value: str) -> str:
        """http(s) 절대 URL만 받고 끝 슬래시를 떼어낸다.

        끝 슬래시가 남으면 버튼 URL이 `https://host//webhooks/...`가 되어 라우트가
        일치하지 않는다(404 → ntfy 앱에 버튼 실패). CSRF 검사의 호스트 앵커로도 쓰이므로
        스킴과 호스트가 있어야 한다.
        """
        value = value.strip().rstrip("/")
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError("must be an absolute http(s) URL, e.g. https://host")
        return value

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        """IANA 시간대 이름만 받는다. 오타는 첫 tick이 아니라 기동에서 실패시킨다."""
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(
                "TIMEZONE must be an IANA time zone name, e.g. Asia/Seoul."
            ) from exc
        return value

    @field_validator("cors_allow_origins", mode="before")
    @classmethod
    def split_cors_allow_origins(cls, value: object) -> object:
        """쉼표 구분 문자열을 origin 목록으로 나누고, 끝의 `/`와 빈 항목을 버린다.

        브라우저가 보내는 `Origin`에는 경로와 끝 슬래시가 없으므로, 설정값에 슬래시가
        붙어 있으면 일치하지 않아 조용히 CORS가 막힌다. 그 실수를 여기서 흡수한다.
        """
        if isinstance(value, str):
            value = value.split(",")
        if isinstance(value, list):
            return [
                origin.strip().rstrip("/")
                for origin in value
                if isinstance(origin, str) and origin.strip()
            ]
        return value

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, value: str) -> str:
        """Python 기본 SQLite 드라이버 외의 DB URL은 기동 전에 거절한다."""
        try:
            drivername = make_url(value).drivername
        except ArgumentError as exc:
            raise ValueError("DATABASE_URL must be a valid SQLite URL.") from exc

        if drivername != "sqlite":
            raise ValueError("DATABASE_URL must use the sqlite scheme.")
        return value


@lru_cache
def get_settings() -> Settings:
    """설정 싱글턴 접근자.

    `@lru_cache`로 최초 호출 시 한 번만 `.env`를 파싱하고 이후엔 캐시된 인스턴스를
    반환한다. FastAPI `Depends(get_settings)`로도 그대로 주입 가능하며, 테스트에서는
    `get_settings.cache_clear()`로 재설정한다.
    """
    return Settings()  # pyright: ignore[reportCallIssue]  # 필수 필드는 .env에서 채워짐
