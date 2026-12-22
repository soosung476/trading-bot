import json

import pytest

from tradingbot.collector.writer import RawWriter
from tradingbot.usstock.report import Quote, main, mean_mid_change_bp, parse_quote, percentile, summarize

START = 1_797_904_800_000  # 2026-12-22 02:00:00 UTC
AAPL = "US.AAPL"


def book(delay_ms, bids, asks, at_ms):
    """at_ms에 받았고 delay_ms만큼 늦은 호가 메시지."""
    return {
        "timestamp": at_ms,
        "type": "ORDER_BOOK",
        "symbol": AAPL,
        "data": {
            "data_time_ms": at_ms - delay_ms,
            "bid_list": [{"price": price, "volume": 100} for price in bids],
            "ask_list": [{"price": price, "volume": 100} for price in asks],
        },
    }


def ticks(delays_ms, at_ms):
    trades = [{"time_ms": at_ms - delay, "price": 100.0, "volume": 1} for delay in delays_ms]
    return {"timestamp": at_ms, "type": "TICKER", "symbol": AAPL, "data": {"ticker_list": trades}}


def quote(offset_ms, mid):
    return Quote(recv_ms=START + offset_ms, event_ms=None, levels=1, bid=mid, ask=mid)


def empty_quote(offset_ms):
    return Quote(recv_ms=START + offset_ms, event_ms=None, levels=0, bid=None, ask=None)


def save(root, kind, symbol, records):
    writer = RawWriter(root / "raw")
    for recv_ms, message in records:
        writer.write(kind, symbol, recv_ms, json.dumps(message))
    writer.close()


def save_gap(root, symbols, from_ms, to_ms):
    (root / "gaps").mkdir(exist_ok=True)
    with (root / "gaps" / "2026-12-22.jsonl").open("a") as file:
        file.write(json.dumps({"symbols": symbols, "from_ms": from_ms, "to_ms": to_ms}) + "\n")


def table(output):
    """출력한 표를 {종목: [지표 값, …]}로 바꾼다."""
    header, *rows = output.splitlines()
    symbols = header.split()[1:]
    cells = [row.split()[-len(symbols) :] for row in rows]
    return {symbol: [row[index] for row in cells] for index, symbol in enumerate(symbols)}


def test_report_matches_hand_calculation(tmp_path, capsys):
    # 중간가는 0ms에 100, 5000ms에 101, 마지막 호가(5200ms)에도 101이다.
    save(
        tmp_path,
        "order_book",
        AAPL,
        [
            (START, book(10, [99.9, 99.8], [100.1, 100.2, 100.3], START)),
            (START + 5_000, book(20, [100.0], [102.0], START + 5_000)),
            (START + 5_200, book(40, [100.5], [101.5], START + 5_200)),
        ],
    )
    save(
        tmp_path,
        "ticker",
        AAPL,
        [(START, ticks([100, 200], START)), (START + 1, ticks([300], START + 1))],
    )

    assert main([str(tmp_path)]) == 0

    output = capsys.readouterr().out
    assert [line.split("  ")[0] for line in output.splitlines()] == [
        "지표",
        "호가 도착 지연 중앙값(ms)",
        "호가 도착 지연 95백분위(ms)",
        "체결 도착 지연 중앙값(ms)",
        "체결 도착 지연 95백분위(ms)",
        "호가 단계 수 최댓값",
        "호가 차이 중앙값(bp)",
        "0.2초 뒤 중간가 변화 크기 평균(bp)",
        "0.5초 뒤 중간가 변화 크기 평균(bp)",
        "5초 뒤 중간가 변화 크기 평균(bp)",
    ]
    assert table(output)[AAPL] == [
        "20.0",  # 10, 20, 40의 가운데
        "38.0",  # 20 + (40 - 20) x 0.9
        "200.0",  # 100, 200, 300의 가운데
        "290.0",  # 200 + (300 - 200) x 0.9
        "3",  # 첫 호가의 매도 3단계
        "99.01",  # 20bp, 2/101 = 198.02bp, 1/101 = 99.01bp의 가운데
        "3.96",  # 시점 0..5000의 101개 중 4800, 4850, 4900, 4950의 4개만 100bp: 400 / 101
        "5.26",  # 시점 0..4700의 95개 중 4500..4700의 5개만 100bp: 500 / 95
        "100.00",  # 시점 0..200의 5개 모두 100bp
    ]


def test_mid_change_counts_only_points_whose_horizon_is_inside_the_data():
    # 0.5초: 시점 0, 50, 100 가운데 0은 500(변화 없음), 50과 100은 550과 600(100bp)과 비교한다.
    changes = mean_mid_change_bp([quote(0, 100.0), quote(550, 101.0), quote(600, 101.0)], [])

    assert changes[500] == pytest.approx(200 / 3)
    assert changes[200] == pytest.approx(400 / 9 * 2 / 4)  # 시점 0..400의 9개 중 350, 400의 2개
    assert changes[5_000] is None


def test_mid_change_averages_absolute_values():
    # 시점 0은 100 -> 101(+100bp), 시점 50은 100 -> 99(-100bp)이다. 부호를 살리면 평균이 0이 된다.
    changes = mean_mid_change_bp([quote(0, 100.0), quote(200, 101.0), quote(250, 99.0)], [])

    assert changes[200] == pytest.approx(100.0)


def test_mid_change_skips_points_that_cross_a_gap():
    quotes = [quote(0, 100.0), quote(200, 100.0), quote(1_000, 110.0), quote(1_200, 110.0)]

    with_gap = mean_mid_change_bp(quotes, [(START + 200, START + 1_000)])

    assert mean_mid_change_bp(quotes, [])[200] > 0
    assert with_gap[200] == 0.0  # 누락 앞뒤의 시점 0과 1000만 남는다
    assert with_gap[500] is None


def test_price_from_before_a_gap_is_not_reused_after_it():
    # 1000ms에 다른 종목부터 다시 들어왔고, 이 종목의 새 호가는 1500ms에야 왔다.
    quotes = [quote(0, 100.0), quote(1_500, 110.0), quote(1_700, 110.0)]

    changes = mean_mid_change_bp(quotes, [(START + 100, START + 1_000)])

    assert changes[200] == 0.0


def test_overlapping_gaps_are_all_excluded():
    quotes = [quote(0, 100.0), quote(400, 105.0), quote(1_000, 110.0), quote(1_200, 110.0)]

    changes = mean_mid_change_bp(quotes, [(START, START + 1_000), (START + 100, START + 300)])

    assert changes[200] == 0.0


@pytest.mark.parametrize(
    ("values", "percent", "expected"),
    [([], 50, None), ([7], 95, 7), ([1, 2], 50, 1.5), ([4, 1, 3, 2, 5], 95, 4.8)],
)
def test_percentile(values, percent, expected):
    assert percentile(values, percent) == pytest.approx(expected)


@pytest.mark.parametrize(
    ("bids", "asks", "levels"),
    [([], [100.0, 100.1], 2), ([100.0], [], 1), ([], [], 0), ([0], [100.0], 1), ([""], ["100.0"], 1)],
)
def test_one_sided_quote_has_no_mid_or_spread(bids, asks, levels):
    parsed = parse_quote(START, book(5, bids, asks, START))

    assert (parsed.mid, parsed.spread_bp, parsed.levels) == (None, None, levels)
    assert parsed.event_ms == START - 5


def test_quote_uses_best_prices_and_accepts_text_numbers():
    parsed = parse_quote(START, book(5, ["99.0", "99.5"], ["100.5", "101.0"], START))

    assert (parsed.bid, parsed.ask) == (99.5, 100.5)


def test_last_mid_is_kept_while_one_side_is_empty():
    changes = mean_mid_change_bp([quote(0, 100.0), empty_quote(100), quote(200, 101.0)], [])

    assert changes[200] == pytest.approx(100.0)


def test_summary_without_any_records_has_no_values():
    summary = summarize([], [], [])

    assert summary.max_levels is None
    assert summary.quote_delay_p95_ms is None
    assert summary.trade_delay_median_ms is None
    assert summary.spread_median_bp is None
    assert set(summary.mid_change_bp.values()) == {None}


def test_report_marks_missing_values_and_continues(tmp_path, capsys):
    good = [(START + n * 200, book(10, [99.0], [101.0], START + n * 200)) for n in range(30)]
    save(tmp_path, "order_book", AAPL, good)
    save(tmp_path, "order_book", "US.EMPTY", [(START, book(10, [], [100.0], START))])
    save(tmp_path, "ticker", "US.TICK", [(START, ticks([30], START))])

    assert main([str(tmp_path)]) == 0

    result = table(capsys.readouterr().out)
    assert result[AAPL] == ["10.0", "10.0", "없음", "없음", "1", "200.00", "0.00", "0.00", "0.00"]
    assert result["US.EMPTY"] == ["10.0", "10.0", "없음", "없음", "1", *["없음"] * 4]
    assert result["US.TICK"] == ["없음", "없음", "30.0", "30.0", *["없음"] * 5]


def test_gap_file_applies_only_to_listed_symbols(tmp_path, capsys):
    records = [
        (START, book(10, [100.0], [100.0], START)),
        (START + 200, book(10, [101.0], [101.0], START + 200)),
    ]
    save(tmp_path, "order_book", AAPL, records)
    save(tmp_path, "order_book", "US.NVDA", records)
    save_gap(tmp_path, ["US.NVDA"], START, START + 200)

    assert main([str(tmp_path)]) == 0

    result = table(capsys.readouterr().out)
    assert result[AAPL][6] == "100.00"
    assert result["US.NVDA"][6] == "없음"


@pytest.mark.parametrize("broken", ['{"symbols": ["US.AA', '{"symbols": ["US.AAPL"]}', "3"])
def test_broken_gap_line_is_skipped_with_a_warning(tmp_path, capsys, broken):
    records = [
        (START, book(10, [100.0], [100.0], START)),
        (START + 200, book(10, [101.0], [101.0], START + 200)),
    ]
    save(tmp_path, "order_book", AAPL, records)
    save(tmp_path, "order_book", "US.NVDA", records)
    save_gap(tmp_path, ["US.TSLA"], START, START + 200)
    path = tmp_path / "gaps" / "2026-12-22.jsonl"
    with path.open("a") as file:
        file.write(broken + "\n")
    save_gap(tmp_path, ["US.NVDA"], START, START + 200)

    assert main([str(tmp_path)]) == 0

    captured = capsys.readouterr()
    [warning] = captured.err.splitlines()
    assert str(path) in warning
    assert "2번째 줄" in warning
    result = table(captured.out)
    assert result[AAPL][6] == "100.00"
    assert result["US.NVDA"][6] == "없음"  # 깨진 줄 뒤의 기록도 쓴다


@pytest.mark.parametrize("cut", [False, True])
def test_damaged_file_is_skipped_with_a_warning(tmp_path, capsys, cut):
    """깨진 파일 앞뒤와 다른 종목은 그대로 계산하고, 읽지 못한 구간은 누락으로 본다."""
    hour = 3_600_000
    records = [
        (START + n * hour + offset, book(10, bids, [bids[0]], START + n * hour + offset))
        for n, bids in enumerate([[100.0], [150.0, 149.0], [200.0]])
        for offset in (0, 200)
    ]
    for symbol in (AAPL, "US.NVDA"):
        save(tmp_path, "order_book", symbol, records)
        save(tmp_path, "ticker", symbol, [(START, ticks([30], START))])
    save_gap(tmp_path, [AAPL], START + 200, START + hour)
    _, path, _ = sorted((tmp_path / "raw" / "order_book" / AAPL).rglob("*.zst"))
    # 뒤쪽만 깨졌으면 그 앞까지는 읽는다.
    path.write_bytes(path.read_bytes() + b"\0" * 64 if cut else b"\0" * 64)
    [damaged_ticks] = (tmp_path / "raw" / "ticker" / AAPL).rglob("*.zst")
    damaged_ticks.write_bytes(b"\0" * 64)

    assert main([str(tmp_path)]) == 0

    captured = capsys.readouterr()
    warnings = captured.err.splitlines()
    assert len(warnings) == 2
    assert str(path) in warnings[0]
    assert str(damaged_ticks) in warnings[1]
    result = table(captured.out)
    # 읽지 못한 구간을 이어 붙이면 100 -> 200 같은 변화가 섞여 0보다 커진다.
    levels = "2" if cut else "1"  # 두 단계 호가는 깨진 파일에만 있다
    assert result[AAPL] == ["10.0", "10.0", "없음", "없음", levels, "0.00", "0.00", "없음", "없음"]
    assert result["US.NVDA"][2] == "30.0"
    assert float(result["US.NVDA"][8]) > 0


def test_records_are_joined_across_hourly_files(tmp_path, capsys):
    before = START - 100
    save(
        tmp_path,
        "order_book",
        AAPL,
        [
            (before, book(10, [100.0], [100.0], before)),
            (before + 200, book(30, [101.0], [101.0], before + 200)),
        ],
    )

    assert main([str(tmp_path)]) == 0

    assert len(list(tmp_path.rglob("*.zst"))) == 2
    values = table(capsys.readouterr().out)[AAPL]
    assert (values[0], values[6]) == ("20.0", "100.00")


def test_folder_without_records_is_an_error(tmp_path, capsys):
    assert main([str(tmp_path)]) == 1

    assert "기록한 시세가 없습니다" in capsys.readouterr().err
