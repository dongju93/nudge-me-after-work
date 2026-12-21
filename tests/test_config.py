"""배포 설정 검증.

라즈베리파이 전환 후 DB는 Python 기본 SQLite 드라이버로 고정한다. 환경 변수에 과거
Turso/libSQL URL이나 다른 DB URL이 남아 있으면 앱이 기동 전에 실패해야 한다.
"""

import pytest
from pydantic import ValidationError

from app.config import Settings


def _settings(**overrides: str) -> Settings:
    values = {
        "ntfy_base_url": "https://ntfy.test",
        "ntfy_topic": "topic",
        "ntfy_access_token": "token",
        "webhook_base_url": "https://nudge.test",
        "webhook_token": "webhook-token",
        "admin_password": "admin-password",
    }
    values.update(overrides)
    return Settings.model_validate(values)


@pytest.mark.parametrize(
    "database_url",
    ["sqlite:///./data/nudge.db", "sqlite:////data/nudge.db", "sqlite://"],
)
def test_database_url_accepts_python_sqlite_driver(database_url: str) -> None:
    assert _settings(database_url=database_url).database_url == database_url


@pytest.mark.parametrize(
    "database_url",
    [
        "libsql://database.turso.io",
        "sqlite+libsql://database.turso.io",
        "postgresql://database.test/nudge",
        "not-a-database-url",
    ],
)
def test_database_url_rejects_non_sqlite_driver(database_url: str) -> None:
    with pytest.raises(ValidationError, match="DATABASE_URL must"):
        _settings(database_url=database_url)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", []),
        ("https://ntfy.example.com", ["https://ntfy.example.com"]),
        (
            " https://ntfy.example.com/ , http://localhost:8080,",
            ["https://ntfy.example.com", "http://localhost:8080"],
        ),
    ],
)
def test_cors_allow_origins_parses_comma_separated_env(
    monkeypatch: pytest.MonkeyPatch, raw: str, expected: list[str]
) -> None:
    """`.env`/환경 변수의 쉼표 구분 문자열을 끝 슬래시 없는 origin 목록으로 나눈다."""
    monkeypatch.setenv("CORS_ALLOW_ORIGINS", raw)
    assert _settings().cors_allow_origins == expected


def test_cors_allow_origins_defaults_to_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CORS_ALLOW_ORIGINS", raising=False)
    assert _settings().cors_allow_origins == []


@pytest.mark.parametrize("field", ["ntfy_base_url", "webhook_base_url"])
def test_base_urls_drop_trailing_slash(field: str) -> None:
    assert getattr(_settings(**{field: "https://host.test/"}), field) == (
        "https://host.test"
    )


@pytest.mark.parametrize("field", ["ntfy_base_url", "webhook_base_url"])
@pytest.mark.parametrize("value", ["host.test", "ftp://host.test", "https://"])
def test_base_urls_reject_non_http_urls(field: str, value: str) -> None:
    with pytest.raises(ValidationError, match="absolute http"):
        _settings(**{field: value})


def test_timezone_rejects_unknown_name() -> None:
    with pytest.raises(ValidationError, match="IANA"):
        _settings(timezone="Asia/Seol")


def test_trigger_grace_minutes_must_be_positive() -> None:
    with pytest.raises(ValidationError):
        Settings.model_validate(
            {
                "ntfy_base_url": "https://ntfy.test",
                "ntfy_topic": "topic",
                "ntfy_access_token": "token",
                "webhook_base_url": "https://nudge.test",
                "webhook_token": "webhook-token",
                "admin_password": "admin-password",
                "trigger_grace_minutes": 0,
            }
        )
