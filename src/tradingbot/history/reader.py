"""받아 둔 과거 봉과 펀딩비 읽기.

기간은 시작을 포함하고 끝을 포함하지 않는 UTC 밀리초로 받는다. 봉인 기간이 조금이라도 들어가면 오류를 낸다.
"""

import csv
import io
import zipfile
import zlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import Literal

from tradingbot.history.archive import Kind, file_month, folder, month_of, month_start_ms
from tradingbot.history.config import HistoryConfig

type Interval = Literal["1d", "1h"]
type Row = dict[str, str]

INTERVAL_MS: dict[Interval, int] = {"1d": 86_400_000, "1h": 3_600_000}

# 2020-01처럼 제목 줄이 없는 봉 파일은 열이 이 순서라고 본다.
KLINE_COLUMNS = (
    "open_time,open,high,low,close,volume,close_time,quote_volume,count,"
    "taker_buy_volume,taker_buy_quote_volume,ignore"
).split(",")
FUNDING_COLUMNS = ["calc_time", "funding_interval_hours", "last_funding_rate"]


class SealedPeriodError(ValueError):
    """마지막 평가에만 쓰는 기간을 읽으려 했다."""


@dataclass(frozen=True, slots=True)
class Kline:
    open_ms: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    quote_volume: float
    """거래대금(USDT)."""


@dataclass(frozen=True, slots=True)
class Funding:
    time_ms: int
    """정산 시각. 정각에서 몇 밀리초 어긋난 값도 원본 그대로 둔다."""
    interval_hours: int
    rate: float


@dataclass(frozen=True, slots=True)
class Gap:
    start_ms: int
    """빠진 첫 봉의 시작 시각."""
    end_ms: int
    """빠진 마지막 봉이 끝나는 시각. 다시 이어지는 봉의 시작 시각과 같다."""


def read_klines(
    config: HistoryConfig, symbol: str, interval: Interval, start_ms: int, end_ms: int
) -> list[Kline]:
    """시작 시각이 기간 안에 있는 봉. 받지 않은 달은 건너뛰므로 빠진 봉은 `find_gaps`로 확인한다."""
    return [
        kline
        for path in _files(config, Kind(interval), symbol, start_ms, end_ms)
        for kline in _parse(path, KLINE_COLUMNS, _kline)
        if start_ms <= kline.open_ms < end_ms
    ]


def read_funding(config: HistoryConfig, symbol: str, start_ms: int, end_ms: int) -> list[Funding]:
    """정산 시각이 기간 안에 있는 펀딩비. 받지 않은 달은 건너뛴다."""
    return [
        funding
        for path in _files(config, Kind.FUNDING, symbol, start_ms, end_ms)
        for funding in _parse(path, FUNDING_COLUMNS, _funding)
        if start_ms <= funding.time_ms < end_ms
    ]


def find_gaps(config: HistoryConfig, symbol: str, interval: Interval = "1h") -> list[Gap]:
    """받은 첫 봉과 마지막 봉 사이의 빠진 구간. 봉인 기간은 보지 않는다."""
    step = INTERVAL_MS[interval]
    klines = read_klines(config, symbol, interval, 0, config.holdout_start_ms)
    times = sorted(kline.open_ms for kline in klines)
    return [Gap(before + step, after) for before, after in pairwise(times) if after - before > step]


def _files(config: HistoryConfig, kind: Kind, symbol: str, start_ms: int, end_ms: int) -> list[Path]:
    """기간에 걸친 월별 파일을 오래된 것부터 돌려준다."""
    if start_ms >= end_ms:
        raise ValueError("기간의 끝이 시작보다 늦어야 합니다")
    if config.is_sealed(end_ms - 1):
        raise SealedPeriodError(f"{config.holdout_start}(UTC)부터는 마지막 평가용이라 읽을 수 없습니다")
    root = config.history_dir / folder(kind, symbol)
    months = {
        path: month
        for path in (root.iterdir() if root.is_dir() else ())
        if (month := file_month(kind, symbol, path.name)) and not config.is_sealed(month_start_ms(month))
    }
    # 저장에 실패하면 빈 폴더만 남을 수 있어 폴더가 아니라 파일이 있는지 본다.
    if not months:
        raise FileNotFoundError(f"받은 파일이 없습니다: {root}")
    first, last = month_of(start_ms), month_of(end_ms - 1)
    return sorted(path for path, month in months.items() if first <= month <= last)


def _parse[T](path: Path, columns: list[str], convert: Callable[[Row], T]) -> Iterator[T]:
    try:
        with zipfile.ZipFile(path) as archive:
            [name] = archive.namelist()
            with archive.open(name) as raw:
                rows = csv.reader(io.TextIOWrapper(raw, encoding="utf-8", newline=""))
                for number, row in enumerate(rows):
                    if number == 0 and not row[0].isdigit():
                        columns = row
                        continue
                    yield convert(dict(zip(columns, row, strict=True)))
    except (zipfile.BadZipFile, zlib.error, ValueError, KeyError, IndexError) as error:
        raise ValueError(f"파일 형식이 예상과 다릅니다: {path} ({error})") from error


def _kline(row: Row) -> Kline:
    return Kline(
        open_ms=int(row["open_time"]),
        open=float(row["open"]),
        high=float(row["high"]),
        low=float(row["low"]),
        close=float(row["close"]),
        volume=float(row["volume"]),
        quote_volume=float(row["quote_volume"]),
    )


def _funding(row: Row) -> Funding:
    return Funding(
        time_ms=int(row["calc_time"]),
        interval_hours=int(row["funding_interval_hours"]),
        rate=float(row["last_funding_rate"]),
    )
