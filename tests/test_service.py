"""가짜 거래소 서버를 띄워 끊김, 침묵, 재시작 상황에서 수집기가 어떻게 동작하는지 확인한다."""

import asyncio
import json
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from urllib.parse import parse_qs, urlsplit

import pytest
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from tradingbot.collector.config import CollectorConfig
from tradingbot.collector.reader import read_raw
from tradingbot.collector.service import Collector
from tradingbot.collector.streams import AGG_TRADE, KINDS

TRADES = "btcusdt@aggTrade"


class FakeExchange:
    def __init__(self):
        self.port = 0
        self.accepted = 0
        self.clients = {}

    async def handle(self, ws):
        self.accepted += 1
        self.clients[ws] = set(parse_qs(urlsplit(ws.request.path).query)["streams"][0].split("/"))
        try:
            await ws.wait_closed()
        finally:
            del self.clients[ws]

    def subscribers(self, stream):
        return [ws for ws, streams in self.clients.items() if stream in streams]

    async def publish(self, stream, **data):
        for ws in self.subscribers(stream):
            with suppress(ConnectionClosed):
                await ws.send(json.dumps({"stream": stream, "data": data}))


@pytest.fixture
async def exchange():
    fake = FakeExchange()
    async with serve(fake.handle, "127.0.0.1", 0) as server:
        fake.port = next(iter(server.sockets)).getsockname()[1]
        yield fake


@pytest.fixture
def config(exchange, tmp_path):
    return CollectorConfig(
        symbols=("BTCUSDT",),
        data_dir=tmp_path,
        ws_host=f"ws://127.0.0.1:{exchange.port}",
        flush_seconds=0.05,
    )


@asynccontextmanager
async def running(config, kinds=KINDS):
    stop = asyncio.Event()
    collector = Collector(config, kinds)
    task = asyncio.create_task(collector.run(stop))
    try:
        yield collector
    finally:
        stop.set()
        await asyncio.wait_for(task, 10)


async def until(condition, seconds=10):
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.01)


def stats(collector, stream=TRADES):
    return collector.status()["streams"][stream]


def recorded(config, kind, symbol="BTCUSDT"):
    files = sorted((config.data_dir / "raw" / kind / symbol).rglob("*.zst"))
    return [message["data"] for path in files for _, message in read_raw(path)]


def gaps(config):
    files = sorted((config.data_dir / "gaps").glob("*.jsonl"))
    return [json.loads(line) for path in files for line in path.read_text().splitlines()]


async def test_each_message_is_recorded_once(exchange, config):
    async with running(config) as collector:
        await until(lambda: len(exchange.clients) == 4)
        for n in range(100, 105):
            await exchange.publish(TRADES, a=n, E=n)
        await until(lambda: stats(collector)["messages"] == 5 and stats(collector)["duplicates"] == 5)

    assert [data["a"] for data in recorded(config, "aggTrade")] == [100, 101, 102, 103, 104]
    assert gaps(config) == []


async def test_other_connection_covers_a_drop(exchange, config):
    async with running(config) as collector:
        await until(lambda: len(exchange.clients) == 4)
        await exchange.publish(TRADES, a=100, E=100)
        await until(lambda: stats(collector)["duplicates"] == 1)

        exchange.subscribers(TRADES)[0].transport.abort()
        await until(lambda: len(exchange.subscribers(TRADES)) == 1)
        await exchange.publish(TRADES, a=101, E=101)
        await until(lambda: stats(collector)["messages"] == 2)

        await until(lambda: len(exchange.subscribers(TRADES)) == 2)  # 끊긴 쪽도 다시 붙는다

    assert [data["a"] for data in recorded(config, "aggTrade")] == [100, 101]
    assert gaps(config) == []


async def test_scheduled_rotation_loses_nothing(exchange, config):
    short = config.model_copy(update={"connection_hours": 4 / 3600})
    async with running(short, [AGG_TRADE]) as collector:
        await until(lambda: len(exchange.clients) == 2)
        sent = 0
        while exchange.accepted < 3:  # 한쪽이 교대하고 다시 붙을 때까지 계속 보낸다
            await exchange.publish(TRADES, a=sent, E=sent)
            sent += 1
            await asyncio.sleep(0.01)
        await until(lambda: stats(collector)["messages"] == sent)
        assert collector.status()["reconnects"] == 0

    assert [data["a"] for data in recorded(short, "aggTrade")] == list(range(sent))
    assert gaps(short) == []


async def test_missing_messages_are_logged(exchange, config):
    async with running(config) as collector:
        await until(lambda: len(exchange.clients) == 4)
        await exchange.publish(TRADES, a=100, E=1000)
        await exchange.publish(TRADES, a=105, E=6000)
        await until(lambda: stats(collector)["messages"] == 2)

    assert gaps(config) == [
        {"stream": TRADES, "from_sequence": 100, "to_sequence": 105, "from_ms": 1000, "to_ms": 6000}
    ]


async def test_downtime_is_logged_after_restart(exchange, config):
    async with running(config) as collector:
        await until(lambda: len(exchange.clients) == 4)
        await exchange.publish(TRADES, a=100, E=1000)
        await until(lambda: stats(collector)["messages"] == 1)
    await until(lambda: not exchange.clients)

    async with running(config) as collector:
        await until(lambda: len(exchange.clients) == 4)
        await exchange.publish(TRADES, a=110, E=9000)
        await until(lambda: stats(collector)["messages"] == 1)

    assert [(gap["from_sequence"], gap["to_sequence"]) for gap in gaps(config)] == [(100, 110)]


async def test_silent_stream_triggers_reconnect(exchange, config):
    async with running(config, [replace(AGG_TRADE, max_silence=0.2)]):
        await until(lambda: exchange.accepted > 2)


async def test_unreadable_message_is_kept(exchange, config):
    async with running(config) as collector:
        await until(lambda: len(exchange.clients) == 4)
        await exchange.publish(TRADES, changed=True)
        await until(lambda: collector.status()["unknown_messages"] == 2)

    assert recorded(config, "unknown", "ALL") == [{"changed": True}] * 2


async def test_stops_writing_when_disk_is_low(exchange, config):
    full = config.model_copy(update={"min_free_gb": 1e9})
    async with running(full) as collector:
        await until(lambda: len(exchange.clients) == 4)
        await exchange.publish(TRADES, a=100, E=100)
        await asyncio.sleep(0.2)
        assert collector.status()["disk_low"]

    assert recorded(full, "aggTrade") == []
