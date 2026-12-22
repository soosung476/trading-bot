"""봉 주기, 봉 시각 변환, 과거 봉과 실시간 봉 합치기.

moomoo는 분·시간 봉에 끝 시각을 붙이고, 화면은 시작 시각을 쓴다. 변환은 start_ms에만 둔다.
"""

import asyncio
import logging
import math
import time as clock
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from typing import Any, TypedDict
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

NEW_YORK = ZoneInfo("America/New_York")
REGULAR_OPEN = time(9, 30)
MAX_CANDLES = 370
"""moomoo가 한 번에 주는 과거 봉의 최대 개수."""

CACHE_SECONDS = 30.0
FAILURE_SECONDS = 10.0
"""조회에 실패한 뒤 같은 봉을 다시 묻지 않는 시간."""


@dataclass(frozen=True)
class Interval:
    ktype: int
    """과거 봉 조회에 쓰는 번호."""

    period: str
    """실시간 봉 구독에 쓰는 이름."""

    minutes: int | None = None
    """분·시간 봉의 길이. 일봉 이상은 None이다."""


INTERVALS = {
    "1m": Interval(1, "1m", 1),
    "5m": Interval(6, "5m", 5),
    "15m": Interval(7, "15m", 15),
    "1h": Interval(9, "60m", 60),
    "4h": Interval(15, "240m", 240),
    "1d": Interval(2, "1D"),
    "1w": Interval(3, "1W"),
    "1M": Interval(4, "1M"),
}
INTERVAL_BY_PERIOD = {interval.period: name for name, interval in INTERVALS.items()}


class Candle(TypedDict):
    timeMs: int
    open: float
    high: float
    low: float
    close: float
    volume: float


class CandleError(Exception):
    """과거 봉을 받지 못했다. 잠시 뒤 다시 물으면 될 수도 있다."""


class CandleRefusedError(CandleError):
    """다시 물어도 같은 답이 온다."""


def start_ms(interval: str, moomoo_ms: int) -> int:
    """moomoo가 봉에 붙인 시각을 봉의 시작 시각으로 바꾼다.

    분·시간 봉은 9:30부터 주기로 나뉘고 끝 시각이 붙는다. 장이 끝날 때의 봉은 주기보다 짧아서
    끝 시각에서 주기를 빼면 틀린다. 일봉은 그날, 주봉은 월요일, 월봉은 1일의 뉴욕 0시로 맞춘다.
    """
    local = datetime.fromtimestamp(moomoo_ms / 1000, NEW_YORK)
    minutes = INTERVALS[interval].minutes
    if minutes is not None:
        open_ms = to_ms(datetime.combine(local, REGULAR_OPEN, NEW_YORK))
        length_ms = minutes * 60_000
        return open_ms + (moomoo_ms - open_ms - 1) // length_ms * length_ms
    day = local.date()
    if interval == "1w":
        day -= timedelta(days=day.weekday())
    elif interval == "1M":
        day = day.replace(day=1)
    return to_ms(datetime.combine(day, time(), NEW_YORK))


def to_ms(moment: datetime) -> int:
    return round(moment.timestamp() * 1000)


def number(value: Any) -> float | None:
    """유한한 수만 받아들인다. 필드가 빠지거나 다른 형식으로 와도 멈추지 않게 한다."""
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    return value


def price(value: Any) -> float | None:
    """가격. moomoo는 값이 없을 때 0을 보내기도 한다."""
    found = number(value)
    return found if found is not None and found > 0 else None


def time_ms(value: Any) -> int | None:
    """날짜로 바꿀 수 있는 밀리초 시각(2100년 이전)만 받아들인다."""
    found = number(value)
    return int(found) if found is not None and 0 < found < 4_102_444_800_000 else None


def parse_candle(
    interval: str, row: Any, *, time_key: str, suffix: str = "", volume_scale: float = 1
) -> Candle | None:
    """과거 봉과 실시간 봉은 필드 이름만 다르다. 값이 빠진 봉은 None으로 돌려준다."""
    if not isinstance(row, dict):
        return None
    moomoo_ms = time_ms(row.get(time_key))
    opened, high, low, close = (price(row.get(name + suffix)) for name in ("open", "high", "low", "close"))
    if moomoo_ms is None or opened is None or high is None or low is None or close is None:
        return None
    return {
        "timeMs": start_ms(interval, moomoo_ms),
        "open": opened,
        "high": high,
        "low": low,
        "close": close,
        "volume": (number(row.get("volume")) or 0) / volume_scale,
    }


def parse_history(interval: str, rows: Iterable[Any], volume_precision: Any) -> list[Candle]:
    scale = 10 ** min(max(int(number(volume_precision) or 0), 0), 18)
    candles = [parse_candle(interval, row, time_key="time_key", volume_scale=scale) for row in rows]
    by_time = {candle["timeMs"]: candle for candle in candles if candle is not None}
    return [by_time[key] for key in sorted(by_time)]


def parse_live(interval: str, rows: Any) -> list[Candle]:
    candles = [parse_candle(interval, row, time_key="time_ms", suffix="_price") for row in rows or []]
    return sorted((candle for candle in candles if candle is not None), key=lambda candle: candle["timeMs"])


def merge_candle(rows: list[Candle], candle: Candle) -> None:
    """같은 구간의 봉은 바꾸고 새 구간의 봉은 붙인다. 장이 닫힌 동안 봉 사이가 비는 것은 정상이다."""
    for index in range(len(rows) - 1, -1, -1):
        if rows[index]["timeMs"] == candle["timeMs"]:
            rows[index] = candle
            return
        if rows[index]["timeMs"] < candle["timeMs"]:
            if index == len(rows) - 1:
                rows.append(candle)
                del rows[:-MAX_CANDLES]
            return
    if not rows:
        rows.append(candle)


@dataclass
class _Entry:
    task: asyncio.Task[None] | None = None
    rows: list[Candle] | None = None
    error: CandleError | None = None
    waiting: list[Candle] = field(default_factory=list)
    """조회하는 동안 온 실시간 봉."""

    expires_at: float = math.inf


class CandleStore:
    """과거 봉을 잠시 기억하고 그사이 온 실시간 봉을 합친다. 같은 봉을 동시에 물어도 한 번만 조회한다."""

    def __init__(self, fetch: Callable[[str, str], Awaitable[list[Candle]]]) -> None:
        self._fetch = fetch
        self._entries: dict[tuple[str, str], _Entry] = {}
        self._refused: dict[tuple[str, str], str] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    async def get(self, symbol: str, interval: str, timeout_seconds: float) -> list[Candle]:
        key = (symbol, interval)
        if reason := self._refused.get(key):
            raise CandleRefusedError(reason)
        entry = self._entries.get(key)
        if entry is None or entry.expires_at <= clock.monotonic():
            entry = self._entries[key] = _Entry()
            entry.task = asyncio.create_task(self._load(key, entry))
            self._tasks.add(entry.task)
            entry.task.add_done_callback(self._tasks.discard)
        assert entry.task is not None
        # 한 요청이 먼저 포기해도 조회는 이어지고, 결과는 다음 요청이 쓴다.
        await asyncio.wait({entry.task}, timeout=timeout_seconds)
        if entry.error is not None:
            raise type(entry.error)(str(entry.error))
        if entry.rows is None:
            raise CandleError("조회가 밀려 제때 받지 못했습니다")
        return entry.rows

    async def _load(self, key: tuple[str, str], entry: _Entry) -> None:
        try:
            rows = await self._fetch(*key)
        except CandleError as error:
            entry.error = error
            entry.expires_at = clock.monotonic() + FAILURE_SECONDS
            if isinstance(error, CandleRefusedError):
                self._refused[key] = str(error)
            log.warning("과거 봉을 받지 못함: %s %s, %s", *key, error)
            return
        latest = rows[-1] if rows else None
        for candle in entry.waiting:
            # 조회 결과가 실시간 봉보다 나중 것이면 거래량이 더 많다.
            if latest and candle["timeMs"] == latest["timeMs"] and candle["volume"] < latest["volume"]:
                continue
            merge_candle(rows, candle)
        entry.rows = rows
        entry.expires_at = clock.monotonic() + CACHE_SECONDS

    def add_live(self, symbol: str, interval: str, candle: Candle) -> None:
        entry = self._entries.get((symbol, interval))
        if entry is None or entry.error is not None:
            return
        if entry.rows is None:
            entry.waiting.append(candle)
        else:
            merge_candle(entry.rows, candle)

    def forget(self) -> None:
        """기억한 봉을 버린다. 끊긴 동안의 봉이 빠져 있을 수 있어 다시 연결되면 부른다."""
        self._entries.clear()

    async def close(self) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
