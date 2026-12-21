"""테스트 공통 환경.

`app.db`는 import 시점에 `get_settings()`로 엔진을 만들고, `Settings`의 ntfy/webhook/
admin 필드는 기본값이 없다. 그래서 `.env` 없이(CI, 새 클론) `app`을 import하면 수집
단계에서 `ValidationError`로 전부 실패한다. pytest는 테스트 모듈보다 conftest를 먼저
import하므로, 여기서 필수 값을 환경 변수로 채운다.

환경 변수는 `.env`보다 우선하므로, 개발자 로컬 `.env`의 실제 ntfy 토큰이나 DB 경로가
테스트로 새어 들어오지 않는다. 개별 테스트는 지금처럼 dependency override나 명시적
`Settings(...)`로 필요한 값을 덮어쓴다.
"""

import os

_TEST_ENV = {
    # 파일을 만들지 않는 인메모리 SQLite. 테스트는 각자 엔진을 만들어 주입한다.
    "DATABASE_URL": "sqlite://",
    "NTFY_BASE_URL": "http://ntfy.test",
    "NTFY_TOPIC": "topic",
    "NTFY_ACCESS_TOKEN": "test-ntfy-token",
    "WEBHOOK_BASE_URL": "http://hook.test",
    "WEBHOOK_TOKEN": "test-webhook-token",
    "ADMIN_PASSWORD": "test-admin-password",
}
os.environ.update(_TEST_ENV)


import pytest  # noqa: E402  -- 환경 변수를 먼저 채운 뒤 import한다


@pytest.fixture(autouse=True)
def _reset_login_throttle():
    """관리자 인증 실패 기록은 프로세스 전역이라, 테스트 사이에 섞이지 않게 비운다."""
    from app.auth import login_throttle

    login_throttle.reset()
    yield
    login_throttle.reset()
