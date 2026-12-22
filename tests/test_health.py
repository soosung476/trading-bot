from tradingbot.collector.health import find_problems

NOW = 1_797_904_800_000


def make_status(**changes):
    return {
        "updated_ms": NOW,
        "disk_low": False,
        "disk_free_gb": 50.0,
        "streams": {
            "btcusdt@depth20@100ms": {"last_recv_ms": NOW, "max_silence": 10},
            "btcusdt@forceOrder": {"last_recv_ms": 0, "max_silence": None},
        },
    } | changes


def test_healthy():
    assert find_problems(make_status(), NOW + 1_000) == []


def test_reports_stopped_collector():
    assert "갱신하지 않음" in find_problems(make_status(), NOW + 60_000)[0]


def test_reports_silent_stream():
    streams = {"btcusdt@depth20@100ms": {"last_recv_ms": NOW - 30_000, "max_silence": 10}}

    assert find_problems(make_status(streams=streams), NOW) == [
        "btcusdt@depth20@100ms에서 데이터가 오지 않음"
    ]


def test_reports_low_disk():
    assert "디스크" in find_problems(make_status(disk_low=True, disk_free_gb=1.2), NOW)[0]
