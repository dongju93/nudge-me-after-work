# cspell:ignore ntfy
"""관리자 인증 (F-08).

로컬 네트워크 전제의 **최소 인증**(PRD §4, 단일 사용자 비밀번호 수준)이다. 별도
라이브러리 없이 FastAPI 표준 제공 `HTTPBasic`만으로 해결한다 — 브라우저 기본 인증
다이얼로그가 로그인 화면을 대신하므로, 1인용 서비스에서 세션 쿠키/로그인 폼은 과설계다.

적용 범위: `rules`/`history` 라우터에만 `dependencies=[Depends(require_admin)]`로 건다
(main.py). `/webhooks/*`는 **제외** — ntfy 서버가 액션 버튼을 호출할 때 Basic 자격증명을
실을 수 없으므로, 그쪽은 F-05의 `token` 쿼리 파라미터 검증만으로 인증한다.
"""

import logging
import secrets
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from app.config import Settings, get_settings

# auto_error=True(기본): Authorization 헤더가 아예 없으면 이 의존성이 스스로 401 +
# `WWW-Authenticate: Basic`을 던진다 → 브라우저가 기본 로그인 다이얼로그를 띄운다.
# 따라서 require_admin 본문은 "비밀번호 불일치" 한 가지만 처리하면 된다.
security = HTTPBasic()
logger = logging.getLogger(__name__)

# 비밀번호 대입 방어. 관리 화면은 인터넷에 공개되고 계정 잠금이 없으므로, 같은 IP에서
# 창(15분) 안에 10번 틀리면 첫 실패로부터 창이 지날 때까지 429로 거절한다.
# 단일 프로세스(uvicorn 워커 1개) 전제라 메모리 상태로 충분하다.
# 재시작하면 초기화된다.
_MAX_FAILURES = 10
_FAILURE_WINDOW_SECONDS = 15 * 60
# 추적 IP 수 상한. 넘으면 가장 오래 건드리지 않은 IP부터 O(1)로 버린다(LRU).
_MAX_TRACKED_CLIENTS = 4096


class LoginThrottle:
    """IP별 최근 인증 실패 시각을 기억해 대입 공격을 늦춘다.

    `require_admin`은 동기 의존성이라 FastAPI가 스레드풀에서 동시에 실행한다. 잠금
    확인 → 비밀번호 비교 → 실패 기록/초기화를 `attempt` 하나에서 락을 쥔 채 처리해,
    같은 IP의 동시 요청이 9번째 실패 상태를 함께 통과해 한도를 넘기지 못하게 한다.
    시계는 주입 가능(`clock`)해 테스트에서 창 만료를 결정적으로 검증한다.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._failures: OrderedDict[str, deque[float]] = OrderedDict()
        self._lock = threading.Lock()

    def _recent(self, key: str, now: float) -> deque[float]:
        """창 안의 실패만 남긴 기록(락 안에서 호출). 비면 항목을 지운다."""
        failures = self._failures.get(key)
        if failures is None:
            return deque()
        while failures and now - failures[0] >= _FAILURE_WINDOW_SECONDS:
            failures.popleft()
        if not failures:
            del self._failures[key]
        return failures

    def attempt(self, key: str, check: Callable[[], bool]) -> bool | int:
        """잠겨 있으면 남은 초(int)를, 아니면 `check()` 결과(bool)를 돌려준다.

        `check`는 락 안에서 실행되므로 빨라야 한다(상수 시간 비교 1회). 성공하면 기록을
        지우고, 실패하면 시각을 남긴다.
        """
        with self._lock:
            now = self._clock()
            failures = self._recent(key, now)
            if len(failures) >= _MAX_FAILURES:
                return max(1, int(_FAILURE_WINDOW_SECONDS - (now - failures[0])) + 1)
            if check():
                self._failures.pop(key, None)
                return True
            if key in self._failures:
                self._failures.move_to_end(key)
            else:
                if len(self._failures) >= _MAX_TRACKED_CLIENTS:
                    self._failures.popitem(last=False)
                self._failures[key] = failures
            failures.append(now)
            return False

    def reset(self) -> None:
        """모든 기록을 지운다(테스트용)."""
        with self._lock:
            self._failures.clear()


login_throttle = LoginThrottle()


def require_admin(
    request: Request,
    credentials: Annotated[HTTPBasicCredentials, Depends(security)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> None:
    """관리 화면 접근을 HTTP Basic 비밀번호로 보호하는 라우터 의존성.

    사용자명은 검사하지 않는다 — 단일 사용자 서비스라 식별할 계정이 없고, 비밀번호만
    비교하는 것이 스펙의 "비밀번호 수준" 인증이다(아무 사용자명이나 허용).

    같은 IP에서 연달아 틀리면 `login_throttle`이 잠시 429로 막는다(대입 공격 지연).

    비밀번호는 상수 시간 비교로 대조한다. FastAPI `HTTPBasic`은 자격증명을 ASCII로만
    디코드하므로 실질적으로 ADMIN_PASSWORD는 ASCII만 지원한다. 그럼에도 양쪽을 UTF-8
    바이트로 인코딩해 비교하는 것은, 비-ASCII `ADMIN_PASSWORD`가 설정됐을 때
    `compare_digest`가 `str`에서 `TypeError`(→500)를 내는 대신 조용히 401로 떨어지게
    하기 위함이다. 불일치 시 401 + `WWW-Authenticate`로 재인증을 유도한다.
    """
    # nginx가 X-Forwarded-For를 실제 원격 주소로 덮어쓰고 uvicorn이 그것을 client로
    # 채택하므로(compose의 FORWARDED_ALLOW_IPS) 여기 host는 위조할 수 없는 접속 IP다.
    client_ip = request.client.host if request.client else "unknown"
    # 잠긴 동안에는 비밀번호를 비교하지 않는다 — 맞는지 틀린지 알려주면 대입이 계속된다.
    outcome = login_throttle.attempt(
        client_ip,
        lambda: secrets.compare_digest(
            credentials.password.encode("utf-8"),
            settings.admin_password.encode("utf-8"),
        ),
    )
    if outcome is True:
        return
    if outcome is not False:
        logger.warning(
            "관리자 인증 차단 — client=%s retry_after=%d", client_ip, outcome
        )
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="인증 실패가 너무 많습니다. 잠시 후 다시 시도해 주세요.",
            headers={"Retry-After": str(outcome)},
        )
    logger.warning("관리자 인증 실패 — client=%s", client_ip)
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="인증에 실패했습니다.",
        headers={"WWW-Authenticate": "Basic"},
    )
