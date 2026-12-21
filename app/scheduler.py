# cspell:ignore ntfy misfire coalesce
"""상주 스케줄러 tick (F-06).

매분 1회 `tick()`이 돌며 세 단계를 순서대로 수행한다 (PRD §3.2, §3.6):

  (a) 최초 알림 트리거   — 시작 시각 grace window에 든 활성 규칙에 세션 생성 + 발행
  (b) 스누즈 재발송      — `next_notify_at`이 지난 진행 중 세션에 재알림
  (c) 컷오프 자동 종료   — 컷오프를 넘긴 진행 중 세션을 '무응답'으로 종료

설계 핵심(tech-stack §4.3): **모든 예약 상태가 DB 행에 있다.** APScheduler에는 기본
MemoryJobStore만 붙이므로 스케줄러 잡 자체는 휘발돼도 무방하다 — tick은 매번 DB를
다시 읽어 판단하므로, 규칙 변경은 재시작 없이 반영되고(PRD §3.2) 서버가 스누즈 대기
중 재시작돼도 다음 tick이 `next_notify_at`을 보고 그대로 이어간다(PRD §4).

시각 규약: `now`는 **로컬 aware datetime**(`ZoneInfo(settings.timezone)`)이다. 규칙의
`start_time`/`cutoff_time`은 로컬 wall-clock이므로 같은 tz의 `now`와 비교한다. 반면
`next_notify_at`은 UTC로 저장되고 SQLite에서 tzinfo 없이(naive UTC) 복원되므로,
비교 시 `now`를 naive UTC로 변환해 맞춘다. tick은 `now`를 주입받을 수 있어(테스트용)
요일/시각/grace/컷오프 경계값을 결정적으로 검증할 수 있다(테스트 방침 §4).
"""

import logging
import threading
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from time import monotonic
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import Engine
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session as DBSession
from sqlmodel import col, select

from app import diagnostics
from app.config import Settings
from app.db import engine as default_engine
from app.models import (
    EventType,
    NudgeSession,
    Rule,
    SessionEvent,
    SessionStatus,
)
from app.notifier import Notifier, NtfyPublishError
from app.services.sessions import auto_close_no_response

logger = logging.getLogger(__name__)

# datetime.weekday()는 0=월 … 6=일. 이 순서가 곧 규칙 CSV 토큰(rules.py WEEKDAYS)과
# 1:1이므로, 인덱싱만으로 오늘 요일 토큰을 얻어 rule.weekday_list와 대조할 수 있다.
_WEEKDAY_TOKENS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

_TICK_JOB_ID = "nudge_tick"


class TickHeartbeat:
    """마지막으로 **성공한** tick의 시각을 기억해 스케줄러가 멈췄는지 판정한다.

    잡이 예외로 계속 실패하거나 이벤트 루프가 막혀 tick이 돌지 않아도 HTTP는 200을
    줄 수 있다. 그러면 알림만 조용히 끊긴다. `/health`가 이 값으로 그 상태를 드러낸다.
    기준점은 스케줄러 시작 시각이라, 첫 tick 전에는 시작 후 경과 시간으로 판정한다.
    """

    def __init__(self, clock: Callable[[], float] = monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._last: float | None = None

    def start(self) -> None:
        with self._lock:
            self._last = self._clock()

    def beat(self) -> None:
        self.start()

    def seconds_since_last_ok(self) -> float | None:
        """시작 전이면 None, 아니면 시작 또는 마지막 성공 tick 이후 경과 초."""
        with self._lock:
            if self._last is None:
                return None
            return self._clock() - self._last


heartbeat = TickHeartbeat()


def create_scheduler(*, notifier: Notifier, settings: Settings) -> AsyncIOScheduler:
    """매분 정각(0초)에 tick을 도는 AsyncIOScheduler를 만든다 (lifespan에서 start/shutdown).

    APScheduler **3.x API**. 트리거는 interval이 아니라 **cron(second=0)** 이다 —
    interval은 `start_date`(생략 시 잡 등록 시각 = 앱 기동 시각)에 주기를 더하므로
    10:43:42에 기동하면 계속 :42초에 발화한다. cron은 벽시계 절대 시각 집합이라
    기동 시각과 무관하게 분 경계에 정렬되고, 그래야 tick의 grace window 판정이
    규칙의 분 단위 `start_time`과 어긋나지 않는다.

    잡스토어는 기본 MemoryJobStore를 그대로 쓴다 — 모든 상태가
    DB에 있으므로(위 설명) SQLAlchemyJobStore를 붙일 이유가 없다. 옵션 의미:
      - coalesce=True        : 밀려 누적된 실행을 1회로 합쳐 재알림 폭주를 막는다.
      - max_instances=1      : tick 중복 실행 방지(느린 발행이 다음 tick과 겹치지 않게).
      - misfire_grace_time=30: 최대 30초 늦은 실행까지는 유효한 tick으로 인정.

    잡은 인자 없는 코루틴 클로저로 감싼다 — AsyncIOExecutor가 코루틴을 그대로 await하고,
    tick에 필요한 notifier/settings를 클로저로 주입한다(요청 컨텍스트 밖이라 Depends 불가).
    """
    scheduler = AsyncIOScheduler(timezone=ZoneInfo(settings.timezone))

    async def _tick_job() -> None:
        try:
            await tick(notifier=notifier, settings=settings)
        except Exception:
            logger.exception("스케줄러 tick 예외 종료")
            raise
        heartbeat.beat()

    scheduler.add_job(
        _tick_job,
        "cron",
        second=0,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=30,
        id=_TICK_JOB_ID,
    )
    heartbeat.start()
    logger.info(
        "스케줄러 작업 등록 완료 — job_id=%s trigger=cron(second=0) timezone=%s "
        "coalesce=true max_instances=1 misfire_grace_seconds=30",
        _TICK_JOB_ID,
        settings.timezone,
    )
    return scheduler


async def tick(
    *,
    notifier: Notifier,
    settings: Settings,
    engine: Engine = default_engine,
    now: datetime | None = None,
) -> None:
    """매분 실행되는 스케줄러 본체. (a)→(b)→(c) 순서로 수행한다.

    `now`(로컬 aware)와 `engine`을 주입할 수 있어, 인메모리 DB + 고정 시각으로 경계값을
    결정적으로 테스트할 수 있다. 미주입 시 실제 로컬 현재 시각/기본 엔진을 쓴다.
    """
    if now is None:
        now = datetime.now(ZoneInfo(settings.timezone))

    logger.info(
        "스케줄러 tick 실행 — now=%s timezone=%s", now.isoformat(), settings.timezone
    )

    await _trigger_first_notifications(notifier, settings, engine, now)
    await _resend_due_snoozes(notifier, engine, now)
    _close_past_cutoff(engine, now)
    # 스냅샷을 여기 붙이는 이유(issue #1): 매분 도는 이 줄이 종료 직전 마지막 로그였다.
    # 여기에 RSS/가동시간을 실어두면 종료 시점까지의 메모리 추세를 사후에 볼 수 있어,
    # 메모리 압박 가설을 확정하거나 배제할 수 있다.
    logger.info(
        "스케줄러 tick 완료 — now=%s %s", now.isoformat(), diagnostics.snapshot_line()
    )


# --- (a) 최초 알림 트리거 (UC-04) -------------------------------------------


async def _trigger_first_notifications(
    notifier: Notifier, settings: Settings, engine: Engine, now: datetime
) -> None:
    """오늘 요일 + 시작 grace window에 든 활성 규칙에 세션을 만들고 최초 알림을 보낸다.

    grace window(`start ≤ now < start + trigger_grace_minutes`)를 쓰는 이유: tick 1회가
    밀리거나 그 분에 재시작돼도 알림이 통째로 빠지지 않게, 반대로 window를 넘긴 뒤늦은
    실행(예: 2시간 다운)은 발송하지 않게 하려는 것(넛지는 제때여야 의미가 있다).
    """
    today = now.date()
    weekday_token = _WEEKDAY_TOKENS[now.weekday()]
    grace = timedelta(minutes=settings.trigger_grace_minutes)

    with DBSession(engine) as db:
        rules = db.exec(select(Rule).order_by(col(Rule.id))).all()
        logger.info(
            "최초 알림 규칙 조회 완료 — date=%s weekday=%s rule_count=%d",
            today.isoformat(),
            weekday_token,
            len(rules),
        )
        for rule in rules:
            if not rule.is_active:
                logger.info("최초 알림 건너뜀 — rule_id=%s reason=inactive", rule.id)
                continue
            if weekday_token not in rule.weekday_list:
                logger.info(
                    "최초 알림 건너뜀 — rule_id=%s reason=weekday_mismatch "
                    "today_weekday=%s configured_weekdays=%s",
                    rule.id,
                    weekday_token,
                    rule.weekdays,
                )
                continue
            # 시작 시각을 오늘 로컬 wall-clock으로 구성해 aware now와 비교(같은 tz).
            start_dt = datetime.combine(today, rule.start_time, tzinfo=now.tzinfo)
            if not (start_dt <= now < start_dt + grace):
                logger.info(
                    "최초 알림 건너뜀 — rule_id=%s reason=outside_grace_window "
                    "now=%s window_start=%s window_end=%s",
                    rule.id,
                    now.isoformat(),
                    start_dt.isoformat(),
                    (start_dt + grace).isoformat(),
                )
                continue
            # grace window가 컷오프를 넘을 수 있다(예: 20:00 시작, 20:05 컷오프). 컷오프
            # 이후에 세션을 열면 알림을 보낸 직후 (c)가 무응답으로 닫으므로 열지 않는다.
            cutoff_dt = _cutoff_at(today, rule, now)
            if now >= cutoff_dt:
                logger.info(
                    "최초 알림 건너뜀 — rule_id=%s reason=past_cutoff now=%s cutoff=%s",
                    rule.id,
                    now.isoformat(),
                    cutoff_dt.isoformat(),
                )
                continue
            logger.info(
                "최초 알림 조건 충족 — rule_id=%s now=%s window_start=%s window_end=%s",
                rule.id,
                now.isoformat(),
                start_dt.isoformat(),
                (start_dt + grace).isoformat(),
            )
            await _open_session_and_notify(
                db,
                notifier,
                rule,
                today,
                scheduled_start_time=rule.start_time,
            )


async def _open_session_and_notify(
    db: DBSession,
    notifier: Notifier,
    rule: Rule,
    today: date,
    *,
    scheduled_start_time: time,
) -> None:
    """규칙의 예정 시작 시각에 해당하는 세션과 최초 알림을 생성한다.

    같은 grace window 안에서 다음 tick이 다시 돌 수 있으므로 날짜와 예정 시작 시각이
    모두 같은 세션만 중복으로 본다. 같은 날 규칙의 시작 시각을 변경하면 별도 세션을
    생성한다. DB unique constraint는 동시 실행에서도 같은 예정 시각의 중복 생성을 막는다.
    """
    assert rule.id is not None
    existing_session = db.exec(
        select(NudgeSession).where(
            col(NudgeSession.rule_id) == rule.id,
            col(NudgeSession.date) == today,
            col(NudgeSession.scheduled_start_time) == scheduled_start_time,
        )
    ).first()
    if existing_session is not None:
        if _first_send_pending(db, existing_session):
            # 이전 tick의 최초 발행이 재시도까지 모두 실패해 SENT 없이 남은 세션이다.
            # 그대로 두면 이 세션은 알림 한 번 없이 컷오프에 무응답으로 닫힌다. 아직
            # grace window 안이므로(호출부가 보장) 최초 알림을 다시 시도한다.
            assert existing_session.id is not None
            logger.info(
                "최초 알림 재시도 — rule_id=%d session_id=%d reason=no_sent_event",
                rule.id,
                existing_session.id,
            )
            await _send_first_notification(db, notifier, rule, existing_session.id)
            return
        logger.info(
            "최초 알림 건너뜀 — rule_id=%d date=%s scheduled_start_time=%s "
            "reason=session_exists session_id=%s status=%s",
            rule.id,
            today.isoformat(),
            scheduled_start_time.isoformat(),
            existing_session.id,
            existing_session.status.value,
        )
        return

    logger.info(
        "세션 생성 시작 — rule_id=%d date=%s scheduled_start_time=%s",
        rule.id,
        today.isoformat(),
        scheduled_start_time.isoformat(),
    )
    session = NudgeSession(
        rule_id=rule.id,
        date=today,
        scheduled_start_time=scheduled_start_time,
        status=SessionStatus.IN_PROGRESS,
    )
    db.add(session)
    try:
        db.commit()  # 먼저 커밋해 세션을 durable하게 만든다(발행이 실패해도 세션은 남음).
    except IntegrityError:
        db.rollback()
        logger.info(
            "세션 생성 건너뜀 — rule_id=%d date=%s scheduled_start_time=%s "
            "reason=duplicate_integrity_error",
            rule.id,
            today.isoformat(),
            scheduled_start_time.isoformat(),
        )
        return  # 같은 예정 시각의 세션이 이미 존재 → 중복 발행 방지
    db.refresh(session)
    assert session.id is not None  # 방금 커밋된 세션 → PK 채워짐(타입 내로잉)
    logger.info(
        "세션 생성 완료 — rule_id=%d date=%s session_id=%d",
        rule.id,
        today.isoformat(),
        session.id,
    )

    # 커밋으로 트랜잭션을 닫은 뒤 발행한다 — 느린 네트워크 await 동안 쓰기 락을 쥐지 않게.
    await _send_first_notification(db, notifier, rule, session.id)


def _first_send_pending(db: DBSession, session: NudgeSession) -> bool:
    """최초 알림이 아직 한 번도 전달되지 않은 진행 중 세션인지.

    SENT 이벤트가 하나도 없고, 응답(스누즈 예약)도 없는 진행 중 세션만 해당한다.
    """
    if (
        session.status != SessionStatus.IN_PROGRESS
        or session.next_notify_at is not None
    ):
        return False
    sent = db.exec(
        select(col(SessionEvent.id)).where(
            col(SessionEvent.session_id) == session.id,
            col(SessionEvent.event_type) == EventType.SENT,
        )
    ).first()
    return sent is None


async def _send_first_notification(
    db: DBSession, notifier: Notifier, rule: Rule, session_id: int
) -> None:
    """규칙 기본 메시지로 최초 알림을 발행하고, 성공하면 SENT를 기록한다."""
    if await _publish(notifier, rule=rule, session_id=session_id, message=rule.message):
        db.add(SessionEvent(session_id=session_id, event_type=EventType.SENT))
        db.commit()
        logger.info(
            "최초 알림 SENT 기록 완료 — rule_id=%d session_id=%d",
            rule.id,
            session_id,
        )
    else:
        logger.warning(
            "최초 알림 SENT 미기록 — rule_id=%d session_id=%d reason=publish_failed "
            "retry=next_tick_within_grace",
            rule.id,
            session_id,
        )


# --- (b) 스누즈 재발송 (UC-06) ----------------------------------------------


async def _resend_due_snoozes(
    notifier: Notifier, engine: Engine, now: datetime
) -> None:
    """`next_notify_at`이 지난 진행 중 세션에 재알림을 보낸다.

    `next_notify_at`은 naive UTC로 저장되므로 now를 naive UTC로 변환해 비교한다.
    발행 성공 시에만 예약을 비우고(one-shot) SENT를 남긴다. 발행 실패 시엔 예약을
    그대로 두어 다음 tick이 재시도하게 한다 — 컷오프 자동 종료(c)가 예약을 비울 때까지
    전달을 계속 시도하는 편이 넛지 제품 취지에 맞다.
    """
    now_utc_naive = now.astimezone(UTC).replace(tzinfo=None)

    with DBSession(engine) as db:
        due = db.exec(
            select(NudgeSession).where(
                col(NudgeSession.status) == SessionStatus.IN_PROGRESS,
                col(NudgeSession.next_notify_at).is_not(None),
                col(NudgeSession.next_notify_at) <= now_utc_naive,
            )
        ).all()
        logger.info(
            "스누즈 재발송 대상 조회 완료 — now_utc=%s due_count=%d",
            now_utc_naive.isoformat(),
            len(due),
        )
        for session in due:
            # 발행 직전 상태 재확인(PRD §3.6). 위 WHERE로 이미 IN_PROGRESS만 골랐지만,
            # "이미 종료됐으면 발행하지 않음" 불변식을 발행 지점에서 명시적으로 지킨다.
            if session.status != SessionStatus.IN_PROGRESS:
                logger.info(
                    "스누즈 재발송 건너뜀 — session_id=%s status=%s",
                    session.id,
                    session.status.value,
                )
                continue
            # 규칙을 비활성화하면 그 규칙의 재알림도 멈춘다 — 끈 규칙이 계속 알림을 보내면
            # 안 된다. 세션과 예약은 그대로 둔다: 이미 받은 알림의 버튼은 계속 동작하고,
            # 컷오프 전에 다시 켜면 밀린 재알림이 다음 tick에 나간다.
            if not session.rule.is_active:
                logger.info(
                    "스누즈 재발송 건너뜀 — session_id=%s rule_id=%d reason=inactive",
                    session.id,
                    session.rule_id,
                )
                continue
            # 컷오프 이후 재알림은 보내지 않는다(PRD §3.6). 예약이 컷오프와 같은 분이거나
            # 그 뒤로 잡혔다면, 여기서 보내면 같은 tick의 (c)가 곧바로 무응답으로 닫는다.
            # 예약은 그대로 두고 (c)의 종료 경로가 비우게 한다.
            cutoff_dt = _cutoff_at(session.date, session.rule, now)
            if now >= cutoff_dt:
                logger.info(
                    "스누즈 재발송 건너뜀 — session_id=%s reason=past_cutoff "
                    "now=%s cutoff=%s",
                    session.id,
                    now.isoformat(),
                    cutoff_dt.isoformat(),
                )
                continue
            assert session.id is not None  # 조회된 영속 세션 → PK 존재(타입 내로잉)
            rule_id = session.rule_id
            session_id = session.id
            scheduled_at = session.next_notify_at
            message = session.next_message or session.rule.message
            logger.info(
                "스누즈 재발송 시작 — rule_id=%d session_id=%d scheduled_at=%s",
                rule_id,
                session_id,
                session.next_notify_at.isoformat()
                if session.next_notify_at is not None
                else None,
            )
            if await _publish(
                notifier, rule=session.rule, session_id=session_id, message=message
            ):
                # 발행 await 동안 webhook이 같은 세션을 바꿨을 수 있다(예: 직전 알림의
                # "나중에"로 새 예약, "하는중"으로 종료). 최신 행을 다시 읽어, 우리가
                # 보낸 그 예약이 그대로일 때만 비운다 — 새 예약을 지우면 그 재알림이
                # 영영 오지 않는다. 종료됐다면 webhook이 이미 예약을 비웠다.
                db.refresh(session)
                if (
                    session.status == SessionStatus.IN_PROGRESS
                    and session.next_notify_at == scheduled_at
                ):
                    session.next_notify_at = None
                    session.next_message = None
                    db.add(session)
                else:
                    logger.info(
                        "스누즈 예약 유지 — session_id=%d reason=changed_during_publish "
                        "status=%s next_notify_at=%s",
                        session_id,
                        session.status.value,
                        session.next_notify_at.isoformat()
                        if session.next_notify_at is not None
                        else None,
                    )
                db.add(SessionEvent(session_id=session_id, event_type=EventType.SENT))
                db.commit()
                logger.info(
                    "스누즈 재발송 완료 — rule_id=%d session_id=%d",
                    rule_id,
                    session_id,
                )
            else:
                logger.warning(
                    "스누즈 재발송 실패 — rule_id=%d session_id=%d "
                    "reason=publish_failed retry=next_tick",
                    rule_id,
                    session_id,
                )


# --- (c) 컷오프 자동 종료 (UC-09) -------------------------------------------


def _close_past_cutoff(engine: Engine, now: datetime) -> None:
    """컷오프 시각을 넘긴 진행 중 세션을 '무응답'으로 종료한다(알림 없음).

    컷오프 datetime은 세션의 **생성 날짜**(`session.date`) 기준으로 만든다 — 자정을 넘겨
    남은 세션(비정상 종료 후 복구 등)도 올바른 날의 컷오프로 판정되게 한다. 종료 자체는
    services 계층(`auto_close_no_response`)에 위임해 완료/포기와 종료 규칙을 공유한다.
    """
    with DBSession(engine) as db:
        in_progress = db.exec(
            select(NudgeSession).where(
                col(NudgeSession.status) == SessionStatus.IN_PROGRESS
            )
        ).all()
        logger.info(
            "컷오프 검사 대상 조회 완료 — now=%s in_progress_count=%d",
            now.isoformat(),
            len(in_progress),
        )
        closed_any = False
        closed_count = 0
        for session in in_progress:
            cutoff_dt = _cutoff_at(session.date, session.rule, now)
            if now < cutoff_dt:
                logger.info(
                    "컷오프 종료 건너뜀 — session_id=%s rule_id=%d now=%s cutoff=%s",
                    session.id,
                    session.rule_id,
                    now.isoformat(),
                    cutoff_dt.isoformat(),
                )
                continue
            assert session.id is not None  # 조회된 영속 세션 → PK 존재(타입 내로잉)
            auto_close_no_response(session)
            db.add(session)
            db.add(
                SessionEvent(session_id=session.id, event_type=EventType.AUTO_CLOSED)
            )
            closed_any = True
            closed_count += 1
            logger.info(
                "컷오프 자동 종료 적용 — session_id=%d rule_id=%d cutoff=%s",
                session.id,
                session.rule_id,
                cutoff_dt.isoformat(),
            )
        if closed_any:
            db.commit()
        logger.info("컷오프 검사 완료 — closed_count=%d", closed_count)


def _cutoff_at(on: date, rule: Rule, now: datetime) -> datetime:
    """`on` 날짜의 규칙 컷오프를 `now`와 같은 tz의 aware datetime으로 만든다.

    최초 알림(a)·재발송(b)·자동 종료(c)가 같은 컷오프 판정을 쓰도록 한곳에 둔다.
    """
    return datetime.combine(on, rule.cutoff_time, tzinfo=now.tzinfo)


async def _publish(
    notifier: Notifier, *, rule: Rule, session_id: int, message: str
) -> bool:
    """알림을 발행하고 성공 여부를 bool로 돌린다.

    `NtfyPublishError`(재시도 소진/설정 오류)를 여기서 삼켜 tick이 멈추지 않게 한다
    (스펙 §4: "다음 tick을 막지 않는 것이 우선"). 성공 시에만 True → 호출자가 SENT 기록.
    """
    logger.info("알림 발행 호출 — rule_id=%s session_id=%d", rule.id, session_id)
    try:
        await notifier.publish(rule=rule, session_id=session_id, message=message)
        logger.info(
            "알림 발행 호출 성공 — rule_id=%s session_id=%d", rule.id, session_id
        )
        return True
    except NtfyPublishError as exc:
        logger.error(
            "ntfy 발행 실패 — rule_id=%s session_id=%d reason=%s "
            "(로그만 남기고 tick 계속)",
            rule.id,
            session_id,
            exc,
        )
        return False
