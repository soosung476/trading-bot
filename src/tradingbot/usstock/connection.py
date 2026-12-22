"""moomoo 시세 WebSocket 연결. 기록기와 중계 서버가 함께 쓴다.

연결마다 인증, 구독, 수신 순서로 진행하고 수신 중에는 주기마다 인증을 갱신한다.
연결이 끊기면 처음부터 되풀이하지만, 서버가 요청을 거부하면 다시 해도 같으므로 끝낸다.
"""

import asyncio
import logging
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, NoReturn
from urllib.parse import urlsplit

import orjson
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import InvalidStatus, WebSocketException

from tradingbot.usstock.auth import Credentials
from tradingbot.usstock.config import RecorderConfig

log = logging.getLogger(__name__)

# websockets는 DEBUG에서 주고받은 내용을 그대로 남긴다. 인증 요청이 찍히지 않게 막는다.
wire_log = logging.getLogger(f"{__name__}.wire")
wire_log.setLevel(logging.WARNING)

# 채널 오류 가운데 연결 오류, 일시 사용 불가, 시간 초과. 나머지는 다시 연결해도 나아지지 않는다.
TEMPORARY_CODES = {"5002", "5003", "5004"}
REPLY_TIMEOUT = 10.0
MAX_UNANSWERED = 5
MAX_RETRY_DELAY = 60.0
STABLE_AFTER = 60.0


class RejectedError(Exception):
    """서버가 거부해 다시 연결해도 나아지지 않는다."""


class UnansweredError(Exception):
    """연결은 됐지만 요청에 답이 오지 않는다."""


class TemporaryError(Exception):
    """서버가 일시적인 오류를 알렸다. 다시 연결하면 나아질 수 있다."""


def now_ms() -> int:
    return time.time_ns() // 1_000_000


class Redactor:
    """서버가 보낸 글에 비밀값이 되돌아와도 남지 않게 가린다."""

    def __init__(self, *secrets: str) -> None:
        self._secrets = set(secrets)

    def add(self, secret: str) -> None:
        if secret:
            self._secrets.add(secret)

    def __call__(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, "***")
        return text[:500]


@dataclass(frozen=True)
class Subscription:
    symbols: tuple[str, ...]
    body: dict[str, Any]
    """subscribe 요청에 넣을 목록."""

    per_symbol: int
    """한 종목이 쓰는 구독 수. 이만큼 거부되면 그 종목은 전부 거부된 것이다."""

    partial: str
    """일부만 거부됐을 때 로그에 쓸 말."""


@dataclass(frozen=True)
class RetryPolicy:
    reply_timeout: float = REPLY_TIMEOUT
    max_unanswered: int = MAX_UNANSWERED
    max_delay: float = MAX_RETRY_DELAY
    uniform: Callable[[float, float], float] = random.uniform


class QuoteConnection:
    def __init__(
        self,
        config: RecorderConfig,
        credentials: Credentials,
        subscription: Subscription,
        *,
        on_push: Callable[[dict[str, Any], str, int], None],
        on_ready: Callable[[str | None], None] = lambda rejected: None,
        on_drop: Callable[[], None],
        redact: Redactor,
        policy: RetryPolicy | None = None,
        ping_seconds: float = 20.0,
        clock: Callable[[], int] = now_ms,
    ) -> None:
        """on_push는 시세 메시지, 받은 원문, 받은 시각을 넘겨받는다.

        on_ready는 구독까지 끝날 때마다 일부 거부된 내용(없으면 None)과 함께 부르고,
        on_drop은 다시 연결하기 전마다 부른다.
        ping_seconds마다 연결을 확인하고, 같은 시간 안에 답이 없으면 끊긴 것으로 본다.
        """
        self._config = config
        self._credentials = credentials
        self._subscription = subscription
        self._on_push = on_push
        self._on_ready = on_ready
        self._on_drop = on_drop
        self._redact = redact
        self._redact.add(credentials.app_key)
        self._policy = policy or RetryPolicy()
        self._ping_seconds = ping_seconds
        self._clock = clock
        self._requests = 0
        self._ready = False
        self._unknown = 0

    async def run(self) -> NoReturn:
        """취소될 때까지 연결을 유지한다. 서버가 거부하면 RejectedError를 낸다."""
        config = self._config
        policy = self._policy
        url = urlsplit(config.ws_url)
        delay = 1.0
        unanswered = 0
        while True:
            opened = time.monotonic()
            connected = self._ready = False
            try:
                # host와 port만 바꾸면 TLS 서버 이름은 ws_url의 것이 그대로 쓰인다.
                # 프록시를 거치면 host와 port가 무시되므로 쓰지 않는다.
                async with connect(
                    config.ws_url,
                    host=config.connect_host or url.hostname,
                    port=config.connect_port or url.port or (443 if url.scheme == "wss" else 80),
                    proxy=None,
                    logger=wire_log,
                    open_timeout=10,
                    ping_interval=self._ping_seconds,
                    ping_timeout=self._ping_seconds,
                    close_timeout=1,
                ) as ws:
                    connected = True
                    await self._session(ws)
            except (OSError, WebSocketException, UnansweredError, TemporaryError) as error:
                if isinstance(error, InvalidStatus) and error.response.status_code in (401, 403):
                    raise RejectedError(f"서버가 연결을 거부함: HTTP {error.response.status_code}") from error
                reason = f"{type(error).__name__}: {self._redact(str(error))}"
                log.warning("연결 끊김: %s", reason)
            self._on_drop()
            if self._ready:
                unanswered = 0
            elif connected:
                # 답 없이 끊는 것도 거부일 수 있어, 같은 요청을 끝없이 보내지 않는다.
                unanswered += 1
                if unanswered >= policy.max_unanswered:
                    raise RejectedError(f"인증과 구독을 {unanswered}번 잇달아 마치지 못함({reason})")
            if time.monotonic() - opened > STABLE_AFTER:
                delay = 1.0
            await asyncio.sleep(delay * policy.uniform(0.5, 1.5))
            delay = min(delay * 2, policy.max_delay)

    async def _session(self, ws: ClientConnection) -> NoReturn:
        """인증하고 구독한 뒤 연결이 끊길 때까지 받는다. 끊기면 예외로 끝난다."""
        loop = asyncio.get_running_loop()
        refresh_at = loop.time() + self._config.refresh_seconds
        await self._request(ws, "auth", {"data": {"auth_type": "appkey", **self._sign()}})
        reply = await self._request(ws, "subscribe", self._subscription.body)
        subscribed, rejected = self._check_skipped(reply.get("skipped"))
        self._ready = True
        log.info("구독 시작: %s", ", ".join(subscribed))
        self._on_ready(rejected)
        while True:
            try:
                async with asyncio.timeout_at(refresh_at):
                    while True:
                        self._handle(await ws.recv(decode=True))
            except TimeoutError:
                pass
            refresh_at = loop.time() + self._config.refresh_seconds
            await self._request(ws, "refresh", {"data": self._sign()})

    async def _request(self, ws: ClientConnection, action: str, body: dict[str, Any]) -> dict[str, Any]:
        """요청을 보내고 성공 응답을 기다린다. 그사이 온 시세도 넘긴다."""
        self._requests += 1
        await ws.send(orjson.dumps({"id": str(self._requests), "action": action, **body}).decode())
        # 구독 거부 응답에는 id가 없다. 한 번에 하나만 요청하므로 응답의 모양으로 구분한다.
        expected = "ret_code" if action == "subscribe" else "session_id"
        reply_timeout = self._policy.reply_timeout
        try:
            async with asyncio.timeout(reply_timeout):
                while True:
                    reply = self._handle(await ws.recv(decode=True), action)
                    if reply is not None and expected in reply:
                        return reply
        except TimeoutError:
            raise UnansweredError(f"{action} 응답이 {reply_timeout:g}초 안에 오지 않음") from None

    def _check_skipped(self, skipped: Any) -> tuple[list[str], str | None]:
        """성공 응답에 딸려 온 일부 거부를 경고로 남긴다. 실제로 구독된 종목과 거부된 내용을 돌려준다.

        종류마다 따로 심사되어 거부된 종류마다 한 항목씩 오는데, 항목에는 어느 종류인지가 없다.
        그래서 요청한 종류 수만큼 나온 종목만 전부 거부된 것으로 본다.
        """
        symbols = self._subscription.symbols
        if not isinstance(skipped, list):
            skipped = [] if skipped is None else [skipped]
        reasons: dict[str, list[str]] = {}
        unknown = []
        for item in skipped:
            symbol = item.get("code") if isinstance(item, dict) else None
            if symbol in symbols:
                reasons.setdefault(symbol, []).append(self._redact(str(item.get("reason"))))
            else:
                unknown.append(str(item))
        rejected = [s for s in symbols if len(reasons.get(s, [])) >= self._subscription.per_symbol]
        details = []
        for symbol, found in reasons.items():
            extent = "전부" if symbol in rejected else self._subscription.partial
            details.append(f"{symbol} {extent}({', '.join(dict.fromkeys(found))})")
        if unknown:
            details.append(f"알 수 없는 항목 {self._redact(', '.join(unknown))}")
        text = "; ".join(details)
        if len(rejected) == len(symbols):
            raise RejectedError(f"서버가 모든 종목의 구독을 거부함: {text}")
        if details:
            log.warning("구독이 거부됨: %s", text)
        subscribed = [f"{s}(일부만)" if s in reasons else s for s in symbols if s not in rejected]
        return subscribed, text or None

    def _sign(self) -> dict[str, Any]:
        signed = self._credentials.sign(self._clock())
        self._redact.add(signed["authorization"])
        return signed

    def _handle(self, raw: str, action: str | None = None) -> dict[str, Any] | None:
        """시세는 on_push로 넘기고, 요청에 대한 응답이면 돌려준다.

        거부 응답이면 RejectedError를, 일시적인 오류면 TemporaryError를 낸다.
        """
        recv_ms = self._clock()
        try:
            message = orjson.loads(raw)
        except orjson.JSONDecodeError:
            message = None
        if not isinstance(message, dict):
            self.skip("JSON 객체가 아님")
            return None
        if message.get("type") is not None and "ret_code" not in message:
            self._on_push(message, raw, recv_ms)
            return None
        if session_id := message.get("session_id"):
            self._redact.add(str(session_id))
        data = message.get("data")
        data_code = data.get("code", 0) if isinstance(data, dict) else 0
        succeeded = is_success(message.get("ret_code", 0)) and is_success(data_code)
        # 인증 실패 같은 채널 오류는 ret_code 없이 최상위 code와 msg로 온다.
        code = message.get("code")
        if succeeded and str(code) in TEMPORARY_CODES:
            reason = explain(message, self._redact)
            raise TemporaryError(f"{action or '연결'} 중 서버의 일시적인 오류: {reason}")
        if not succeeded or message.get("error") or not (code is None or is_success(code)):
            reason = explain(message, self._redact)
            raise RejectedError(f"서버가 {action or '연결'} 요청을 거부함: {reason}")
        return message

    def skip(self, what: str) -> None:
        """다룰 줄 모르는 메시지를 경고로 남긴다. 계속 와도 로그가 넘치지 않게 가끔만 남긴다."""
        self._unknown += 1
        if self._unknown == 1 or self._unknown % 1000 == 0:
            log.warning("알 수 없는 메시지를 건너뜀(누적 %d건): %s", self._unknown, self._redact(what))


def is_success(code: Any) -> bool:
    """성공 코드는 0이다. 문자열로 와도 같게 보지만, null은 성공인지 알 수 없어 넘기지 않는다."""
    return bool(code == 0 or code == "0")


def explain(message: dict[str, Any], redact: Redactor) -> str:
    """거부 응답에서 원인을 뽑는다. 응답 전체를 남기면 session_id가 섞일 수 있다."""
    error = message.get("error")
    error = error if isinstance(error, dict) else {"message": error}
    data = message.get("data")
    ret_code = message.get("ret_code")
    data_code = data.get("code") if isinstance(data, dict) else None
    code = message.get("code")
    found = {
        "code": code,
        "msg": message.get("msg"),
        "ret_code": ret_code,
        "ret_msg": message.get("ret_msg"),
        "data.code": None if is_success(data_code) else data_code,
        "error.code": error.get("code"),
        "error.message": error.get("message"),
    }
    text = ", ".join(f"{name}={value}" for name, value in found.items() if value is not None)
    reason = redact(text)
    codes = (code, ret_code, data_code)
    failed_code = any(code is not None and not is_success(code) for code in codes)
    explained = failed_code or error.get("code") or error.get("message")
    if not explained or ("ret_code" in message and ret_code is None):
        reason = f"응답 형식이 예상과 다름({reason or '원인을 찾지 못함'})"
    return reason
