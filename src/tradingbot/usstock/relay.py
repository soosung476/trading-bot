"""moomoo 시세를 받아 브라우저에 보낼 메시지로 바꾸고 나눠 준다.

moomoo 연결은 하나만 쓴다. 브라우저마다 보낼 것을 따로 두고 같은 종류는 최신 값만 남기므로,
느린 브라우저가 있어도 쌓이지 않고 다른 브라우저나 moomoo 수신을 막지 않는다.
"""

import asyncio
import logging
from collections.abc import Hashable, Mapping
from datetime import datetime, time, timedelta
from typing import Any

import orjson

from tradingbot.usstock.auth import Credentials
from tradingbot.usstock.candles import (
    INTERVAL_BY_PERIOD,
    INTERVALS,
    NEW_YORK,
    REGULAR_OPEN,
    Candle,
    CandleError,
    CandleRefusedError,
    CandleStore,
    number,
    parse_live,
    price,
    time_ms,
    to_ms,
)
from tradingbot.usstock.config import RecorderConfig
from tradingbot.usstock.connection import QuoteConnection, Redactor, RejectedError, Subscription, now_ms
from tradingbot.usstock.rest import RestClient

log = logging.getLogger(__name__)

SUBSCRIPTION_LIMIT = 100
PER_SYMBOL = 2 + len(INTERVALS)
"""한 종목이 쓰는 구독 수: 현재가, 호가, 봉 8주기."""

STATUS_SECONDS = 5.0
CANDLE_TIMEOUT = 40.0
# 응답 없이 끊긴 것을 이 시간의 두 배 안에 안다. 실시간 시세 탭의 12초보다 늦지 않게 한다.
PING_SECONDS = 5.0

BLOCKS = {"pre": "pre_market", "after": "after_market", "overnight": "overnight"}
PRE_OPEN = time(4)
REGULAR_CLOSE = time(16)
OVERNIGHT_OPEN = time(20)

# moomoo의 시장 상태 코드 가운데 미국 주식의 어느 시간인지 그대로 알 수 있는 것.
SESSION_BY_STATE = {
    3: "regular",  # MORNING
    5: "regular",  # AFTERNOON
    6: "closed",  # CLOSED
    8: "pre",  # PRE_MARKET_BEGIN
    10: "after",  # AFTER_HOURS_BEGIN
    31: "closed",  # AFTERNOON_END
    33: "overnight",  # OVERNIGHT_BEGIN
    37: "overnight",  # OVERNIGHT
}
# 끝났다는 것만 알리는 코드. AFTER_HOURS_END(11)는 야간 거래 중에도 온다.
ENDED_BY_STATE = {11: {"pre", "regular", "after"}, 34: {"overnight"}}


class Subscriber:
    """브라우저 하나에 보낼 메시지. 같은 종류가 밀려 있으면 최신 것으로 바꾼다."""

    def __init__(self) -> None:
        self._pending: dict[Hashable, str] = {}
        self._filled = asyncio.Event()

    def offer(self, key: Hashable, text: str) -> None:
        # 자리는 그대로 두고 값만 바꾼다. 자주 바뀌는 시세도 차례가 온다.
        self._pending[key] = text
        self._filled.set()

    def offer_status(self, connected: bool, text: str) -> None:
        """밀린 사이에 끊겼다 돌아온 것도 알려야 화면이 봉을 다시 받으므로, 끊김과 연결을 따로 남긴다."""
        key = ("status", connected)
        self._pending.pop(key, None)  # 마지막 상태가 맨 나중에 가야 한다
        self.offer(key, text)

    def forget_quotes(self) -> None:
        """밀려 있던 시세를 버린다. 상태는 남긴다."""
        self._pending = {
            key: text for key, text in self._pending.items() if isinstance(key, tuple) and key[0] == "status"
        }
        if not self._pending:
            self._filled.clear()

    async def next(self) -> str:
        await self._filled.wait()
        text = self._pending.pop(next(iter(self._pending)))
        if not self._pending:
            self._filled.clear()
        return text


class Relay:
    def __init__(self, config: RecorderConfig, credentials: Credentials) -> None:
        self.symbols = config.symbols
        needed = PER_SYMBOL * len(self.symbols)
        if needed > SUBSCRIPTION_LIMIT:
            raise ValueError(
                f"{len(self.symbols)}종목이면 구독 {needed}개로 한도 {SUBSCRIPTION_LIMIT}개를 넘습니다."
                f" {SUBSCRIPTION_LIMIT // PER_SYMBOL}종목까지 줄여야 합니다"
            )
        redact = Redactor(credentials.app_key)
        self._rest = RestClient(config, credentials, redact)
        self._candles = CandleStore(self._fetch_candles)
        self._names: dict[str, str] = {}
        self._naming: asyncio.Task[None] | None = None
        self._subscribers: set[Subscriber] = set()
        self._connected = False
        self._refused: str | None = None
        self._rejected: str | None = None
        self._sent_status: tuple[bool, str | None] | None = None
        self._market_state: Any = None
        self._session = "closed"
        self._quotes: dict[str, dict[str, Any]] = {}
        self._books: dict[str, str] = {}
        symbols = list(self.symbols)
        kline = [
            {"symbol": symbol, "period": interval.period, "adjust": "forward"}
            for symbol in symbols
            for interval in INTERVALS.values()
        ]
        self._connection = QuoteConnection(
            config,
            credentials,
            Subscription(
                symbols=self.symbols,
                body={"quote": symbols, "order_book": symbols, "kline": kline},
                per_symbol=PER_SYMBOL,
                partial="일부",
            ),
            on_push=self._on_push,
            on_ready=self._on_ready,
            on_drop=self._on_drop,
            redact=redact,
            ping_seconds=PING_SECONDS,
        )

    async def run(self) -> None:
        """취소될 때까지 시세를 받는다. moomoo가 거부하면 원인을 상태로 알리며 떠 있는다."""
        self._load_names()
        keep = asyncio.create_task(self._keep_connected())
        try:
            while True:
                await asyncio.wait({keep}, timeout=STATUS_SECONDS)
                if keep.done():
                    keep.result()  # 거부가 아닌 오류는 숨기지 않는다
                    await asyncio.sleep(STATUS_SECONDS)
                self._refresh_session()
                self._broadcast_status()
        finally:
            tasks = [keep, *([self._naming] if self._naming else [])]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self._candles.close()

    async def _keep_connected(self) -> None:
        try:
            await self._connection.run()
        except RejectedError as error:
            log.error("moomoo가 거부해 시세를 더 받지 않음: %s", error)
            self._lose_quotes()
            self._refused = f"{error}. 원인을 해결한 뒤 중계 서버를 다시 실행하세요."
            self._status_changed()

    def _on_ready(self, rejected: str | None) -> None:
        self._connected = True
        self._rejected = f"구독이 거부됨: {rejected}" if rejected else None
        # 끊긴 동안의 봉이 빠져 있을 수 있다. 화면은 connected를 보고 다시 묻는다.
        self._candles.forget()
        self._load_names()
        self._status_changed()

    def _on_drop(self) -> None:
        self._lose_quotes()
        self._status_changed()

    def _lose_quotes(self) -> None:
        """끊기기 전의 시세가 다시 연결된 뒤 지금 값처럼 보이지 않게 지운다.

        moomoo는 구독하면 종목마다 지금의 현재가와 호가를 바로 보내므로 오래 비지 않는다.
        """
        self._connected = False
        self._market_state = None
        self._quotes.clear()
        self._books.clear()
        for subscriber in self._subscribers:
            subscriber.forget_quotes()

    # 브라우저에 보내는 것

    def join(self) -> Subscriber:
        """브라우저를 더하고, 지금까지의 상태와 마지막 시세를 먼저 보내게 한다."""
        subscriber = Subscriber()
        subscriber.offer_status(self._connected, self._status())
        for symbol in self.symbols:
            if symbol in self._quotes:
                subscriber.offer(("quote", symbol), self._quote(symbol))
            if symbol in self._books:
                subscriber.offer(("book", symbol), self._books[symbol])
        self._subscribers.add(subscriber)
        return subscriber

    def leave(self, subscriber: Subscriber) -> None:
        self._subscribers.discard(subscriber)

    def _broadcast(self, key: Hashable, text: str) -> None:
        for subscriber in self._subscribers:
            subscriber.offer(key, text)

    def _message(self) -> str | None:
        found = [text for text in (self._refused, self._rejected, self._rest.blocked) if text]
        return " / ".join(found) or None

    def _status(self) -> str:
        return _dump({"type": "status", "connected": self._connected, "message": self._message()})

    def _broadcast_status(self) -> None:
        self._sent_status = (self._connected, self._message())
        for subscriber in self._subscribers:
            subscriber.offer_status(self._connected, self._status())

    def _status_changed(self) -> None:
        if self._sent_status != (self._connected, self._message()):
            self._broadcast_status()

    # 조회 API

    def listing(self) -> list[dict[str, str]]:
        return [
            {"symbol": symbol, "name": self._names.get(symbol, symbol.removeprefix("US."))}
            for symbol in self.symbols
        ]

    async def candles(self, symbol: str, interval: str) -> list[Candle]:
        """과거 봉. 받지 못하면 CandleError를 낸다."""
        if self._refused is not None:
            raise CandleRefusedError(self._refused)
        try:
            return await self._candles.get(symbol, interval, CANDLE_TIMEOUT)
        finally:
            self._status_changed()  # 조회 API가 인증을 거부했으면 바로 알린다

    async def _fetch_candles(self, symbol: str, interval: str) -> list[Candle]:
        return await self._rest.history(symbol, interval)

    def _load_names(self) -> None:
        missing = any(symbol not in self._names for symbol in self.symbols)
        if missing and (self._naming is None or self._naming.done()):
            self._naming = asyncio.create_task(self._fetch_names())

    async def _fetch_names(self) -> None:
        try:
            found = await self._rest.names(self.symbols)
        except CandleRefusedError as error:
            log.warning("종목 이름을 받지 못해 티커로 표시함: %s", error)
            found = {}
        except CandleError as error:
            # 다시 연결될 때 한 번 더 묻는다.
            log.warning("종목 이름을 아직 받지 못함: %s", error)
            return
        self._names = {symbol: found.get(symbol, symbol.removeprefix("US.")) for symbol in self.symbols}
        self._status_changed()

    # moomoo에서 받는 것

    def _on_push(self, message: dict[str, Any], raw: str, recv_ms: int) -> None:
        push_type = message["type"]
        data = message.get("data")
        if isinstance(data, dict):
            if push_type == "MARKET_STATE":
                if data.get("market") == "US":
                    self._market_state = data.get("status")
                    self._refresh_session()
                return
            symbol = message.get("symbol")
            if isinstance(symbol, str) and symbol in self.symbols:
                if push_type == "QUOTE":
                    self._quotes[symbol] = data
                    self._refresh_session()
                    self._broadcast(("quote", symbol), self._quote(symbol))
                    return
                if push_type == "ORDER_BOOK":
                    self._books[symbol] = _dump(book_message(symbol, data))
                    self._broadcast(("book", symbol), self._books[symbol])
                    return
                if push_type == "KLINE":
                    self._add_candles(symbol, data)
                    return
        self._connection.skip(f"type={push_type}, symbol={message.get('symbol')}")

    def _add_candles(self, symbol: str, data: dict[str, Any]) -> None:
        interval = INTERVAL_BY_PERIOD.get(str(data.get("period")))
        rows = data.get("kl_list")
        if interval is None or not isinstance(rows, list):
            self._connection.skip(f"KLINE period={data.get('period')}")
            return
        for candle in parse_live(interval, rows):
            self._candles.add_live(symbol, interval, candle)
            message = {"type": "candle", "symbol": symbol, "interval": interval, "candle": candle}
            # 다음 봉이 와도 앞 봉의 마지막 값이 사라지지 않게 봉마다 따로 둔다.
            self._broadcast(("candle", symbol, interval, candle["timeMs"]), _dump(message))

    def _refresh_session(self) -> None:
        """시장이 열리고 닫히면 시세가 새로 오지 않은 종목도 다시 보낸다."""
        session = market_session(self._market_state, now_ms(), self._quotes)
        if session != self._session:
            self._session = session
            for symbol in self._quotes:
                self._broadcast(("quote", symbol), self._quote(symbol))

    def _quote(self, symbol: str) -> str:
        return _dump(quote_message(symbol, self._quotes[symbol], self._session, now_ms()))


def _dump(message: dict[str, Any]) -> str:
    return orjson.dumps(message).decode()


def _block(data: Mapping[str, Any], session: str) -> tuple[float | None, int | None]:
    """시간 외 가격과 그 시각."""
    block = data.get(BLOCKS[session])
    if not isinstance(block, dict):
        return None, None
    return price(block.get("price")), time_ms(block.get("data_time_ms"))


def _session_start_ms(session: str, at_ms: int) -> int:
    """지금 열려 있는 장이 시작한 시각. 이보다 앞선 시세는 지난 장의 것이다."""
    local = datetime.fromtimestamp(at_ms / 1000, NEW_YORK)
    day = local.date()
    if session == "overnight":
        if local.hour < 12:
            day -= timedelta(days=1)
        opened = OVERNIGHT_OPEN
    else:
        # 조기 폐장일에는 장후 거래가 16시보다 일찍 시작하므로 정규장 시작부터 센다.
        opened = PRE_OPEN if session == "pre" else REGULAR_OPEN
    return to_ms(datetime.combine(day, opened, NEW_YORK))


def _clock_session(at_ms: int) -> str:
    """평일의 시간표로 본 장. 휴장일과 조기 폐장일은 모른다."""
    local = datetime.fromtimestamp(at_ms / 1000, NEW_YORK)
    at, weekday = local.time(), local.weekday()
    if at >= OVERNIGHT_OPEN:
        return "overnight" if weekday in (6, 0, 1, 2, 3) else "closed"
    if weekday >= 5:
        return "closed"
    if at < PRE_OPEN:
        return "overnight"
    if at < REGULAR_OPEN:
        return "pre"
    return "regular" if at < REGULAR_CLOSE else "after"


def market_session(state: Any, at_ms: int, quotes: Mapping[str, Mapping[str, Any]]) -> str:
    """지금 어느 장인지 정한다. 시장 상태 코드로 알 수 없으면 뉴욕 시각과 시세의 최신 시각으로 정한다.

    휴장일을 거르기 위해, 그 장이 시작한 뒤의 시세가 한 종목이라도 있어야 열린 것으로 본다.
    """
    known = SESSION_BY_STATE.get(state) if isinstance(state, int) else None
    if known is not None:
        return known
    session = _clock_session(at_ms)
    if session == "closed":
        return session

    def traded(name: str) -> bool:
        times = (
            time_ms(data.get("data_time_ms")) if name == "regular" else _block(data, name)[1]
            for data in quotes.values()
        )
        start = _session_start_ms(name, at_ms)
        return any(traded_ms is not None and traded_ms >= start for traded_ms in times)

    if session == "regular" and traded("after"):
        session = "after"  # 조기 폐장일
    ended = ENDED_BY_STATE.get(state, set()) if isinstance(state, int) else set()
    return session if session not in ended and traded(session) else "closed"


def quote_message(symbol: str, data: Mapping[str, Any], session: str, at_ms: int) -> dict[str, Any]:
    """지금 거래되는 쪽을 price에 담는다. 장 마감이면 정규장 종가다.

    지난 장의 시간 외 시세도 함께 오므로, 이번 장에서 아직 거래가 없으면 가격을 비운다.
    """
    regular_price = price(data.get("last_price"))
    regular_change = _change(regular_price, price(data.get("prev_close_price")))
    shown, change, shown_ms = regular_price, regular_change, time_ms(data.get("data_time_ms"))
    if session in BLOCKS:
        shown, shown_ms = _block(data, session)
        if shown_ms is None or shown_ms < _session_start_ms(session, at_ms):
            shown = shown_ms = None
        change = _change(shown, regular_price)
    return {
        "type": "quote",
        "symbol": symbol,
        "timeMs": shown_ms,
        "session": session,
        "price": shown,
        "changePercent": change,
        "regular": {
            "price": regular_price,
            "changePercent": regular_change,
            "high": price(data.get("high_price")),
            "low": price(data.get("low_price")),
            "volume": number(data.get("volume")),
        },
    }


def _change(current: float | None, base: float | None) -> float | None:
    if current is None or base is None:
        return None
    return round((current / base - 1) * 100, 4)


def book_message(symbol: str, data: Mapping[str, Any]) -> dict[str, Any]:
    def side(name: str) -> list[list[float]]:
        rows = data.get(name)
        found = []
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict):
                level, size = price(row.get("price")), number(row.get("volume"))
                if level is not None and size is not None:
                    found.append([level, size])
        return found

    return {
        "type": "book",
        "symbol": symbol,
        "timeMs": time_ms(data.get("data_time_ms")),
        "asks": side("ask_list"),
        "bids": side("bid_list"),
    }
