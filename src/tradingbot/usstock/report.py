"""기록한 미국주식 시세의 품질 리포트: python -m tradingbot.usstock.report <데이터 폴더>"""

import argparse
import sys
import unicodedata
from collections.abc import Iterator, Mapping, Sequence
from compression import zstd
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import orjson

from tradingbot.collector.reader import read_raw

STEP_MS = 50
HORIZONS_MS = (200, 500, 5_000)  # STEP_MS의 배수여야 한다
MISSING = "없음"

type Gap = tuple[int, int]


@dataclass(frozen=True, slots=True)
class Quote:
    recv_ms: int
    event_ms: float | None
    levels: int
    bid: float | None
    ask: float | None

    @property
    def mid(self) -> float | None:
        if self.bid is None or self.ask is None:
            return None
        return (self.bid + self.ask) / 2

    @property
    def spread_bp(self) -> float | None:
        if self.bid is None or self.ask is None:
            return None
        return (self.ask - self.bid) / ((self.bid + self.ask) / 2) * 10_000


@dataclass(frozen=True)
class Summary:
    """값을 계산할 자료가 없는 항목은 None이다."""

    quote_delay_median_ms: float | None
    quote_delay_p95_ms: float | None
    trade_delay_median_ms: float | None
    trade_delay_p95_ms: float | None
    max_levels: int | None
    spread_median_bp: float | None
    mid_change_bp: Mapping[int, float | None]


def parse_quote(recv_ms: int, message: Mapping[str, Any]) -> Quote:
    data = message.get("data") or {}
    asks = _prices(data.get("ask_list"))
    bids = _prices(data.get("bid_list"))
    return Quote(
        recv_ms=recv_ms,
        event_ms=_positive(data.get("data_time_ms")),
        levels=max(len(asks), len(bids)),
        bid=max(bids, default=None),
        ask=min(asks, default=None),
    )


def parse_trade_delays(recv_ms: int, message: Mapping[str, Any]) -> list[float]:
    """한 메시지에 담긴 체결마다 도착 지연(ms)을 구한다."""
    trades = (message.get("data") or {}).get("ticker_list") or []
    times = (_positive(trade.get("time_ms")) for trade in trades)
    return [recv_ms - time_ms for time_ms in times if time_ms is not None]


def summarize(quotes: Sequence[Quote], trade_delays_ms: Sequence[float], gaps: Sequence[Gap]) -> Summary:
    quote_delays = [quote.recv_ms - quote.event_ms for quote in quotes if quote.event_ms is not None]
    spreads = [spread for quote in quotes if (spread := quote.spread_bp) is not None]
    return Summary(
        quote_delay_median_ms=percentile(quote_delays, 50),
        quote_delay_p95_ms=percentile(quote_delays, 95),
        trade_delay_median_ms=percentile(trade_delays_ms, 50),
        trade_delay_p95_ms=percentile(trade_delays_ms, 95),
        max_levels=max((quote.levels for quote in quotes), default=None),
        spread_median_bp=percentile(spreads, 50),
        mid_change_bp=mean_mid_change_bp(quotes, gaps),
    )


def percentile(values: Sequence[float], percent: float) -> float | None:
    """순위가 두 값 사이에 떨어지면 선형 보간한다."""
    if not values:
        return None
    ordered = sorted(values)
    rank = (len(ordered) - 1) * percent / 100
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def mean_mid_change_bp(quotes: Sequence[Quote], gaps: Sequence[Gap]) -> dict[int, float | None]:
    """50ms 간격의 시점마다 그때와 h ms 뒤의 마지막 중간가를 비교한 절댓값의 평균."""
    totals = dict.fromkeys(HORIZONS_MS, 0.0)
    counts = dict.fromkeys(HORIZONS_MS, 0)
    for mids in _sampled_mids(quotes, gaps):
        for horizon_ms in HORIZONS_MS:
            shift = horizon_ms // STEP_MS
            for index in range(len(mids) - shift):
                totals[horizon_ms] += abs(mids[index + shift] / mids[index] - 1) * 10_000
            counts[horizon_ms] += max(len(mids) - shift, 0)
    return {h: totals[h] / counts[h] if counts[h] else None for h in HORIZONS_MS}


def _sampled_mids(quotes: Sequence[Quote], gaps: Sequence[Gap]) -> Iterator[list[float]]:
    """끊김 없이 받은 구간마다, 첫 중간가부터 50ms 간격으로 그때의 마지막 중간가를 돌려준다.

    누락 구간이 끝나도 이 종목의 새 호가가 오기 전까지는 중간가를 모르므로 옛 값을 이어 쓰지 않는다.
    """
    if not quotes:
        return
    ordered = sorted(quotes, key=lambda quote: quote.recv_ms)
    priced = [(quote.recv_ms, mid) for quote in ordered if (mid := quote.mid) is not None]
    last_ms = ordered[-1].recv_ms
    for start_ms, end_ms in _received_spans(ordered[0].recv_ms, last_ms, gaps):
        inside = [(recv_ms, mid) for recv_ms, mid in priced if start_ms <= recv_ms <= end_ms]
        if not inside:
            continue
        sampled = []
        position = 0
        for at_ms in range(inside[0][0], end_ms + 1, STEP_MS):
            while position + 1 < len(inside) and inside[position + 1][0] <= at_ms:
                position += 1
            sampled.append(inside[position][1])
        yield sampled


def _received_spans(first_ms: int, last_ms: int, gaps: Sequence[Gap]) -> Iterator[tuple[int, int]]:
    """자료의 처음부터 끝까지에서 누락 구간을 뺀 나머지 구간(양 끝 포함)."""
    start_ms = first_ms
    for from_ms, to_ms in sorted(gaps):
        yield start_ms, min(from_ms, last_ms)
        start_ms = max(start_ms, from_ms, to_ms)
    yield start_ms, last_ms


def _positive(value: Any) -> float | None:
    """비어 있거나 0인 시각과 가격은 값이 없는 것으로 본다."""
    try:
        number = float(value)
    except TypeError, ValueError:
        return None
    return number if number > 0 else None


def _prices(levels: Sequence[Mapping[str, Any]] | None) -> list[float]:
    prices = (_positive(level.get("price")) for level in levels or [])
    return [price for price in prices if price is not None]


def summarize_folder(data_dir: Path) -> dict[str, Summary]:
    raw = data_dir / "raw"
    gaps = _read_gaps(data_dir / "gaps")
    symbols = {
        path.name for kind in ("order_book", "ticker") for path in (raw / kind).glob("*") if path.is_dir()
    }
    summaries = {}
    for symbol in sorted(symbols):
        lost: list[Gap] = []
        quotes = [parse_quote(*record) for record in _read_kind(raw / "order_book" / symbol, lost)]
        delays = [
            delay
            for record in _read_kind(raw / "ticker" / symbol, [])
            for delay in parse_trade_delays(*record)
        ]
        summaries[symbol] = summarize(quotes, delays, gaps.get(symbol, []) + lost)
    return summaries


def _read_kind(folder: Path, lost: list[Gap]) -> Iterator[tuple[int, dict[str, Any]]]:
    """저장된 시세를 차례로 읽는다. 깨진 파일은 읽은 데까지만 쓰고, 읽지 못한 구간을 lost에 더한다."""
    last_ms = None
    damaged = False
    for path in sorted(folder.glob("*/*.jsonl.zst")):
        try:
            for recv_ms, message in read_raw(path):
                if damaged and last_ms is not None:
                    lost.append((last_ms, recv_ms))
                damaged = False
                last_ms = recv_ms
                yield recv_ms, message
        except (ValueError, zstd.ZstdError) as error:
            damaged = True
            print(f"경고: 시세 파일을 끝까지 읽지 못함: {path}({type(error).__name__})", file=sys.stderr)


def _read_gaps(folder: Path) -> dict[str, list[Gap]]:
    gaps: dict[str, list[Gap]] = {}
    for path in sorted(folder.glob("*.jsonl")):
        for number, line in enumerate(path.read_bytes().splitlines(), start=1):
            try:
                record = orjson.loads(line)
                symbols, gap = list(record["symbols"]), (int(record["from_ms"]), int(record["to_ms"]))
            except KeyError, TypeError, ValueError:
                # 기록기가 쓰다가 죽으면 줄이 잘린다. 나머지 기록으로는 리포트를 낼 수 있다.
                print(f"경고: 깨진 누락 기록을 건너뜀: {path} {number}번째 줄", file=sys.stderr)
                continue
            for symbol in symbols:
                gaps.setdefault(symbol, []).append(gap)
    return gaps


def format_table(summaries: Mapping[str, Summary]) -> str:
    """지표가 많아 종목을 열로, 지표를 행으로 놓는다."""
    items = list(summaries.values())
    rows = [
        ["지표", *summaries],
        ["호가 도착 지연 중앙값(ms)", *(_text(s.quote_delay_median_ms, 1) for s in items)],
        ["호가 도착 지연 95백분위(ms)", *(_text(s.quote_delay_p95_ms, 1) for s in items)],
        ["체결 도착 지연 중앙값(ms)", *(_text(s.trade_delay_median_ms, 1) for s in items)],
        ["체결 도착 지연 95백분위(ms)", *(_text(s.trade_delay_p95_ms, 1) for s in items)],
        ["호가 단계 수 최댓값", *(_text(s.max_levels, 0) for s in items)],
        ["호가 차이 중앙값(bp)", *(_text(s.spread_median_bp, 2) for s in items)],
    ]
    for horizon_ms in HORIZONS_MS:
        label = f"{horizon_ms / 1000:g}초 뒤 중간가 변화 크기 평균(bp)"
        rows.append([label, *(_text(s.mid_change_bp[horizon_ms], 2) for s in items)])
    widths = [max(map(_width, column)) for column in zip(*rows, strict=True)]
    return "\n".join(
        "  ".join(
            [row[0] + " " * (widths[0] - _width(row[0]))]
            + [" " * (width - _width(cell)) + cell for cell, width in zip(row[1:], widths[1:], strict=True)]
        )
        for row in rows
    )


def _text(value: float | None, digits: int) -> str:
    return MISSING if value is None else f"{value:.{digits}f}"


def _width(text: str) -> int:
    """터미널에서 차지하는 칸 수. 한글은 두 칸이다."""
    return sum(2 if unicodedata.east_asian_width(char) in "WF" else 1 for char in text)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tradingbot.usstock.report", description="미국주식 시세 품질 리포트"
    )
    parser.add_argument("data_dir", type=Path, help="기록기의 데이터 폴더")
    data_dir: Path = parser.parse_args(argv).data_dir
    summaries = summarize_folder(data_dir)
    if not summaries:
        print(f"기록한 시세가 없습니다: {data_dir}", file=sys.stderr)
        return 1
    print(format_table(summaries))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
