import zipfile
from datetime import UTC, date, datetime

import pytest

from tradingbot.history.config import HistoryConfig
from tradingbot.history.reader import (
    Funding,
    Gap,
    Kline,
    SealedPeriodError,
    find_gaps,
    read_funding,
    read_klines,
)

HOUR = 3_600_000
KLINE_HEADER = (
    "open_time,open,high,low,close,volume,close_time,quote_volume,count,"
    "taker_buy_volume,taker_buy_quote_volume,ignore"
)
FUNDING_HEADER = "calc_time,funding_interval_hours,last_funding_rate"
KLINE_2020 = (
    "1577836800000,7189.43,7190.52,7170.15,7171.55,2449.049,"
    "1577840399999,17576424.43970,3688,996.198,7149370.76353,0"
)


def ms(*at):
    return int(datetime(*at, tzinfo=UTC).timestamp()) * 1000


@pytest.fixture
def config(tmp_path):
    return HistoryConfig(data_dir=tmp_path, holdout_start=date(2026, 7, 1))


def store(config, path, *lines):
    target = config.data_dir / "history" / path
    target.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target, "w") as archive:
        archive.writestr(target.with_suffix(".csv").name, "".join(f"{line}\n" for line in lines))


def bar(open_ms):
    return f"{open_ms},1,2,0.5,1.5,10,{open_ms + HOUR - 1},15,3,4,6,0"


def store_hours(config, month, *hours):
    store(config, f"klines/BTCUSDT/1h/BTCUSDT-1h-{month}.zip", KLINE_HEADER, *map(bar, hours))


def store_funding(config, month, *times):
    path = f"fundingRate/BTCUSDT/BTCUSDT-fundingRate-{month}.zip"
    store(config, path, FUNDING_HEADER, *(f"{time},8,0.0001" for time in times))


def hours(start, end):
    return range(start, end, HOUR)


@pytest.mark.parametrize("header", [[], [KLINE_HEADER]])
def test_klines_with_and_without_header_read_the_same(config, header):
    store(config, "klines/BTCUSDT/1h/BTCUSDT-1h-2020-01.zip", *header, KLINE_2020)

    assert read_klines(config, "BTCUSDT", "1h", ms(2020, 1, 1), ms(2020, 2, 1)) == [
        Kline(
            open_ms=1_577_836_800_000,
            open=7189.43,
            high=7190.52,
            low=7170.15,
            close=7171.55,
            volume=2449.049,
            quote_volume=17576424.4397,
        )
    ]


def test_daily_klines_of_a_symbol_with_chinese_name(config):
    day = ms(2026, 5, 3)
    store(config, "klines/币安人生USDT/1d/币安人生USDT-1d-2026-05.zip", KLINE_HEADER, bar(day))

    assert [k.open_ms for k in read_klines(config, "币安人生USDT", "1d", day, day + 1)] == [day]


def test_period_includes_start_and_excludes_end_across_months(config):
    december, january = ms(2025, 12, 31, 22), ms(2026, 1, 1)
    store_hours(config, "2026-01", *hours(january, january + 4 * HOUR))
    store_hours(config, "2025-12", *hours(december, january))

    klines = read_klines(config, "BTCUSDT", "1h", december + HOUR, january + 2 * HOUR)

    assert [k.open_ms for k in klines] == list(hours(december + HOUR, january + 2 * HOUR))


def test_funding_period_includes_start_and_excludes_end_across_months(config):
    december = [ms(2025, 12, 31, hour) for hour in (0, 8, 16)]
    january = [ms(2026, 1, 1, hour) for hour in (0, 8, 16)]
    store_funding(config, "2026-01", *january)
    store_funding(config, "2025-12", *december)

    funding = read_funding(config, "BTCUSDT", december[1], january[1])

    assert [f.time_ms for f in funding] == [december[1], december[2], january[0]]


def test_funding_time_is_kept_as_recorded(config):
    store(
        config,
        "fundingRate/BTCUSDT/BTCUSDT-fundingRate-2026-06.zip",
        FUNDING_HEADER,
        "1780272000001,8,0.00005703",
        "1780300800000,4,-0.0001",
        "1780329600007,8,0",
    )

    assert read_funding(config, "BTCUSDT", ms(2026, 6, 1), ms(2026, 7, 1)) == [
        Funding(time_ms=1_780_272_000_001, interval_hours=8, rate=0.00005703),
        Funding(time_ms=1_780_300_800_000, interval_hours=4, rate=-0.0001),
        Funding(time_ms=1_780_329_600_007, interval_hours=8, rate=0),
    ]


@pytest.mark.parametrize(
    ("start", "end"),
    [
        (ms(2026, 6, 1), ms(2026, 7, 1) + 1),
        (ms(2026, 7, 1), ms(2026, 7, 2)),
        (ms(2026, 9, 1), ms(2026, 10, 1)),
    ],
)
def test_sealed_period_cannot_be_read(config, start, end):
    store_hours(config, "2026-07", ms(2026, 7, 1))
    store(config, "fundingRate/BTCUSDT/BTCUSDT-fundingRate-2026-07.zip", FUNDING_HEADER)

    with pytest.raises(SealedPeriodError, match="2026-07-01"):
        read_klines(config, "BTCUSDT", "1h", start, end)
    with pytest.raises(SealedPeriodError):
        read_funding(config, "BTCUSDT", start, end)


def test_sealed_files_on_disk_are_never_returned(config):
    last = ms(2026, 6, 30, 23)
    store_hours(config, "2026-06", last)
    # 봉인된 달의 파일은 열지도 않아야 하므로, 열면 티가 나게 앞 달의 봉을 넣어 둔다.
    store_hours(config, "2026-07", last - HOUR, ms(2026, 7, 1), ms(2026, 7, 1, 5))

    klines = read_klines(config, "BTCUSDT", "1h", ms(2026, 6, 1), ms(2026, 7, 1))

    assert [k.open_ms for k in klines] == [last]
    assert find_gaps(config, "BTCUSDT") == []


def test_sealed_rows_in_an_open_month_are_not_returned(config):
    last = ms(2026, 6, 30, 23)
    store_hours(config, "2026-06", last, last + HOUR)

    klines = read_klines(config, "BTCUSDT", "1h", ms(2026, 6, 1), ms(2026, 7, 1))

    assert [k.open_ms for k in klines] == [last]


def test_sealed_funding_rows_in_an_open_month_are_not_returned(config):
    last = ms(2026, 6, 30, 16)
    store_funding(config, "2026-06", last, ms(2026, 7, 1), ms(2026, 7, 1, 8))

    funding = read_funding(config, "BTCUSDT", ms(2026, 6, 1), ms(2026, 7, 1))

    assert [f.time_ms for f in funding] == [last]


def test_gaps_inside_a_month_and_across_months(config):
    january, february, end = ms(2026, 1, 1), ms(2026, 2, 1), ms(2026, 3, 1)
    missing = {
        *hours(january + 5 * HOUR, january + 6 * HOUR),
        *hours(february - 3 * HOUR, february + 2 * HOUR),
    }
    store_hours(config, "2026-01", *(t for t in hours(january + HOUR, february) if t not in missing))
    store_hours(config, "2026-02", *(t for t in hours(february, end) if t not in missing))

    assert find_gaps(config, "BTCUSDT") == [
        Gap(january + 5 * HOUR, january + 6 * HOUR),
        Gap(february - 3 * HOUR, february + 2 * HOUR),
    ]


def test_missing_month_file_is_one_gap(config):
    store_hours(config, "2026-01", *hours(ms(2026, 1, 1), ms(2026, 2, 1)))
    store_hours(config, "2026-03", *hours(ms(2026, 3, 1), ms(2026, 4, 1)))

    assert find_gaps(config, "BTCUSDT") == [Gap(ms(2026, 2, 1), ms(2026, 3, 1))]


def test_no_gaps(config):
    store_hours(config, "2026-01", *hours(ms(2026, 1, 9), ms(2026, 2, 1)))
    store_hours(config, "2026-02", *hours(ms(2026, 2, 1), ms(2026, 2, 5)))

    assert find_gaps(config, "BTCUSDT") == []


def test_gaps_do_not_depend_on_row_order(config):
    start = ms(2026, 1, 1)
    store_hours(config, "2026-01", *(start + hour * HOUR for hour in (4, 0, 5, 1, 2)))

    assert find_gaps(config, "BTCUSDT") == [Gap(start + 3 * HOUR, start + 4 * HOUR)]


def test_symbol_that_was_never_downloaded_is_an_error(config):
    # 빈 결과를 돌려주면 빠진 봉이 없다는 뜻으로 읽힌다.
    with pytest.raises(FileNotFoundError, match="받은 파일이 없습니다"):
        find_gaps(config, "BTCUSDT")


def test_folder_without_a_readable_month_is_an_error(config):
    folder = config.history_dir / "klines/BTCUSDT/1h"
    folder.mkdir(parents=True)
    with pytest.raises(FileNotFoundError, match="받은 파일이 없습니다"):
        find_gaps(config, "BTCUSDT")

    store_hours(config, "2026-07", ms(2026, 7, 1))
    with pytest.raises(FileNotFoundError, match="받은 파일이 없습니다"):
        find_gaps(config, "BTCUSDT")


def test_period_without_a_downloaded_month_is_empty(config):
    store_hours(config, "2026-01", ms(2026, 1, 1))

    assert read_klines(config, "BTCUSDT", "1h", ms(2026, 3, 1), ms(2026, 4, 1)) == []


def test_empty_period_is_an_error(config):
    with pytest.raises(ValueError, match="끝이 시작보다"):
        read_klines(config, "BTCUSDT", "1h", ms(2026, 1, 1), ms(2026, 1, 1))


@pytest.mark.parametrize("lines", [["time,price", "1,2"], [KLINE_HEADER, "1577836800000,1,2"]])
def test_unexpected_format_names_the_file(config, lines):
    store(config, "klines/BTCUSDT/1h/BTCUSDT-1h-2020-01.zip", *lines)

    with pytest.raises(ValueError, match=r"파일 형식이 예상과 다릅니다.*BTCUSDT-1h-2020-01\.zip"):
        read_klines(config, "BTCUSDT", "1h", ms(2020, 1, 1), ms(2020, 2, 1))


def test_damaged_compressed_data_names_the_file(config):
    path = config.history_dir / "klines/BTCUSDT/1h/BTCUSDT-1h-2020-01.zip"
    path.parent.mkdir(parents=True)
    name = "BTCUSDT-1h-2020-01.csv"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(name, KLINE_2020)
    data = bytearray(path.read_bytes())
    data[30 + len(name)] = 0xFF  # 로컬 헤더(30바이트)와 파일 이름 바로 뒤가 압축 데이터의 첫 바이트다.
    path.write_bytes(data)

    with pytest.raises(ValueError, match=r"파일 형식이 예상과 다릅니다.*BTCUSDT-1h-2020-01\.zip"):
        read_klines(config, "BTCUSDT", "1h", ms(2020, 1, 1), ms(2020, 2, 1))
