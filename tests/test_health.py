"""/health 검증: 프로세스 응답뿐 아니라 스케줄러 생존(최근 tick 성공)까지 본다."""

from types import SimpleNamespace

import pytest
from httpx2 import ASGITransport, AsyncClient

from app import main as main_module
from app.main import app
from app.scheduler import TickHeartbeat


@pytest.fixture(name="clock")
def clock_fixture(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """가짜 시계를 쓰는 heartbeat로 바꾸고, 앱에 실행 중인 스케줄러를 심는다."""
    now = [1000.0]
    monkeypatch.setattr(main_module, "heartbeat", TickHeartbeat(clock=lambda: now[0]))
    monkeypatch.setattr(
        app.state, "scheduler", SimpleNamespace(running=True), raising=False
    )
    return now


async def _get_health() -> tuple[int, dict]:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as ac:
        resp = await ac.get("/health")
    return resp.status_code, resp.json()


async def test_health_ok_after_recent_tick(clock: list[float]) -> None:
    main_module.heartbeat.start()
    clock[0] += 60
    main_module.heartbeat.beat()
    clock[0] += 30

    status, body = await _get_health()

    assert status == 200
    assert body == {"status": "ok", "seconds_since_last_tick": 30}


async def test_health_ok_before_first_tick_within_grace(clock: list[float]) -> None:
    """기동 직후 첫 tick 전에는 시작 시각 기준으로 판정한다."""
    main_module.heartbeat.start()
    clock[0] += 50

    status, _ = await _get_health()

    assert status == 200


async def test_health_503_when_ticks_stop(clock: list[float]) -> None:
    main_module.heartbeat.start()
    clock[0] += 181

    status, body = await _get_health()

    assert status == 503
    assert body["status"] == "scheduler_stale"


async def test_health_503_when_scheduler_not_running(
    clock: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    main_module.heartbeat.start()
    monkeypatch.setattr(app.state, "scheduler", SimpleNamespace(running=False))

    status, body = await _get_health()

    assert status == 503
    assert body == {"status": "scheduler_stopped"}
