"""봉 시각 변환, 과거 봉과 실시간 봉 합치기, 조회 API의 서명과 재시도를 확인한다."""

import asyncio
import base64
import hashlib
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from urllib.parse import parse_qsl

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from test_usstock_recorder import server_tls

from tradingbot.usstock import candles as candles_module
from tradingbot.usstock import rest as rest_module
from tradingbot.usstock.auth import Credentials
from tradingbot.usstock.candles import (
    INTERVALS,
    MAX_CANDLES,
    NEW_YORK,
    CandleError,
    CandleRefusedError,
    CandleStore,
    merge_candle,
    parse_history,
    parse_live,
    start_ms,
)
from tradingbot.usstock.config import RecorderConfig
from tradingbot.usstock.connection import Redactor
from tradingbot.usstock.rest import RestClient, RestError, RestRefusedError

APP_KEY = "AK-test-7f3e9c"
WINTER, SUMMER = "2026-12-21", "2026-07-20"  # 둘 다 월요일
BUSY = {"ret_code": -11, "ret_msg": "busy", "error": {"code": "history_quota_busy", "message": "retry"}}


def et(day, clock="00:00"):
    return int(datetime.fromisoformat(f"{day}T{clock}").replace(tzinfo=NEW_YORK).timestamp() * 1000)


def row(time_key, close=100.0, volume=10):
    return {"time_key": time_key, "open": 99.0, "high": 101.0, "low": 98.0, "close": close, "volume": volume}


def candle(at_ms, close=100.0, volume=10):
    return {"timeMs": at_ms, "open": 99.0, "high": 101.0, "low": 98.0, "close": close, "volume": volume}


# 봉 시각


@pytest.mark.parametrize(("day", "utc_open"), [(WINTER, "14:30"), (SUMMER, "13:30")])
@pytest.mark.parametrize(
    ("interval", "end", "start"),
    [
        ("1h", "10:30", "09:30"),
        ("1h", "15:30", "14:30"),
        ("1h", "16:00", "15:30"),
        ("4h", "13:30", "09:30"),
        ("4h", "16:00", "13:30"),
        ("1m", "09:31", "09:30"),
        ("1m", "16:00", "15:59"),
        ("5m", "09:35", "09:30"),
        ("15m", "16:00", "15:45"),
        ("1h", "13:00", "12:30"),  # 조기 폐장일의 마지막 봉
    ],
)
def test_intraday_candle_starts(day, utc_open, interval, end, start):
    assert start_ms(interval, et(day, end)) == et(day, start)
    assert datetime.fromtimestamp(et(day, "09:30") / 1000, UTC).strftime("%H:%M") == utc_open


def test_live_candle_in_progress_belongs_to_the_same_interval():
    for clock in ("15:30", "15:45", "16:00"):
        expected = "14:30" if clock == "15:30" else "15:30"
        assert start_ms("1h", et(WINTER, clock)) == et(WINTER, expected)


@pytest.mark.parametrize(
    ("interval", "given", "expected"),
    [
        ("1d", et(WINTER), et(WINTER)),
        ("1d", et(SUMMER, "16:00"), et(SUMMER)),
        ("1w", et(SUMMER), et(SUMMER)),
        ("1w", et("2026-12-25"), et(WINTER)),
        ("1w", et("2026-11-06"), et("2026-11-02")),
        ("1M", et("2026-12-22"), et("2026-12-01")),
        ("1M", et("2026-03-31"), et("2026-03-01")),  # 달 안에서 서머타임이 시작된다
    ],
)
def test_daily_and_longer_candles_start_at_new_york_midnight(interval, given, expected):
    assert start_ms(interval, given) == expected


# 봉 해석과 합치기


def test_history_is_converted_sorted_and_scaled():
    rows = [
        row(et(WINTER, "10:30"), volume=2500),
        row(et(WINTER, "09:30") + 0, volume=1) | {"open": None},
        "odd",
        row(et("2026-12-18", "16:00"), volume=100),
    ]
    found = parse_history("1h", rows, 2)

    assert [c["timeMs"] for c in found] == [et("2026-12-18", "15:30"), et(WINTER, "09:30")]
    assert [c["volume"] for c in found] == [1, 25]
    assert set(found[0]) == {"timeMs", "open", "high", "low", "close", "volume"}


def test_live_candle_uses_its_own_field_names():
    live = {"time_ms": et(WINTER, "16:00"), "open_price": 1, "high_price": 4, "low_price": 0.5}
    live |= {"close_price": 2, "volume": 7.0}
    expected = {"timeMs": et(WINTER, "15:30"), "open": 1, "high": 4, "low": 0.5, "close": 2, "volume": 7}

    assert parse_live("1h", [live, {"time_ms": 1}, None]) == [expected]


def test_merge_updates_appends_and_ignores():
    friday, monday = et("2026-12-18", "15:30"), et(WINTER, "09:30")
    rows = [candle(friday - 3_600_000), candle(friday)]
    merge_candle(rows, candle(friday, close=105))
    assert [c["close"] for c in rows] == [100, 105]
    merge_candle(rows, candle(monday))  # 주말이 비어도 그대로 붙는다
    assert [c["timeMs"] for c in rows] == [friday - 3_600_000, friday, monday]
    merge_candle(rows, candle(friday, close=106))  # 다음 봉이 열린 뒤에 온 앞 봉의 마지막 값
    assert [c["close"] for c in rows] == [100, 106, 100]
    merge_candle(rows, candle(friday - 7_200_000))
    merge_candle(rows, candle(friday + 1))
    assert len(rows) == 3
    empty = []
    merge_candle(empty, candle(1))
    assert empty == [candle(1)]


def test_merge_keeps_the_newest_candles():
    rows = [candle(n) for n in range(MAX_CANDLES)]
    merge_candle(rows, candle(MAX_CANDLES))
    assert len(rows) == MAX_CANDLES
    assert rows[0]["timeMs"] == 1


# 과거 봉 기억하기


class Source:
    def __init__(self):
        self.calls = []
        self.gate = asyncio.Event()
        self.gate.set()
        self.error = None
        self.rows = [candle(1), candle(2)]

    async def fetch(self, symbol, interval):
        self.calls.append((symbol, interval))
        await self.gate.wait()
        if self.error:
            raise self.error
        return list(self.rows)


async def test_repeated_requests_are_fetched_once(monkeypatch):
    source = Source()
    store = CandleStore(source.fetch)
    found = await asyncio.gather(*(store.get("US.AAPL", "1m", 5) for _ in range(5)))
    assert found == [source.rows] * 5
    await store.get("US.AAPL", "1m", 5)
    assert source.calls == [("US.AAPL", "1m")]

    await store.get("US.AAPL", "5m", 5)
    await store.get("US.MSFT", "1m", 5)
    assert len(source.calls) == 3
    now = candles_module.clock.monotonic()
    monkeypatch.setattr(candles_module.clock, "monotonic", lambda: now + candles_module.CACHE_SECONDS + 1)
    await store.get("US.AAPL", "1m", 5)
    assert len(source.calls) == 4


async def test_live_candles_are_merged_into_history():
    source = Source()
    source.gate.clear()
    store = CandleStore(source.fetch)
    store.add_live("US.AAPL", "1m", candle(9))  # 아무도 묻지 않은 봉은 기억하지 않는다
    waiting = asyncio.create_task(store.get("US.AAPL", "1m", 5))
    await asyncio.sleep(0)
    store.add_live("US.AAPL", "1m", candle(2, close=1, volume=5))  # 조회 결과보다 앞선 값
    store.add_live("US.AAPL", "1m", candle(3))
    source.gate.set()
    assert [(c["timeMs"], c["close"]) for c in await waiting] == [(1, 100), (2, 100), (3, 100)]

    store.add_live("US.AAPL", "1m", candle(3, close=103))
    store.add_live("US.AAPL", "1m", candle(4))
    found = await store.get("US.AAPL", "1m", 5)
    assert [(c["timeMs"], c["close"]) for c in found] == [(1, 100), (2, 100), (3, 103), (4, 100)]
    assert len(source.calls) == 1


async def test_forget_fetches_again():
    source = Source()
    source.gate.clear()
    store = CandleStore(source.fetch)
    before = asyncio.create_task(store.get("US.AAPL", "1m", 5))
    await asyncio.sleep(0)
    store.forget()  # 조회하는 중이던 것도 새로 받는다
    after = asyncio.create_task(store.get("US.AAPL", "1m", 5))
    await asyncio.sleep(0)
    source.gate.set()
    await asyncio.gather(before, after)
    assert len(source.calls) == 2


async def test_failures_are_not_asked_again_at_once(monkeypatch):
    source = Source()
    store = CandleStore(source.fetch)
    source.error = RestError("busy")
    for _ in range(3):
        with pytest.raises(CandleError, match="busy"):
            await store.get("US.AAPL", "1m", 5)
    assert len(source.calls) == 1

    now = candles_module.clock.monotonic()
    monkeypatch.setattr(candles_module.clock, "monotonic", lambda: now + 3600)
    source.error = RestRefusedError("denied")
    for _ in range(3):
        with pytest.raises(CandleRefusedError, match="denied"):
            await store.get("US.AAPL", "1m", 5)
        store.forget()  # 거부된 요청은 다시 연결되어도 되풀이하지 않는다
    assert len(source.calls) == 2


async def test_slow_fetch_is_given_up_and_cancelled():
    source = Source()
    source.gate.clear()
    store = CandleStore(source.fetch)
    with pytest.raises(CandleError, match="제때"):
        await store.get("US.AAPL", "1m", 0.01)
    await store.close()
    assert not store._tasks


# 조회 API


class FakeRest:
    """받은 요청을 적어 두고 정해 둔 응답을 차례로 보낸다. 다 쓰면 마지막 응답을 되풀이한다."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests = []
        self.active = self.most_active = 0
        self.port = 0

    async def handle(self, reader, writer):
        self.active += 1
        self.most_active = max(self.most_active, self.active)
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode()
            request_line, *lines = head.strip().split("\r\n")
            method, target, _ = request_line.split()
            headers = dict(line.split(": ", 1) for line in lines)
            body = await reader.readexactly(int(headers.get("Content-Length", 0)))
            self.requests.append((method, target, headers, body))
            await asyncio.sleep(0.01)
            reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
            if isinstance(reply, dict):
                reply = respond(reply)
            writer.write(reply)
            await writer.drain()
        except asyncio.IncompleteReadError, ConnectionError:
            pass
        finally:
            self.active -= 1
            writer.close()

    @property
    def paths(self):
        return [target.partition("?")[0] for _, target, _, _ in self.requests]


def respond(content, status=200, extra=""):
    body = content if isinstance(content, bytes) else json.dumps(content).encode()
    return f"HTTP/1.1 {status} X\r\nContent-Length: {len(body)}\r\n{extra}\r\n".encode() + body


def history(*rows, precision=0):
    return {"ret_code": 0, "ret_msg": "", "data": {"kline_list": list(rows), "volume_precision": precision}}


@pytest.fixture
def private_key():
    return Ed25519PrivateKey.generate()


@asynccontextmanager
async def rest_client(private_key, fake, tls=None, **options):
    async with await asyncio.start_server(fake.handle, "127.0.0.1", 0, ssl=tls) as server:
        fake.port = server.sockets[0].getsockname()[1]
        if tls is None:
            options["rest_url"] = f"http://127.0.0.1:{fake.port}"
        else:
            options |= {"rest_connect_host": "127.0.0.1", "rest_connect_port": fake.port}
        config = RecorderConfig(symbols=("US.AAPL", "US.BRK.B"), **options)
        yield RestClient(config, Credentials(APP_KEY, private_key), Redactor())


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(rest_module, "RETRY_DELAY", 0.05)


def verify(private_key, request):
    method, target, headers, body = request
    path, _, query = target.partition("?")
    digest = hashlib.sha256(body).hexdigest() if body else ""
    payload = f"{headers['X-Timestamp']}\n{method}\n{path}\n{query}\n{digest}".encode()
    private_key.public_key().verify(base64.b64decode(headers["Authorization"], validate=True), payload)


@pytest.mark.parametrize(
    ("interval", "ktype", "end"),
    [
        ("1m", "1", "2026-12-23"),
        ("5m", "6", "2026-12-23"),
        ("15m", "7", "2026-12-23"),
        ("1h", "9", "2026-12-23"),
        ("4h", "15", "2026-12-23"),
        ("1d", "2", "2026-12-22"),
        ("1w", "3", "2026-12-22"),
        ("1M", "4", "2026-12-22"),
    ],
)
async def test_history_request_is_signed(private_key, monkeypatch, interval, ktype, end):
    # 뉴욕은 아직 22일이다. 분·시간 봉은 end로 적은 날이 빠지므로 다음 날을 적어야 한다.
    at_ms = int(datetime(2026, 12, 23, 3, tzinfo=UTC).timestamp() * 1000)
    monkeypatch.setattr(rest_module, "now_ms", lambda: at_ms)
    fake = FakeRest(history(row(et(WINTER, "16:00"))))
    async with rest_client(private_key, fake) as client:
        found = await client.history("US.BRK.B", interval)

    assert len(found) == 1
    [request] = fake.requests
    method, target, headers, body = request
    path, _, query = target.partition("?")
    assert (method, path, body) == ("GET", "/api/v1.0/quote/US.BRK.B/history-kline", b"")
    expected = {"autype": "1", "end": end, "extended_time": "0", "ktype": ktype, "num": "370"}
    assert dict(parse_qsl(query)) == expected
    assert headers["X-Api-Key"] == APP_KEY
    assert headers["X-Timestamp"] == str(at_ms)
    assert headers["X-Nonce"]
    assert headers["Host"] == f"127.0.0.1:{fake.port}"
    verify(private_key, request)


def test_realtime_periods():
    periods = {name: interval.period for name, interval in INTERVALS.items()}
    assert periods == {
        "1m": "1m",
        "5m": "5m",
        "15m": "15m",
        "1h": "60m",
        "4h": "240m",
        "1d": "1D",
        "1w": "1W",
        "1M": "1M",
    }


async def test_names_request_signs_the_body(private_key):
    rows = [{"code": "US.AAPL", "name": " Apple "}, {"code": "US.OTHER", "name": "x"}, {"code": "US.BRK.B"}]
    fake = FakeRest({"ret_code": 0, "data": {"snapshot_list": rows}})
    async with rest_client(private_key, fake) as client:
        assert await client.names(("US.AAPL", "US.BRK.B")) == {"US.AAPL": "Apple"}

    [request] = fake.requests
    assert request[:2] == ("POST", "/api/v1.0/quote/snapshot")
    assert json.loads(request[3]) == {"code_list": ["US.AAPL", "US.BRK.B"]}
    verify(private_key, request)


async def test_requests_are_sent_one_at_a_time(private_key):
    fake = FakeRest(history(row(et(WINTER, "16:00"))))
    async with rest_client(private_key, fake) as client:
        await asyncio.gather(*(client.history("US.AAPL", interval) for interval in INTERVALS))

    assert len(fake.requests) == len(INTERVALS)
    assert fake.most_active == 1


@pytest.mark.parametrize(
    "limited",
    [
        BUSY,
        BUSY | {"error": {"code": "rate_limited"}},
        respond({"code": -12011, "msg": "limited"}, status=429),
    ],
)
async def test_limited_request_is_retried_after_a_pause(private_key, quick, limited):
    fake = FakeRest(limited, limited, history(row(et(WINTER, "16:00"))))
    loop = asyncio.get_running_loop()
    async with rest_client(private_key, fake) as client:
        started = loop.time()
        assert len(await client.history("US.AAPL", "1h")) == 1
        elapsed = loop.time() - started

    assert len(fake.requests) == 3
    assert elapsed >= 0.05 + 0.1  # 다시 걸릴 때마다 더 오래 기다린다
    assert len({headers["X-Nonce"] for _, _, headers, _ in fake.requests}) == 3


async def test_retries_are_limited(private_key, quick):
    fake = FakeRest(BUSY)
    async with rest_client(private_key, fake) as client:
        with pytest.raises(RestError, match="history_quota_busy"):
            await client.history("US.AAPL", "1h")

    assert len(fake.requests) == rest_module.MAX_ATTEMPTS


async def test_long_retry_after_is_respected(private_key):
    fake = FakeRest(respond(BUSY, extra="Retry-After: 120\r\n"))
    async with rest_client(private_key, fake) as client:
        for interval in ("1h", "4h"):
            with pytest.raises(RestError, match="한도"):
                await client.history("US.AAPL", interval)

    assert len(fake.requests) == 1


@pytest.mark.parametrize("status", [401, 403])
async def test_rejected_authentication_is_not_repeated(private_key, status):
    fake = FakeRest(respond({"code": -12006, "trace_id": "t"}, status=status))
    async with rest_client(private_key, fake) as client:
        for _ in range(3):
            with pytest.raises(RestRefusedError, match="-12006"):
                await client.history("US.AAPL", "1h")
        assert client.blocked

    assert len(fake.requests) == 1


async def test_refused_symbol_does_not_block_others(private_key):
    denied = {"ret_code": -9, "ret_msg": f"no {APP_KEY}", "error": {"code": "permission_denied"}}
    fake = FakeRest(denied, history())
    async with rest_client(private_key, fake) as client:
        with pytest.raises(RestRefusedError, match="permission_denied") as raised:
            await client.history("US.AAPL", "1h")
        assert APP_KEY not in str(raised.value)
        assert await client.history("US.BRK.B", "1h") == []


@pytest.mark.parametrize(
    "reply",
    [
        respond(b"<html>", status=502),
        respond(b"[]"),
        respond({"ret_code": -13, "error": {"code": "quota_unavailable"}}),
        respond({"ret_code": 0, "data": None}),
        respond({"ret_code": 0, "data": {}}),
        b"",
        b"garbage\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nContent-Length: 50\r\n\r\n{",
        b"HTTP/1.1 200 OK\r\nContent-Length: -1\r\n\r\n{",
        b"HTTP/1.1 200 OK\r\nContent-Length: 99999999999\r\n\r\n{",
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\n",
    ],
)
async def test_broken_replies_are_temporary_failures(private_key, reply):
    fake = FakeRest(reply)
    async with rest_client(private_key, fake) as client:
        with pytest.raises(RestError):
            await client.history("US.AAPL", "1h")


async def test_unreachable_and_silent_servers_fail(private_key, monkeypatch):
    monkeypatch.setattr(rest_module, "REQUEST_TIMEOUT", 0.1)
    release = asyncio.Event()

    class Silent(FakeRest):
        async def handle(self, reader, writer):
            await release.wait()
            writer.close()

    async with rest_client(private_key, Silent()) as client:
        with pytest.raises(RestError, match=r"0\.1초"):
            await client.history("US.AAPL", "1h")
        release.set()
    with pytest.raises(RestError):
        await client.history("US.AAPL", "1h")


async def test_body_without_length_and_chunked_body(private_key):
    body = json.dumps(history(row(et(WINTER, "16:00")))).encode()
    parts = [body[:30], body[30:]]
    chunks = b"".join(f"{len(part):x};x=1\r\n".encode() + part + b"\r\n" for part in parts)
    fake = FakeRest(
        b"HTTP/1.1 200 OK\r\n\r\n" + body,
        b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\n" + chunks + b"0\r\n\r\n",
    )
    async with rest_client(private_key, fake) as client:
        assert len(await client.history("US.AAPL", "1h")) == 1
        assert len(await client.history("US.AAPL", "4h")) == 1


@pytest.mark.parametrize("certified", ["webapi.moomoo.com", "webapi-quote.moomoo.com", "other.example"])
async def test_tunnel_keeps_the_rest_server_name(private_key, tmp_path, monkeypatch, certified):
    context, cert_path = server_tls(tmp_path, certified)
    monkeypatch.setenv("SSL_CERT_FILE", str(cert_path))
    names = []
    context.sni_callback = lambda sock, name, ctx: names.append(name)
    fake = FakeRest(history(row(et(WINTER, "16:00"))))
    async with rest_client(private_key, fake, tls=context) as client:
        if certified == "webapi.moomoo.com":
            assert len(await client.history("US.AAPL", "1h")) == 1
            assert fake.requests[0][2]["Host"] == "webapi.moomoo.com"
        else:
            with pytest.raises(RestError, match="Cert"):
                await client.history("US.AAPL", "1h")
            assert fake.requests == []  # 이름이 다른 서버에는 인증 정보를 보내지 않는다

    assert names == ["webapi.moomoo.com"]


@pytest.mark.parametrize(
    "wrong",
    [
        {"rest_url": "http://webapi.moomoo.com"},
        {"rest_url": "https://webapi.moomoo.com/v2"},
        {"rest_url": "https://webapi.moomoo.com?a=1"},
        {"rest_url": "https://user@webapi.moomoo.com"},
        {"rest_url": "wss://webapi.moomoo.com"},
        {"rest_connect_port": 0},
        {"rest_connect_host": ""},
    ],
)
def test_wrong_rest_config_is_rejected(wrong):
    with pytest.raises(ValueError):
        RecorderConfig.model_validate({"symbols": ["US.AAPL"], **wrong})
