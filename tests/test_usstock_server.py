"""가짜 moomoo 서버와 실제로 연 중계 서버로 화면 파일, 조회 API, 시세 WebSocket을 확인한다."""

import asyncio
import json
import logging
import re
import signal
import socket
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from test_usstock_candles import BUSY, FakeRest, et, history, respond, row
from test_usstock_recorder import APP_KEY, FakeMoomoo, server_tls
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed, InvalidStatus

from tradingbot.usstock import __main__ as cli
from tradingbot.usstock import relay as relay_module
from tradingbot.usstock import server as server_module
from tradingbot.usstock.auth import load_credentials
from tradingbot.usstock.config import RecorderConfig, load_config
from tradingbot.usstock.connection import RetryPolicy
from tradingbot.usstock.relay import Relay, book_message, market_session, quote_message
from tradingbot.usstock.server import StockServer

ROOT = Path(__file__).parents[1]
TUESDAY, SUMMER_TUESDAY = "2026-12-22", "2026-07-21"
NIGHT = et(TUESDAY, "22:00")
DENIED = {"ret_code": -9, "ret_msg": "denied", "error": {"code": "permission_denied", "message": "no quota"}}


def quote(symbol="US.AAPL", **changes):
    data = {
        "data_time_ms": et(TUESDAY, "16:00"),
        "last_price": 200.0,
        "open_price": 198.0,
        "high_price": 205.0,
        "low_price": 195.0,
        "prev_close_price": 160.0,
        "volume": 1234.0,
        "pre_market": {"data_time_ms": et(TUESDAY, "09:29"), "price": 190.0},
        "after_market": {"data_time_ms": et(TUESDAY, "19:59"), "price": 210.0},
        "overnight": {"data_time_ms": et(TUESDAY, "21:59"), "price": 220.0},
    }
    return {"timestamp": 1, "type": "QUOTE", "symbol": symbol, "data": data | changes}


def book(symbol="US.AAPL", price=100.0):
    side = [{"price": price, "volume": 10, "order_count": 1}]
    data = {"data_time_ms": 5, "ask_list": side, "bid_list": []}
    return {"timestamp": 1, "type": "ORDER_BOOK", "symbol": symbol, "data": data}


def kline(end_ms, close=100.0, period="60m", symbol="US.AAPL"):
    bar = {"time_ms": end_ms, "open_price": 99.0, "high_price": 130.0, "low_price": 98.0}
    bar |= {"close_price": close, "volume": 20.0}
    data = {"period": period, "adjust": "forward_exclude_dividend", "kl_list": [bar]}
    return {"timestamp": 1, "type": "KLINE", "symbol": symbol, "data": data}


def state(status):
    return {"timestamp": 1, "type": "MARKET_STATE", "data": {"market": "US", "status": status}}


async def until(condition, seconds=10):
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.fixture
def clock(monkeypatch):
    """중계 서버가 보는 시각. 처음에는 화요일 밤 10시(뉴욕)다."""

    class Clock:
        ms = NIGHT

    monkeypatch.setattr(relay_module, "now_ms", lambda: Clock.ms)
    return Clock


@pytest.fixture
def key_files(tmp_path):
    folder = tmp_path / "keys"
    folder.mkdir()
    pem = Ed25519PrivateKey.generate().private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
    (folder / "private.pem").write_bytes(pem)
    (folder / "api.env").write_text(f"MOOMOO_APP_KEY={APP_KEY}\n")
    return {"app_key_path": folder / "api.env", "private_key_path": folder / "private.pem"}


@pytest.fixture
async def moomoo():
    fake = FakeMoomoo()
    async with serve(fake.handle, "127.0.0.1", 0) as listening:
        fake.port = next(iter(listening.sockets)).getsockname()[1]
        yield fake


@pytest.fixture
async def rest():
    fake = FakeRest(history(row(et(TUESDAY, "15:30"), close=1), row(et(TUESDAY, "16:00"), close=2)))
    async with await asyncio.start_server(fake.handle, "127.0.0.1", 0) as server:
        fake.port = server.sockets[0].getsockname()[1]
        yield fake


@pytest.fixture
def config(moomoo, rest, key_files):
    return RecorderConfig(
        symbols=("US.AAPL", "US.MSFT"),
        ws_url=f"ws://127.0.0.1:{moomoo.port}/ws",
        rest_url=f"http://127.0.0.1:{rest.port}",
        **key_files,
    )


@pytest.fixture
def site(tmp_path):
    folder = tmp_path / "site"
    (folder / "stock").mkdir(parents=True)
    (folder / "index.html").write_text("<p>현황")
    (folder / "stock" / "index.html").write_text("<p>주식")
    (folder / "stock" / "stock.js").write_text("1;")
    (tmp_path / "secret.txt").write_text("TOPSECRET")
    return folder


@asynccontextmanager
async def running(config, site):
    relay = Relay(config, load_credentials(config.app_key_path, config.private_key_path))
    relay._connection._policy = RetryPolicy(max_delay=0.01, uniform=lambda low, high: 0.01)
    server = StockServer(relay, 0, site)
    stop = asyncio.Event()
    task = asyncio.create_task(server.run(stop))
    try:
        await until(lambda: server.port or task.done())
        yield server
    finally:
        stop.set()
        await asyncio.wait_for(task, 10)


async def request(server, target, *headers, method="GET", host=None):
    """HTTP 클라이언트가 경로를 다듬지 않도록 요청을 그대로 보낸다."""
    reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
    lines = [f"{method} {target} HTTP/1.1", f"Host: {host or f'127.0.0.1:{server.port}'}", *headers]
    writer.write("\r\n".join([*lines, "", ""]).encode())
    async with asyncio.timeout(10):
        raw = await reader.read()
    writer.close()
    head, _, body = raw.partition(b"\r\n\r\n")
    status_line, *fields = head.decode().split("\r\n")
    received = dict(field.split(": ", 1) for field in fields)
    return int(status_line.split()[1]), received, body


async def api(server, target, *headers):
    status, _, body = await request(server, "/api/stock/" + target, *headers)
    return status, json.loads(body)


class Browser:
    def __init__(self, ws):
        self.ws = ws
        self.received = []
        self.task = asyncio.create_task(self._read())

    async def _read(self):
        try:
            async for text in self.ws:
                self.received.append(json.loads(text))
        except ConnectionClosed:
            pass

    def of(self, kind):
        return [message for message in self.received if message["type"] == kind]


@asynccontextmanager
async def browser(server, **options):
    url = f"ws://127.0.0.1:{server.port}/api/stock/stream"
    async with connect(url, origin=f"http://127.0.0.1:{server.port}", proxy=None, **options) as ws:
        opened = Browser(ws)
        try:
            yield opened
        finally:
            opened.task.cancel()


# 화면 파일


async def test_site_files_are_served(config, site):
    async with running(config, site) as server:
        for target, body, content_type in (
            ("/", "<p>현황", "text/html; charset=utf-8"),
            ("/stock/", "<p>주식", "text/html; charset=utf-8"),
            ("/stock/index.html?a=1", "<p>주식", "text/html; charset=utf-8"),
            ("/stock/stock.js", "1;", "text/javascript; charset=utf-8"),
        ):
            status, headers, received = await request(server, target)
            assert (status, received.decode()) == (200, body)
            assert headers["Content-Type"] == content_type
            assert headers["Cache-Control"] == "no-store"
        status, headers, _ = await request(server, "/stock")
        assert (status, headers["Location"]) == (302, "/stock/")
        status, headers, _ = await request(server, "//stock")
        assert (status, headers["Location"]) == (302, "/stock/")  # 다른 서버로 보내지 않는다
        for target in ("/missing", "/stock/stock.js/", "/stock/missing.js", "/%00", "/" + "a" * 5000):
            assert (await request(server, target))[0] == 404
        assert (await request(server, "/", method="POST"))[0] == 405


async def test_large_file_arrives_whole(config, site):
    content = bytes(range(256)) * 8000
    (site / "large.bin").write_bytes(content)
    async with running(config, site) as server:
        _, headers, body = await request(server, "/large.bin")
    assert body == content
    assert headers["Content-Type"] == "application/octet-stream"


async def test_files_outside_the_site_are_never_served(config, site, tmp_path):
    (site / "link.txt").symlink_to(tmp_path / "secret.txt")
    (site / "folder").symlink_to(tmp_path)
    (site / "loop").symlink_to(site / "loop")
    (site / "trap").mkdir()
    (site / "trap" / "index.html").symlink_to(tmp_path / "secret.txt")
    (tmp_path / "site-other").mkdir()
    (tmp_path / "site-other" / "index.html").write_text("TOPSECRET")
    async with running(config, site) as server:
        for target in (
            "/../secret.txt",
            "/stock/../../secret.txt",
            "/%2e%2e/secret.txt",
            "/..%2fsecret.txt",
            "/%2e%2e%2fsecret.txt",
            "/%252e%252e/secret.txt",
            "/..%5csecret.txt",
            "/..\\secret.txt",
            "/stock/%2e%2e/%2e%2e/secret.txt",
            "/../site-other/",
            "/../site-other",
            f"/{tmp_path}/secret.txt",
            f"/%2f{str(tmp_path).replace('/', '%2f')}%2fsecret.txt",
            "../secret.txt",
            "/link.txt",
            "/folder/secret.txt",
            "/folder/",
            "/trap/",
            "/trap",
            "/loop",
        ):
            status, _, body = await request(server, target)
            assert b"TOPSECRET" not in body, target
            assert status == (302 if target == "/trap" else 404), target


async def test_listens_on_loopback_only(config, site, monkeypatch):
    opened = []

    def spy(*args, **kwargs):
        opened.append(args[1])
        return serve(*args, **kwargs)

    monkeypatch.setattr(server_module, "serve", spy)
    async with running(config, site):
        pass
    assert opened == ["127.0.0.1"]


# 접속 허용


async def test_foreign_origin_and_host_are_refused(config, site, moomoo):
    async with running(config, site) as server:
        await until(lambda: moomoo.live)
        port = server.port
        targets = ("/", "/api/stock/config", "/api/stock/candles?symbol=US.AAPL&interval=1h")
        refused = [
            ("Origin: https://evil.example", None),
            ("Origin: null", None),
            (f"Origin: https://127.0.0.1:{port}", None),
            ("Origin: http://127.0.0.1", None),
            (f"Origin: 127.0.0.1:{port}", None),
            (f"Origin: http://127.0.0.1:{port + 1}", None),
            (f"Origin: http://127.0.0.1:{port}\r\nOrigin: https://evil.example", None),
            ("X: 1", "evil.example"),
            ("X: 1", f"evil.example:{port}"),
            ("X: 1", "127.0.0.1"),
            ("X: 1", f"127.0.0.1:{port}\r\nHost: evil.example"),
        ]
        for target in targets:
            for header, host in refused:
                status, _, body = await request(server, target, header, host=host)
                assert status == 403, (target, header, host)
                assert b"symbols" not in body
            for header, host in (
                ("X: 1", f"localhost:{port}"),
                (f"Origin: http://localhost:{port}", f"localhost:{port}"),
                (f"Origin: http://127.0.0.1:{port}", None),
            ):
                assert (await request(server, target, header, host=host))[0] == 200

        url = f"ws://127.0.0.1:{port}/api/stock/stream"
        for origin in ("https://evil.example", "null", f"http://localhost:{port + 1}"):
            with pytest.raises(InvalidStatus, match="403"):
                await connect(url, origin=origin, proxy=None)
        with pytest.raises(InvalidStatus, match="403"):
            await connect(
                f"ws://evil.example:{port}/api/stock/stream", host="127.0.0.1", port=port, proxy=None
            )
        async with connect(url, proxy=None) as ws:  # 브라우저가 아니면 Origin이 없다
            assert json.loads(await ws.recv())["type"] == "status"


def test_default_port_may_be_left_out():
    allowed = server_module._is_allowed
    headers = server_module.Headers
    assert allowed(headers({"Host": "localhost", "Origin": "http://localhost"}), 80)
    assert not allowed(headers({"Host": "localhost"}), 8766)
    assert not allowed(headers(), 8766)


# 시세 전달


async def test_quotes_reach_the_browser(config, site, moomoo, clock):
    async with running(config, site) as server, browser(server) as page:
        await until(lambda: moomoo.live)
        await until(
            lambda: page.of("status")[-1:] == [{"type": "status", "connected": True, "message": None}]
        )
        assert page.received[0]["type"] == "status"
        await moomoo.push(state(11), quote(), book(), kline(et(TUESDAY, "16:00")))
        await until(lambda: page.of("candle"))

        assert page.of("quote")[-1] == {
            "type": "quote",
            "symbol": "US.AAPL",
            "timeMs": et(TUESDAY, "21:59"),
            "session": "overnight",
            "price": 220.0,
            "changePercent": 10.0,
            "regular": {"price": 200.0, "changePercent": 25.0, "high": 205.0, "low": 195.0, "volume": 1234.0},
        }
        assert page.of("book") == [
            {"type": "book", "symbol": "US.AAPL", "timeMs": 5, "asks": [[100.0, 10]], "bids": []}
        ]
        bar = {"open": 99.0, "high": 130.0, "low": 98.0, "close": 100.0, "volume": 20.0}
        bar["timeMs"] = et(TUESDAY, "15:30")
        assert page.of("candle") == [{"type": "candle", "symbol": "US.AAPL", "interval": "1h", "candle": bar}]

        # 나중에 접속한 브라우저도 마지막 시세를 바로 받는다
        async with browser(server) as late:
            await until(lambda: len(late.received) >= 3)
            assert [m["type"] for m in late.received[:3]] == ["status", "quote", "book"]
            assert late.received[0]["connected"] is True
            assert late.received[1:3] == [page.of("quote")[-1], page.of("book")[-1]]

    [subscribe] = moomoo.sent("subscribe")
    symbols = ["US.AAPL", "US.MSFT"]
    assert subscribe["quote"] == subscribe["order_book"] == symbols
    assert "ticker" not in subscribe
    periods = ["1m", "5m", "15m", "60m", "240m", "1D", "1W", "1M"]
    assert subscribe["kline"] == [
        {"symbol": s, "period": period, "adjust": "forward"} for s in symbols for period in periods
    ]


async def test_browsers_share_one_connection(config, site, moomoo):
    async with running(config, site) as server:
        await until(lambda: moomoo.live)
        async with browser(server) as one, browser(server) as two, browser(server) as three:
            await moomoo.push(book())
            await until(lambda: all(page.of("book") for page in (one, two, three)))
        async with browser(server) as again:
            await until(lambda: again.of("book"))
        await until(lambda: not server._relay._subscribers)

    assert moomoo.actions() == [["auth", "subscribe"]]


async def test_stopped_browser_does_not_hold_others(config, site, moomoo, monkeypatch, caplog):
    monkeypatch.setattr(server_module, "SEND_TIMEOUT", 1.0)
    levels = [{"price": 100 + n / 100, "volume": n, "order_count": 1} for n in range(2000)]
    async with running(config, site) as server, browser(server) as page:
        await until(lambda: moomoo.live)
        stuck = socket.create_connection(("127.0.0.1", server.port))
        host = f"127.0.0.1:{server.port}"
        stuck.sendall(
            f"GET /api/stock/stream HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n".encode()
        )
        try:
            await until(lambda: len(server._relay._subscribers) == 2)
            pushed = 0
            while len(server._relay._subscribers) == 2:
                pushed += 1
                assert pushed < 5000
                message = book()
                message["data"] |= {"data_time_ms": pushed, "ask_list": levels}
                await moomoo.push(message)
                # 멈춘 브라우저가 있는 동안에도 다른 브라우저는 매번 최신 호가를 받는다
                await until(lambda n=pushed: page.of("book")[-1:] and page.of("book")[-1]["timeMs"] == n, 2)
                for subscriber in server._relay._subscribers:
                    assert len(subscriber._pending) <= 4
                page.received.clear()
        finally:
            stuck.close()

    assert "받지 않는 브라우저" in caplog.text
    assert moomoo.actions() == [["auth", "subscribe"]]


async def test_subscriber_keeps_only_the_latest():
    subscriber = relay_module.Subscriber()
    for key, text in (("a", "1"), ("b", "2"), ("a", "3"), ("c", "4")):
        subscriber.offer(key, text)
    assert [await subscriber.next() for _ in range(3)] == ["3", "2", "4"]
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(subscriber.next(), 0.01)


async def test_drop_discards_waiting_quotes_only():
    subscriber = relay_module.Subscriber()
    subscriber.offer(("book", "US.AAPL"), "old")
    subscriber.offer_status(True, "on")
    subscriber.forget_quotes()
    assert await subscriber.next() == "on"
    subscriber.offer(("book", "US.AAPL"), "old")
    subscriber.forget_quotes()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(subscriber.next(), 0.01)


async def test_drop_is_kept_for_a_slow_browser():
    """끊겼다 돌아온 것이 하나로 합쳐지면 화면이 과거 봉을 다시 받지 않는다."""
    subscriber = relay_module.Subscriber()
    for connected in (True, False, True, True):
        subscriber.offer_status(connected, str(connected))
    assert [await subscriber.next() for _ in range(2)] == ["False", "True"]
    assert not subscriber._pending


async def test_malformed_pushes_do_not_stop_the_relay(config, site, moomoo):
    odd = [None, 3, "x", [], {}, {"price": "1"}, {"data_time_ms": 1e300, "price": 1}, True]
    async with running(config, site) as server, browser(server) as page:
        await until(lambda: moomoo.live)
        for value in odd:
            await moomoo.push(
                {"type": "QUOTE", "symbol": "US.AAPL", "data": value},
                quote(last_price=value, data_time_ms=value, overnight=value, after_market=value),
                {"type": "ORDER_BOOK", "symbol": "US.AAPL", "data": {"ask_list": value, "bid_list": [value]}},
                {"type": "KLINE", "symbol": "US.AAPL", "data": {"period": value, "kl_list": [value]}},
                {"type": "KLINE", "symbol": "US.AAPL", "data": {"period": "1m", "kl_list": value}},
                {"type": "MARKET_STATE", "data": {"market": "US", "status": value}},
                {"type": value or "NEW", "symbol": value, "data": {}},
            )
        await moomoo.push(book("US.MSFT"))
        await until(lambda: any(message["symbol"] == "US.MSFT" for message in page.of("book")))

    assert len(moomoo.connections) == 1


# 장과 등락률


@pytest.mark.parametrize("day", [TUESDAY, SUMMER_TUESDAY])
@pytest.mark.parametrize(
    ("status", "at", "expected"),
    [
        (8, "05:00", "pre"),
        (3, "10:00", "regular"),
        (5, "14:00", "regular"),
        (10, "17:00", "after"),
        (6, "16:00", "closed"),
        (11, "22:00", "overnight"),
        (33, "22:00", "overnight"),
        (37, "22:00", "overnight"),
        (11, "19:59", "closed"),
        # 받지 못했거나 모르는 코드면 시각으로 정한다
        (None, "03:59", "overnight"),
        (None, "04:00", "pre"),
        (99, "09:29", "pre"),
        (None, "09:30", "regular"),
        (None, "15:59", "regular"),
        (None, "16:00", "after"),
        (None, "19:59", "after"),
        (None, "20:00", "overnight"),
        (34, "03:55", "closed"),
    ],
)
def test_market_session(day, status, at, expected):
    at_ms = et(day, at)
    block = {"data_time_ms": at_ms, "price": 1.0}
    name = {"pre": "pre_market", "after": "after_market", "overnight": "overnight"}.get(expected)
    data = {name: block} if name else {"data_time_ms": at_ms}
    assert market_session(status, at_ms, {"US.AAPL": data}) == expected


@pytest.mark.parametrize(
    ("day", "at", "status"),
    [
        ("2026-12-25", "10:00", None),  # 휴장일
        ("2026-12-25", "10:00", 11),
        ("2026-12-26", "12:00", None),  # 토요일
        ("2026-12-25", "21:00", 11),  # 금요일 밤에는 야간 거래가 없다
        ("2026-12-27", "19:00", None),
    ],
)
def test_closed_market_ignores_old_quotes(day, at, status):
    assert market_session(status, et(day, at), {"US.AAPL": quote()["data"]}) == "closed"


def test_early_close_is_seen_from_after_hours_quotes():
    day = "2026-12-24"
    data = {"data_time_ms": et(day, "13:00"), "after_market": {"data_time_ms": et(day, "13:05"), "price": 1}}
    assert market_session(None, et(day, "13:06"), {"US.AAPL": data}) == "after"
    assert market_session(None, et("2026-12-27", "20:30"), {"US.AAPL": data}) == "closed"


@pytest.mark.parametrize(
    ("session", "at", "price", "change"),
    [
        ("pre", "09:29", 190.0, -5.0),
        ("regular", "15:00", 200.0, 25.0),
        ("after", "19:59", 210.0, 5.0),
        ("overnight", "22:00", 220.0, 10.0),
        ("closed", "16:00", 200.0, 25.0),
    ],
)
def test_price_and_change_follow_the_session(session, at, price, change):
    message = quote_message("US.AAPL", quote()["data"], session, et(TUESDAY, at))
    assert (message["session"], message["price"]) == (session, price)
    assert message["changePercent"] == pytest.approx(change)
    assert message["regular"]["price"] == 200.0
    assert message["regular"]["changePercent"] == pytest.approx(25.0)


def test_price_of_a_past_session_is_not_shown():
    message = quote_message("US.AAPL", quote()["data"], "pre", et("2026-12-23", "04:01"))
    assert (message["price"], message["changePercent"], message["timeMs"]) == (None, None, None)
    assert message["regular"]["price"] == 200.0
    # 자정을 넘겨도 같은 야간 거래다
    assert quote_message("US.AAPL", quote()["data"], "overnight", et("2026-12-23", "01:00"))["price"] == 220.0


def test_missing_values_are_null():
    message = quote_message("US.AAPL", {}, "regular", NIGHT)
    assert message["price"] is message["timeMs"] is message["changePercent"] is None
    assert set(message["regular"].values()) == {None}
    assert quote_message("US.AAPL", {"last_price": 1, "prev_close_price": 0}, "regular", 1)["price"] == 1
    assert book_message("US.AAPL", {}) == {
        "type": "book",
        "symbol": "US.AAPL",
        "timeMs": None,
        "asks": [],
        "bids": [],
    }


async def test_session_change_is_sent_without_new_quotes(config, site, moomoo, clock, monkeypatch):
    monkeypatch.setattr(relay_module, "STATUS_SECONDS", 0.05)
    clock.ms = et(TUESDAY, "19:59")
    async with running(config, site) as server, browser(server) as page:
        await until(lambda: moomoo.live)
        await moomoo.push(state(10), quote(), quote("US.MSFT"))
        await until(lambda: len(page.of("quote")) >= 2)
        assert page.of("quote")[-1]["session"] == "after"
        await moomoo.push(state(6))
        await until(lambda: [q["session"] for q in page.of("quote")[-2:]] == ["closed"] * 2)
        await moomoo.push(state(99))
        await until(lambda: page.of("quote")[-1]["session"] == "after")
        clock.ms = NIGHT  # 메시지 없이 시간만 지나도 장이 바뀐다
        await until(lambda: page.of("quote")[-1]["session"] == "overnight")


# 조회 API


async def test_config_lists_names(config, site, moomoo, rest):
    names = {"ret_code": 0, "data": {"snapshot_list": [{"code": "US.AAPL", "name": "Apple"}]}}
    rest.replies = [names]
    async with running(config, site) as server:
        await until(lambda: server._relay._names)
        assert await api(server, "config") == (
            200,
            {"symbols": [{"symbol": "US.AAPL", "name": "Apple"}, {"symbol": "US.MSFT", "name": "MSFT"}]},
        )
    assert rest.paths == ["/api/v1.0/quote/snapshot"]


async def test_config_answers_without_moomoo(config, site):
    offline = config.model_copy(update={"connect_port": 1, "rest_connect_port": 1})
    async with running(offline, site) as server:
        status, content = await api(server, "config")
        assert status == 200
        assert [item["name"] for item in content["symbols"]] == ["AAPL", "MSFT"]
        status, content = await api(server, "candles?symbol=US.AAPL&interval=1h")
        assert status == 503
        assert "받지 못했습니다" in content["error"]


async def test_candles_are_served_and_merged(config, site, moomoo, rest):
    async with running(config, site) as server, browser(server) as page:
        await until(lambda: moomoo.live)
        await until(lambda: page.of("status")[-1:] and page.of("status")[-1]["connected"])
        target = "candles?symbol=US.AAPL&interval=1h"
        answers = await asyncio.gather(*(api(server, target) for _ in range(5)))
        assert {status for status, _ in answers} == {200}
        for _, content in answers:
            assert [c["timeMs"] for c in content["candles"]] == [et(TUESDAY, "14:30"), et(TUESDAY, "15:30")]
            assert [c["close"] for c in content["candles"]] == [1, 2]
        await moomoo.push(kline(et(TUESDAY, "16:00"), close=3), kline(et("2026-12-23", "10:30"), close=4))
        await until(lambda: len(page.of("candle")) == 2)
        _, content = await api(server, target)
        assert [(c["timeMs"], c["close"]) for c in content["candles"]] == [
            (et(TUESDAY, "14:30"), 1),
            (et(TUESDAY, "15:30"), 3),
            (et("2026-12-23", "09:30"), 4),
        ]
        histories = [path for path in rest.paths if "history" in path]
        assert histories == ["/api/v1.0/quote/US.AAPL/history-kline"]


@pytest.mark.parametrize(
    "query",
    [
        "",
        "symbol=US.AAPL",
        "interval=1h",
        "symbol=US.NVDA&interval=1h",
        "symbol=US.AAPL&interval=1H",
        "symbol=US.AAPL&interval=30m",
        "symbol=US.AAPL%2F..&interval=1h",
        "symbol=US.AAPL&symbol=US.MSFT&interval=1h",
    ],
)
async def test_wrong_candle_request(config, site, rest, query):
    async with running(config, site) as server:
        status, content = await api(server, f"candles?{query}")
        assert status == 400
        assert content["error"]
        assert (await api(server, "orders"))[0] == 404
    assert not any("history" in path for path in rest.paths)


async def test_failed_candle_requests(config, site, rest, monkeypatch):
    monkeypatch.setattr("tradingbot.usstock.rest.RETRY_DELAY", 0.01)
    async with running(config, site) as server:
        rest.replies = [BUSY]
        assert (await api(server, "candles?symbol=US.AAPL&interval=1h"))[0] == 503
        rest.replies = [DENIED]
        status, content = await api(server, "candles?symbol=US.AAPL&interval=1d")
        assert status == 502
        assert "permission_denied" in content["error"]


async def test_rejected_query_authentication_is_shown(config, site, moomoo, rest):
    rest.replies = [respond({"code": -12006, "trace_id": "t"}, status=403)]
    async with running(config, site) as server, browser(server) as page:
        await until(lambda: moomoo.live)
        for interval in ("1h", "1d"):
            assert (await api(server, f"candles?symbol=US.AAPL&interval={interval}"))[0] == 502
        await until(lambda: page.of("status")[-1]["connected"] and page.of("status")[-1]["message"])
        assert "-12006" in page.of("status")[-1]["message"]
    assert len(rest.requests) == 1


# 끊김과 거부


async def test_reconnects_and_reloads_candles(config, site, moomoo, rest):
    target = "candles?symbol=US.AAPL&interval=1h"
    async with running(config, site) as server, browser(server) as page:
        await until(lambda: page.of("status")[-1:] and page.of("status")[-1]["connected"])
        assert (await api(server, target))[0] == 200
        rest.replies = [history(row(et("2026-12-23", "10:30"), close=9))]
        moomoo.live[0].transport.abort()
        await until(lambda: len(moomoo.live) == 2)
        await until(lambda: page.of("status")[-1]["connected"])
        assert [m["connected"] for m in page.of("status")][-3:] == [True, False, True]
        _, content = await api(server, target)
        assert [c["close"] for c in content["candles"]] == [9]
        await moomoo.push(book())
        await until(lambda: page.of("book"))

    assert moomoo.actions() == [["auth", "subscribe"]] * 2


async def test_old_quotes_are_gone_after_reconnecting(config, site, moomoo, clock):
    async with running(config, site) as server, browser(server) as page:
        await until(lambda: moomoo.live)
        await moomoo.push(quote(), book(price=100.0))
        await until(lambda: page.of("quote") and page.of("book"))
        moomoo.live[0].transport.abort()
        await until(lambda: len(moomoo.live) == 2 and page.of("status")[-1]["connected"])
        async with browser(server) as late:
            await until(lambda: late.of("status"))
            await moomoo.push(book(price=101.0))
            await until(lambda: late.of("book"))
            assert [m["asks"][0][0] for m in late.of("book")] == [101.0]
            assert late.of("quote") == []


async def test_old_quotes_are_gone_after_rejection(config, site, moomoo, clock):
    async with running(config, site) as server, browser(server) as page:
        await until(lambda: moomoo.live)
        await moomoo.push(quote(), book())
        await until(lambda: page.of("quote") and page.of("book"))
        await moomoo.push({"id": "1", "code": 4002, "msg": "auth_failed"})
        await until(lambda: page.of("status")[-1]["message"])
        async with browser(server) as late:
            await until(lambda: late.of("status"))
            await asyncio.sleep(0.05)
            assert [m["type"] for m in late.received] == ["status"]


async def test_silent_connection_is_noticed(config, site, moomoo, monkeypatch):
    """닫힌다는 신호 없이 응답만 멈춘 연결도 끊긴 것으로 보고 다시 연결한다."""
    assert 2 * relay_module.PING_SECONDS < 12  # 실시간 시세 탭이 끊김으로 보는 시간
    monkeypatch.setattr(relay_module, "PING_SECONDS", 0.1)
    async with running(config, site) as server, browser(server) as page:
        await until(lambda: page.of("status")[-1:] and page.of("status")[-1]["connected"])
        await asyncio.sleep(0.5)
        assert len(moomoo.live) == 1  # 응답하는 연결은 끊지 않는다
        moomoo.live[0].transport.pause_reading()
        await until(lambda: len(moomoo.live) == 2 and page.of("status")[-1]["connected"])
        assert [m["connected"] for m in page.of("status")][-3:] == [True, False, True]


async def test_status_is_repeated_while_no_quotes_come(config, site, moomoo, monkeypatch):
    assert relay_module.STATUS_SECONDS == 5
    monkeypatch.setattr(relay_module, "STATUS_SECONDS", 0.05)
    async with running(config, site) as server, browser(server) as page:
        await until(lambda: moomoo.live)
        await until(lambda: len(page.of("status")) > 5)
        assert [m["connected"] for m in page.of("status")[-3:]] == [True] * 3
        assert page.of("quote") == []


@pytest.mark.parametrize(
    ("action", "reply", "cause"),
    [
        ("auth", {"id": "1", "code": 4002, "msg": "auth_failed"}, "auth_failed"),
        ("subscribe", DENIED, "no quota"),
    ],
)
async def test_rejection_is_shown_and_not_repeated(
    config, site, moomoo, rest, monkeypatch, caplog, action, reply, cause
):
    monkeypatch.setattr(relay_module, "STATUS_SECONDS", 0.05)
    moomoo.replies[action] = reply
    async with running(config, site) as server, browser(server) as page:
        await until(lambda: page.of("status")[-1:] and page.of("status")[-1]["message"])
        await asyncio.sleep(0.3)  # 다시 연결한다면 이미 여러 번 했을 시간이다
        last = page.of("status")[-1]
        assert last["connected"] is False
        assert action in last["message"]
        assert cause in last["message"]
        asked = len(rest.requests)
        status, content = await api(server, "candles?symbol=US.AAPL&interval=1h")
        assert status == 502
        assert cause in content["error"]
        assert len(rest.requests) == asked
        assert (await request(server, "/stock/"))[0] == 200  # 서버는 계속 떠 있다
        async with browser(server) as late:
            await until(lambda: late.received)
            assert cause in late.received[0]["message"]

    assert len(moomoo.sent(action)) == 1
    assert len(moomoo.connections) == 1
    assert any(r.levelno == logging.ERROR and cause in r.getMessage() for r in caplog.records)


async def test_unanswered_authentication_is_given_up(config, site, moomoo):
    moomoo.replies["auth"] = "close"
    async with running(config, site) as server, browser(server) as page:
        await until(lambda: page.of("status")[-1:] and page.of("status")[-1]["message"])
        assert "5번 잇달아" in page.of("status")[-1]["message"]
        await asyncio.sleep(0.1)
    assert moomoo.actions() == [["auth"]] * 5


async def test_partly_rejected_subscription_is_shown(config, site, moomoo, caplog):
    moomoo.skipped = {"skipped": [{"code": "US.MSFT", "reason": "permission_denied"}] * 10}
    async with running(config, site) as server, browser(server) as page:
        await until(lambda: page.of("status")[-1:] and page.of("status")[-1]["connected"])
        assert "US.MSFT 전부(permission_denied)" in page.of("status")[-1]["message"]
    assert "US.MSFT 전부(permission_denied)" in caplog.text


async def test_secrets_never_reach_the_browser_or_logs(config, site, moomoo, rest, key_files, caplog):
    """인증, 갱신, 재연결, 비밀값을 되돌려 보내는 거부까지 거친 뒤 남은 것을 모두 뒤진다."""
    caplog.set_level(logging.DEBUG)

    def echo_all():
        signed = [r["data"]["authorization"] for r in moomoo.requests if "data" in r]
        signed += [headers["Authorization"] for _, _, headers, _ in rest.requests]
        return " ".join([APP_KEY, *signed, *moomoo.session_ids])

    def rejecting(received):
        text = echo_all()
        return {"ret_code": -1, "ret_msg": text, "session_id": "late-secret", "error": {"message": text}}

    bodies = []
    refreshing = config.model_copy(update={"refresh_seconds": 0.1})
    async with running(refreshing, site) as server, browser(server) as page:
        await until(lambda: moomoo.sent("refresh"))
        await moomoo.push({"type": "NEW", "symbol": echo_all(), "data": {}}, quote(sec_status=echo_all()))
        await until(lambda: page.of("quote"))
        rest.replies = [DENIED | {"ret_msg": echo_all()}]
        bodies.append((await request(server, "/api/stock/candles?symbol=US.AAPL&interval=1h"))[2])
        await moomoo.live[0].close(1011, f"bye {APP_KEY}")
        await until(lambda: len(moomoo.live) == 2)
        moomoo.replies["refresh"] = rejecting
        await until(lambda: page.of("status")[-1]["message"])
        for target in ("config", "candles?symbol=US.AAPL&interval=1d", "candles?symbol=US.MSFT&interval=1h"):
            status, headers, body = await request(server, "/api/stock/" + target)
            bodies += [body, str(headers).encode(), str(status).encode()]
        assert "ret_code=-1" in page.of("status")[-1]["message"]
        contents = [json.dumps(page.received), *(body.decode() for body in bodies)]

    # 같은 프로세스에 떠 있는 가짜 서버와 시험용 브라우저의 로그는 중계 서버가 남긴 것이 아니다.
    others = ("websockets.server", "websockets.client")
    contents += [r.getMessage() for r in caplog.records if not r.name.startswith(others)]
    assert any("bye ***" in content for content in contents)
    pem = key_files["private_key_path"].read_text().splitlines()[1]
    hidden = [pem, "late-secret", *echo_all().split()]
    assert len(moomoo.session_ids) == 2
    assert len(hidden) > 8
    for secret in hidden:
        assert not any(secret in content for content in contents)


async def test_tunnel_keeps_both_server_names(tmp_path, site, key_files, monkeypatch):
    ws_tls, ws_cert = server_tls(tmp_path / "keys", "webapi-quote.moomoo.com")
    ws_pem = ws_cert.read_text()
    rest_tls, rest_cert = server_tls(tmp_path / "keys", "webapi.moomoo.com")
    both = tmp_path / "both.crt"
    both.write_text(ws_pem + rest_cert.read_text())
    monkeypatch.setenv("SSL_CERT_FILE", str(both))
    names = {"ws": set(), "rest": set()}
    ws_tls.sni_callback = lambda sock, name, ctx: names["ws"].add(name)
    rest_tls.sni_callback = lambda sock, name, ctx: names["rest"].add(name)
    moomoo, rest = FakeMoomoo(), FakeRest(history(row(et(TUESDAY, "16:00"))))
    async with (
        serve(moomoo.handle, "127.0.0.1", 0, ssl=ws_tls) as ws_server,
        await asyncio.start_server(rest.handle, "127.0.0.1", 0, ssl=rest_tls) as rest_server,
    ):
        config = RecorderConfig(
            symbols=("US.AAPL",),
            connect_host="127.0.0.1",
            connect_port=next(iter(ws_server.sockets)).getsockname()[1],
            rest_connect_host="127.0.0.1",
            rest_connect_port=rest_server.sockets[0].getsockname()[1],
            **key_files,
        )
        async with running(config, site) as server:
            await until(lambda: moomoo.live)
            assert (await api(server, "candles?symbol=US.AAPL&interval=1h"))[0] == 200

    assert names == {"ws": {"webapi-quote.moomoo.com"}, "rest": {"webapi.moomoo.com"}}


# 명령


async def test_serve_command(config, tmp_path, moomoo):
    path = tmp_path / "usstock.yaml"
    path.write_text(yaml.safe_dump(config.model_dump(mode="json")))
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    command = [sys.executable, "-m", "tradingbot.usstock", "serve"]
    process = await asyncio.create_subprocess_exec(
        *command,
        *("--config", str(path), "--port", str(port)),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        cwd=tmp_path,
    )
    try:
        await until(lambda: moomoo.live, 20)

        class Server:
            pass

        server = Server()
        server.port = port
        status, _, body = await request(server, "/")
        assert (status, body) == (200, (ROOT / "site" / "index.html").read_bytes())
        # 요청 없이 열어 두기만 한 연결과 화면이 붙어 있어도 바로 끝나야 한다
        idle = socket.create_connection(("127.0.0.1", port))
        async with browser(server) as page:
            await until(lambda: page.received)
            process.send_signal(signal.SIGINT)
            output, _ = await asyncio.wait_for(process.communicate(), 10)
        idle.close()
    finally:
        if process.returncode is None:
            process.kill()
    assert process.returncode == 0, output.decode()
    assert f"http://127.0.0.1:{port}/stock/" in output.decode()
    assert "Traceback" not in output.decode()


def test_serve_options(monkeypatch):
    received = []
    monkeypatch.setattr(cli, "serve", lambda *args: received.append(args) or 0)
    assert cli.main(["serve"]) == 0
    assert cli.main(["serve", "--config", "a.yaml", "--port", "9000"]) == 0
    assert received == [(Path("config/usstock.yaml"), 8766), (Path("a.yaml"), 9000)]
    for port in ("0", "65536", "x"):
        with pytest.raises(SystemExit):
            cli.main(["serve", "--port", port])


def test_port_in_use_is_explained(tmp_path, key_files, caplog):
    path = tmp_path / "usstock.yaml"
    options = {"symbols": ["US.AAPL"], **{name: str(value) for name, value in key_files.items()}}
    # 포트를 못 열면 moomoo에 연결하기 전에 끝난다. 만일을 위해 실제 서버 주소는 쓰지 않는다.
    options |= {"ws_url": "ws://127.0.0.1:1/ws", "rest_url": "http://127.0.0.1:1"}
    path.write_text(yaml.safe_dump(options))
    with socket.create_server(("127.0.0.1", 0)) as taken:
        port = taken.getsockname()[1]
        assert cli.main(["serve", "--config", str(path), "--port", str(port)]) == 1
    assert f"127.0.0.1:{port}" in caplog.text


def test_too_many_symbols_do_not_start(tmp_path, key_files, caplog):
    path = tmp_path / "usstock.yaml"
    options = {name: str(value) for name, value in key_files.items()}
    path.write_text(yaml.safe_dump({"symbols": [f"US.A{n}" for n in range(11)], **options}))
    assert cli.main(["serve", "--config", str(path)]) == 1
    assert "110개" in caplog.text
    assert "10종목" in caplog.text


def test_default_config_can_be_served():
    config = load_config(ROOT / "config" / "usstock.yaml")
    assert config.rest_url == "https://webapi.moomoo.com"
    assert len(config.symbols) * relay_module.PER_SYMBOL <= relay_module.SUBSCRIPTION_LIMIT


async def test_only_quote_requests_are_sent(config, site, moomoo, rest):
    async with running(config.model_copy(update={"refresh_seconds": 0.1}), site) as server:
        await until(lambda: moomoo.sent("refresh"))
        assert (await api(server, "candles?symbol=US.AAPL&interval=1h"))[0] == 200
    assert {sent["action"] for sent in moomoo.requests} == {"auth", "subscribe", "refresh"}
    assert set(moomoo.sent("subscribe")[0]) == {"id", "action", "quote", "order_book", "kline"}
    assert set(rest.paths) == {"/api/v1.0/quote/snapshot", "/api/v1.0/quote/US.AAPL/history-kline"}
    # 코드에 적힌 moomoo 주소는 시세 조회뿐이다
    sources = [path.read_text() for path in (ROOT / "src/tradingbot/usstock").glob("*.py")]
    found = {path for source in sources for path in re.findall(r"/api/v[\d.]+/[\w-]+", source)}
    assert found == {"/api/v1.0/quote"}
    assert not any(re.search(r"sim-trade|accounts|place_order", source) for source in sources)
