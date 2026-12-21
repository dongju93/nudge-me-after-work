# cspell:ignore ntfy
"""F-04 검증: ntfy 발행 페이로드와 재시도 정책.

실제 ntfy 대신 `httpx2.MockTransport`로 응답을 흉내내고, 재시도 백오프의
`asyncio.sleep`은 기록만 하도록 바꿔 실시간 대기 없이 검증한다.
"""

from datetime import time

import httpx2
import pytest

from app import notifier as notifier_module
from app.config import Settings
from app.models import ActionType, Rule, RuleAction
from app.notifier import Notifier, NtfyPublishError

WEBHOOK_TOKEN = "hook-secret"


def _settings() -> Settings:
    return Settings(
        ntfy_base_url="http://ntfy.test",
        ntfy_topic="topic",
        ntfy_access_token="ntfy-secret",
        webhook_base_url="https://nudge.test",
        webhook_token=WEBHOOK_TOKEN,
        admin_password="pw",
    )


def _rule() -> Rule:
    rule = Rule(
        id=7,
        name="운동",
        weekdays="mon",
        start_time=time(20, 0),
        message="운동할 시간입니다",
        cutoff_time=time(23, 0),
    )
    rule.actions = [
        RuleAction(
            id=31,
            rule_id=7,
            sort_order=0,
            label="하는중",
            action_type=ActionType.COMPLETE,
        ),
    ]
    return rule


@pytest.fixture(name="sleeps")
def sleeps_fixture(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    delays: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        delays.append(delay)

    monkeypatch.setattr(notifier_module.asyncio, "sleep", _fake_sleep)
    return delays


def _notifier(handler) -> Notifier:
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    return Notifier(client, _settings())


def test_payload_puts_webhook_token_in_header_not_url() -> None:
    """버튼 URL에는 토큰이 없고, 토큰은 Authorization 헤더로만 실린다."""
    payload = _notifier(lambda request: httpx2.Response(200))._build_payload(
        rule=_rule(), session_id=5, message="운동할 시간입니다"
    )

    assert payload["topic"] == "topic"
    assert payload["title"] == "운동"
    [action] = payload["actions"]  # type: ignore[misc]
    assert action["url"] == (
        "https://nudge.test/webhooks/ntfy/actions?session_id=5&action_id=31"
    )
    assert WEBHOOK_TOKEN not in action["url"]
    assert action["headers"] == {"Authorization": f"Bearer {WEBHOOK_TOKEN}"}
    assert action["method"] == "POST"


async def test_publish_sends_bearer_auth(sleeps: list[float]) -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200)

    await _notifier(handler).publish(rule=_rule(), session_id=5, message="m")

    assert len(seen) == 1
    assert seen[0].headers["Authorization"] == "Bearer ntfy-secret"
    assert sleeps == []


async def test_publish_retries_server_errors_with_backoff(
    sleeps: list[float],
) -> None:
    """5xx는 1s → 2s → 4s 백오프로 재시도하고, 성공하면 멈춘다."""
    statuses = iter([500, 502, 503, 200])

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(next(statuses))

    await _notifier(handler).publish(rule=_rule(), session_id=5, message="m")

    assert sleeps == [1.0, 2.0, 4.0]


async def test_publish_gives_up_after_retries(sleeps: list[float]) -> None:
    calls = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        raise httpx2.ConnectError("down", request=request)

    with pytest.raises(NtfyPublishError):
        await _notifier(handler).publish(rule=_rule(), session_id=5, message="m")
    assert calls == 4  # 최초 1회 + 재시도 3회


async def test_publish_does_not_retry_client_errors(sleeps: list[float]) -> None:
    """4xx는 설정 오류라 재시도하지 않는다."""
    calls = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        return httpx2.Response(403)

    with pytest.raises(NtfyPublishError):
        await _notifier(handler).publish(rule=_rule(), session_id=5, message="m")
    assert calls == 1
    assert sleeps == []
