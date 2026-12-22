import pytest

from tradingbot.collector.continuity import Continuity, Verdict
from tradingbot.collector.streams import AGG_TRADE, DEPTH, FORCE_ORDER, MARK_PRICE, Stream

NEW, DUPLICATE, GAP = Verdict.NEW, Verdict.DUPLICATE, Verdict.GAP


@pytest.mark.parametrize(
    ("kind", "messages", "expected"),
    [
        pytest.param(
            DEPTH,
            [{"pu": 1, "u": 5}, {"pu": 5, "u": 9}, {"pu": 5, "u": 9}, {"pu": 12, "u": 15}],
            [NEW, NEW, DUPLICATE, GAP],
            id="호가",
        ),
        pytest.param(DEPTH, [{"pu": 1, "u": 5}, {"pu": 3, "u": 8}], [NEW, NEW], id="겹친 호가는 누락이 아님"),
        pytest.param(
            AGG_TRADE, [{"a": 1}, {"a": 2}, {"a": 2}, {"a": 4}], [NEW, NEW, DUPLICATE, GAP], id="체결"
        ),
        pytest.param(
            MARK_PRICE,
            [{"E": 1000}, {"E": 2000}, {"E": 2000}, {"E": 9000}],
            [NEW, NEW, DUPLICATE, GAP],
            id="기준 가격",
        ),
        pytest.param(FORCE_ORDER, [{"E": 1000}, {"E": 90_000}], [NEW, NEW], id="청산은 드문 것이 정상"),
    ],
)
def test_verdicts(kind, messages, expected):
    continuity = Continuity()
    stream = Stream("BTCUSDT", kind)

    assert [continuity.check(stream, message).verdict for message in messages] == expected


def test_restored_number_reveals_downtime():
    stream = Stream("BTCUSDT", AGG_TRADE)
    continuity = Continuity({stream.name: 100})

    check = continuity.check(stream, {"a": 110})

    assert (check.verdict, check.previous, check.current) == (GAP, 100, 110)
