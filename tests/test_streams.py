import pytest
from pydantic import ValidationError

from tradingbot.collector.config import CollectorConfig
from tradingbot.collector.streams import build_routes, stream_url


def test_streams_go_to_their_own_route():
    routes = build_routes(("BTCUSDT",))

    assert [s.name for s in routes["public"]] == ["btcusdt@depth20@100ms"]
    assert [s.name for s in routes["market"]] == [
        "btcusdt@aggTrade",
        "btcusdt@markPrice@1s",
        "btcusdt@forceOrder",
    ]


def test_url_joins_streams():
    routes = build_routes(("BTCUSDT", "ETHUSDT"))

    assert stream_url("wss://host", "public", routes["public"]) == (
        "wss://host/public/stream?streams=btcusdt@depth20@100ms/ethusdt@depth20@100ms"
    )


def test_config_rejects_duplicate_symbols():
    with pytest.raises(ValidationError, match="두 번"):
        CollectorConfig(symbols=("BTCUSDT", "btcusdt"))
