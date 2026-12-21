# cspell:ignore ntfy poolclass
"""F-03 검증: 규칙 수정이 이미 발행된 알림 버튼을 깨뜨리지 않는다.

ntfy 버튼 URL에는 발행 시점의 `action_id`(RuleAction PK)가 박혀 있다. 규칙을 수정해도
같은 자리 버튼의 PK가 유지돼야, 진행 중 세션의 알림 버튼이 404 대신 수정된 정의로
동작한다.
"""

from datetime import date, time

import pytest
from httpx2 import ASGITransport, AsyncClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session as DBSession
from sqlmodel import SQLModel, create_engine, select

from app.config import Settings, get_settings
from app.db import get_db_session
from app.main import app
from app.models import ActionType, NudgeSession, Rule, RuleAction, SessionStatus

ADMIN_PASSWORD = "s3cr3t-p4ss"
WEBHOOK_TOKEN = "hook-tok"


@pytest.fixture(name="engine")
def engine_fixture():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture(name="overrides")
def overrides_fixture(engine):
    def _override_db():
        with DBSession(engine) as session_db:
            yield session_db

    def _override_settings() -> Settings:
        return Settings(
            ntfy_base_url="http://ntfy.test",
            ntfy_topic="topic",
            ntfy_access_token="tok",
            webhook_base_url="http://hook.test",
            webhook_token=WEBHOOK_TOKEN,
            admin_password=ADMIN_PASSWORD,
            timezone="Asia/Seoul",
        )

    app.dependency_overrides[get_db_session] = _override_db
    app.dependency_overrides[get_settings] = _override_settings
    yield
    app.dependency_overrides.clear()


def _client() -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        auth=("admin", ADMIN_PASSWORD),
        headers={"Origin": "http://test"},
    )


def _seed(engine) -> tuple[int, list[int], int]:
    """규칙(+버튼 3개)과 진행 중 세션을 만들고 (rule_id, action_ids, session_id)를 돌려준다."""
    with DBSession(engine) as db:
        rule = Rule(
            name="운동",
            weekdays="mon,tue,wed,thu,fri",
            start_time=time(20, 0),
            message="운동할 시간입니다",
            cutoff_time=time(23, 0),
        )
        db.add(rule)
        db.flush()
        assert rule.id is not None
        actions = [
            RuleAction(
                rule_id=rule.id,
                sort_order=0,
                label="하는중",
                action_type=ActionType.COMPLETE,
            ),
            RuleAction(
                rule_id=rule.id,
                sort_order=1,
                label="나중에",
                action_type=ActionType.SNOOZE,
                snooze_minutes=5,
            ),
            RuleAction(
                rule_id=rule.id,
                sort_order=2,
                label="안해",
                action_type=ActionType.ABANDON,
            ),
        ]
        db.add_all(actions)
        session = NudgeSession(
            rule_id=rule.id,
            date=date(2026, 12, 21),
            scheduled_start_time=time(20, 0),
            status=SessionStatus.IN_PROGRESS,
        )
        db.add(session)
        db.commit()
        action_ids = [action.id for action in actions]
        assert all(action_id is not None for action_id in action_ids)
        assert session.id is not None
        return rule.id, action_ids, session.id  # type: ignore[return-value]


def _form(**overrides: str) -> dict[str, str | list[str]]:
    form: dict[str, str | list[str]] = {
        "name": "운동",
        "is_active": "on",
        "weekdays": ["mon", "tue", "wed", "thu", "fri"],
        "start_time": "20:00",
        "cutoff_time": "23:00",
        "message": "운동할 시간입니다",
        "action_label_1": "하는중",
        "action_type_1": "complete",
        "action_label_2": "10분 뒤",
        "action_type_2": "snooze",
        "action_snooze_minutes_2": "10",
        "action_snooze_message_2": "다시 알림",
        "action_label_3": "안해",
        "action_type_3": "abandon",
    }
    form.update(overrides)
    return form


async def test_update_rule_keeps_action_ids(engine, overrides):
    """수정 후에도 자리별 버튼 PK가 그대로이고 값만 바뀐다."""
    rule_id, action_ids, _ = _seed(engine)

    async with _client() as ac:
        resp = await ac.post(f"/rules/{rule_id}", data=_form())
    assert resp.status_code == 303

    with DBSession(engine) as db:
        actions = db.exec(
            select(RuleAction)
            .where(RuleAction.rule_id == rule_id)
            .order_by(RuleAction.sort_order)  # type: ignore[arg-type]
        ).all()
    assert [action.id for action in actions] == action_ids
    assert actions[1].label == "10분 뒤"
    assert actions[1].snooze_minutes == 10
    assert actions[1].snooze_message == "다시 알림"


async def test_button_from_before_edit_still_works(engine, overrides):
    """수정 전에 발행된 알림의 버튼(옛 action_id)이 수정된 정의로 동작한다."""
    rule_id, action_ids, session_id = _seed(engine)

    async with _client() as ac:
        resp = await ac.post(
            f"/rules/{rule_id}",
            data=_form(action_type_3="complete", action_label_3="끝"),
        )
        assert resp.status_code == 303
        resp = await ac.post(
            "/webhooks/ntfy/actions",
            params={
                "session_id": session_id,
                "action_id": action_ids[2],
                "token": WEBHOOK_TOKEN,
            },
        )

    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "action": "끝"}
    with DBSession(engine) as db:
        session = db.get(NudgeSession, session_id)
        assert session is not None
        assert session.status == SessionStatus.COMPLETED
