"""가짜 moomoo 서버를 띄워 인증, 구독, 재연결, 거부 상황에서 기록기가 어떻게 동작하는지 확인한다."""

import asyncio
import base64
import json
import logging
import ssl
import sys
import time
from compression import zstd
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.rsa import generate_private_key
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from cryptography.x509.oid import NameOID
from pydantic import ValidationError
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from tradingbot.collector.reader import read_raw
from tradingbot.usstock import __main__ as cli
from tradingbot.usstock import recorder as recorder_module
from tradingbot.usstock.auth import CredentialError, load_credentials
from tradingbot.usstock.config import RecorderConfig, load_config
from tradingbot.usstock.recorder import Recorder, RecorderError
from tradingbot.usstock.report import summarize_folder

APP_KEY = "AK-test-7f3e9c"
SERVER_NAME = "webapi-quote.moomoo.com"
START = 1_797_904_800_000  # 2026-12-22 02:00:00 UTC
HOUR_MS = 3_600_000
DENIED = {"ret_code": -9, "ret_msg": "denied", "error": {"code": "permission_denied", "message": "no quota"}}


def book(n, symbol="US.AAPL"):
    side = [{"price": 100 + n, "volume": 10, "order_count": 1}]
    data = {"data_time_ms": n, "ask_list": side, "bid_list": side}
    return {"timestamp": n, "type": "ORDER_BOOK", "symbol": symbol, "data": data}


def ticks(n, symbol="US.AAPL"):
    tick = {"time_ms": n, "sequence": n, "direction": "BUY", "price": 100.5, "volume": 3, "type": "AUTO"}
    return {"timestamp": n, "type": "TICKER", "symbol": symbol, "data": {"ticker_list": [tick]}}


class FakeMoomoo:
    """받은 요청을 연결별로 모으고, replies에 정한 응답이 있으면 성공 대신 그것을 보낸다."""

    def __init__(self):
        self.port = 0
        self.connections = []  # 연결마다 받은 요청 목록
        self.live = []  # 구독까지 마친 연결
        self.replies = {}
        self.skipped = {}  # 구독 성공 응답에 덧붙일 값
        self.session_ids = []
        self.auth_delay = 0
        self.received_before_auth_reply = []

    @property
    def requests(self):
        return [request for connection in self.connections for request in connection]

    def actions(self):
        return [[request["action"] for request in connection] for connection in self.connections]

    def sent(self, action):
        return [request for request in self.requests if request["action"] == action]

    async def handle(self, ws):
        requests = []
        self.connections.append(requests)
        with suppress(ConnectionClosed):
            async for raw in ws:
                request = json.loads(raw)
                requests.append(request)
                action = request["action"]
                if action == "auth" and self.auth_delay:
                    with suppress(TimeoutError):
                        async with asyncio.timeout(self.auth_delay):
                            self.received_before_auth_reply.append(await ws.recv())
                reply = self.replies.get(action)
                if callable(reply):
                    reply = reply(request)
                if reply == "close":
                    await ws.close(4001, f"bad key {APP_KEY}")
                    return
                if reply is not None:
                    await ws.send(json.dumps(reply))
                    if "code" in reply:  # 실제 서버는 채널 오류를 보내고 잠시 뒤 연결을 닫는다
                        await asyncio.sleep(0.05)
                        await ws.close()
                        return
                elif action == "subscribe":
                    done = {"code": 0, "id": request["id"]}
                    await ws.send(json.dumps({"ret_code": 0, "ret_msg": "ok", "data": done, **self.skipped}))
                    self.live.append(ws)
                else:
                    if action == "auth":
                        self.session_ids.append(f"session-secret-{len(self.connections)}")
                    done = {"id": request["id"], "session_id": self.session_ids[-1], "server_time": 1}
                    await ws.send(json.dumps(done))

    async def push(self, *messages):
        for message in messages:
            await self.live[-1].send(message if isinstance(message, str) else json.dumps(message))


@pytest.fixture
async def server():
    fake = FakeMoomoo()
    async with serve(fake.handle, "127.0.0.1", 0) as listening:
        fake.port = next(iter(listening.sockets)).getsockname()[1]
        yield fake


@pytest.fixture
def private_key():
    return Ed25519PrivateKey.generate()


@pytest.fixture
def key_files(tmp_path, private_key):
    folder = tmp_path / "keys"
    folder.mkdir()
    pem = private_key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
    (folder / "private.pem").write_bytes(pem)
    (folder / "api.env").write_text(f"# moomoo\nMOOMOO_APP_KEY={APP_KEY}\n")
    return {"app_key_path": folder / "api.env", "private_key_path": folder / "private.pem"}


@pytest.fixture
def config(server, tmp_path, key_files):
    return RecorderConfig(
        symbols=("US.AAPL", "US.MSFT"),
        data_dir=tmp_path / "data",
        ws_url=f"ws://127.0.0.1:{server.port}/ws",
        flush_seconds=0.05,
        min_free_gb=0,
        **key_files,
    )


def make_recorder(config):
    return Recorder(config, load_credentials(config.app_key_path, config.private_key_path))


@asynccontextmanager
async def running(config):
    stop = asyncio.Event()
    recorder = make_recorder(config)
    task = asyncio.create_task(recorder.run(stop))
    try:
        yield recorder
    finally:
        stop.set()
        await asyncio.wait_for(task, 10)


async def until(condition, seconds=10):
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.01)


async def run_command(config, tmp_path, *options):
    """실제 명령을 별도 프로세스로 실행하고 종료 코드와 출력을 돌려준다."""
    path = tmp_path / "usstock.yaml"
    path.write_text(yaml.safe_dump(config.model_dump(mode="json")))
    command = [sys.executable, "-m", "tradingbot.usstock", "record", "--config", str(path), *options]
    process = await asyncio.create_subprocess_exec(
        *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(), 20)
    finally:
        if process.returncode is None:
            process.kill()
    return process.returncode, output.decode()


def recorded(config, kind, symbol="US.AAPL"):
    files = sorted((config.data_dir / "raw" / kind / symbol).rglob("*.zst"))
    return [record for path in files for record in read_raw(path)]


def messages(config, kind, symbol="US.AAPL"):
    return [message for _, message in recorded(config, kind, symbol)]


def gaps(config):
    files = sorted((config.data_dir / "gaps").glob("*.jsonl"))
    return [json.loads(line) for path in files for line in path.read_text().splitlines()]


def verify(private_key, data):
    payload = f"{data['timestamp_ms']}\n{data['nonce']}\nWEBSOCKET\nws/auth".encode()
    private_key.public_key().verify(base64.b64decode(data["authorization"], validate=True), payload)


async def test_authenticates_before_subscribing(server, config, private_key):
    server.auth_delay = 0.3
    started_ms = time.time_ns() // 1_000_000
    async with running(config):
        await until(lambda: server.live)

    assert server.received_before_auth_reply == []
    [[auth, subscribe]] = server.connections
    assert auth["action"] == "auth"
    assert auth["data"]["auth_type"] == "appkey"
    assert auth["data"]["credential_id"] == APP_KEY
    assert started_ms <= auth["data"]["timestamp_ms"] <= time.time_ns() // 1_000_000
    verify(private_key, auth["data"])
    symbols = ["US.AAPL", "US.MSFT"]
    assert subscribe == {"id": "2", "action": "subscribe", "order_book": symbols, "ticker": symbols}


async def test_every_quote_is_stored_as_received(server, config, monkeypatch):
    clock = iter(range(1_797_904_800_000, 1_797_904_900_000))
    monkeypatch.setattr(recorder_module, "now_ms", lambda: next(clock))
    written = []
    write = recorder_module.RawWriter.write

    def spy(self, kind, symbol, recv_ms, raw):
        written.append((kind, symbol, recv_ms, raw))
        write(self, kind, symbol, recv_ms, raw)

    monkeypatch.setattr(recorder_module.RawWriter, "write", spy)
    sent = [json.dumps(make(n, s)) for n in range(100) for make in (book, ticks) for s in config.symbols]
    async with running(config) as recorder:
        await until(lambda: server.live)
        await server.push({"timestamp": 1, "type": "MARKET_STATE", "data": {}}, *sent)
        await until(lambda: len(written) == len(sent))

    assert recorder  # 남아 있는 동안 확인해야, 객체가 사라지며 저절로 닫힌 파일과 구분된다
    for path in config.data_dir.rglob("*.zst"):
        assert zstd.decompress(path.read_bytes())  # 닫지 않은 파일이면 예외가 난다
    assert [raw for *_, raw in written] == sent
    for kind, make in (("order_book", book), ("ticker", ticks)):
        for symbol in config.symbols:
            stored = recorded(config, kind, symbol)
            assert [message for _, message in stored] == [make(n, symbol) for n in range(100)]
            assert [recv_ms for recv_ms, _ in stored] == [w[2] for w in written if w[:2] == (kind, symbol)]
    assert gaps(config) == []


async def test_quotes_around_replies_are_kept(server, config):
    """구독 응답보다 먼저 온 시세, 끊기기 직전의 시세, 줄바꿈이 든 시세도 남는다."""

    async def handle(ws):
        await ws.recv()
        await ws.send(json.dumps({"id": "1", "session_id": "s", "server_time": 1}))
        await ws.recv()
        await ws.send(json.dumps(book(1)))
        await ws.send(json.dumps({"ret_code": 0, "ret_msg": "", "data": {"code": 0, "id": "2"}}))
        await ws.send(json.dumps(book(2), indent=1))
        await ws.send("not json")
        await ws.send(json.dumps(book(3)))
        await ws.close()

    async with serve(handle, "127.0.0.1", 0) as other:
        port = next(iter(other.sockets)).getsockname()[1]
        async with running(config.model_copy(update={"connect_port": port})):
            await until(lambda: len(messages(config, "order_book")) >= 3)

    assert messages(config, "order_book")[:3] == [book(1), book(2), book(3)]


async def test_reconnects_and_records_one_gap(server, config):
    async with running(config):
        await until(lambda: server.live)
        await server.push(book(1), ticks(2, "US.MSFT"))
        await until(lambda: messages(config, "ticker", "US.MSFT"))
        server.live[0].transport.abort()
        await until(lambda: len(server.live) == 2)
        server.live[1].transport.abort()  # 시세를 다시 받기 전에 또 끊겨도 누락은 하나다
        await until(lambda: len(server.live) == 3)
        await server.push(book(3), book(4))
        await until(lambda: len(messages(config, "order_book")) == 3)

    assert server.actions() == [["auth", "subscribe"]] * 3
    nonces = [request["data"]["nonce"] for request in server.sent("auth")]
    assert len(set(nonces)) == 3
    [(before, _)] = recorded(config, "ticker", "US.MSFT")
    after = recorded(config, "order_book")[1][0]
    assert gaps(config) == [{"symbols": ["US.AAPL", "US.MSFT"], "from_ms": before, "to_ms": after}]


async def test_outage_until_stop_is_recorded(server, config):
    async with running(config):
        await until(lambda: server.live)
        await server.push(book(1))
        await until(lambda: messages(config, "order_book"))
        server.live[0].transport.abort()
        await until(lambda: len(server.live) == 2)

    [(before, _)] = recorded(config, "order_book")
    [gap] = gaps(config)
    assert gap["from_ms"] == before
    assert gap["to_ms"] > before


async def test_drop_before_any_quote_is_not_a_gap(server, config):
    async with running(config):
        await until(lambda: server.live)
        server.live[0].transport.abort()
        await until(lambda: len(server.live) == 2)

    assert gaps(config) == []


class Clock:
    """기록기가 보는 시각을 시험이 정한다."""

    def __init__(self, monkeypatch):
        self.ms = START
        monkeypatch.setattr(recorder_module, "now_ms", lambda: self.ms)


async def record_run(server, config, clock, *quotes):
    """한 번 실행해 (수신 시각, 메시지)를 차례로 기록하고 끝낸다."""
    server.live.clear()
    async with running(config):
        await until(lambda: server.live)
        for at_ms, message in quotes:
            clock.ms = at_ms
            kind = recorder_module.KINDS[message["type"]]
            await server.push(message)
            await until(lambda k=kind, m=message: m in messages(config, k, m["symbol"]))


async def test_downtime_between_runs_is_a_gap(server, config, monkeypatch):
    clock = Clock(monkeypatch)
    later = START + HOUR_MS
    # 중간가는 100 -> 101, 한 시간 뒤 200 -> 202라 실행마다 100bp씩 움직인다.
    await record_run(server, config, clock, (START, book(0)), (START + 200, book(1)))
    assert gaps(config) == []  # 처음 기록할 때는 누락이 없다
    await record_run(server, config, clock, (later, book(100)), (later + 200, book(102)))

    assert gaps(config) == [{"symbols": ["US.AAPL"], "from_ms": START + 200, "to_ms": later}]
    changes = summarize_folder(config.data_dir)["US.AAPL"].mid_change_bp
    assert changes[200] == pytest.approx(100.0)
    assert changes[500] is None  # 꺼져 있던 시간을 메우면 값이 생긴다
    assert changes[5_000] is None


async def test_downtime_after_a_kill_starts_at_the_last_whole_line(server, config, monkeypatch):
    clock = Clock(monkeypatch)
    quotes = [(START + n * 200, book(n)) for n in range(3)]
    await record_run(server, config, clock, *quotes)
    [path] = config.data_dir.rglob("*.zst")
    path.write_bytes(path.read_bytes()[:-20])  # 강제로 종료되어 끝이 잘린 파일
    whole = recorded(config, "order_book")
    assert 0 < len(whole) < len(quotes)
    # 더 최근 파일에 온전한 줄이 없으면 그 앞 파일을 본다.
    (path.parent / "025900000.jsonl.zst").write_bytes(b"")
    (path.parent / "025901000.jsonl.zst").write_bytes(path.read_bytes()[:8])

    await record_run(server, config, clock, (START + HOUR_MS, book(9)))

    last_ms = whole[-1][0]
    assert gaps(config) == [{"symbols": ["US.AAPL"], "from_ms": last_ms, "to_ms": START + HOUR_MS}]


async def test_unreadable_file_does_not_block_a_restart(server, config, monkeypatch):
    clock = Clock(monkeypatch)
    await record_run(server, config, clock, (START, book(0)))
    [path] = config.data_dir.rglob("*.zst")
    damaged = path.parent / "025900000.jsonl.zst"
    damaged.write_bytes(b"\0" * 64)

    recorder = make_recorder(config)

    assert recorder._resumed_ms == {"US.AAPL": START}


async def test_downtime_is_kept_per_symbol(server, config, monkeypatch):
    clock = Clock(monkeypatch)
    only_a = config.model_copy(update={"symbols": ("US.AAPL",)})
    first, second, third = START, START + HOUR_MS, START + 3 * HOUR_MS
    await record_run(
        server, config, clock, (first, book(0)), (first + 100, book(1, "US.MSFT")), (first + 300, ticks(2))
    )
    await record_run(server, only_a, clock, (second, book(3)))
    clock.ms = START + 2 * HOUR_MS
    await record_run(server, config, clock)  # 시세를 하나도 받지 못하고 끝난 실행
    everything = config.model_copy(update={"symbols": ("US.AAPL", "US.MSFT", "US.NVDA")})
    await record_run(server, everything, clock, (third, book(4)), (third + 500, book(5, "US.MSFT")))

    assert gaps(config) == [
        {"symbols": ["US.AAPL"], "from_ms": first + 300, "to_ms": second},
        {"symbols": ["US.AAPL"], "from_ms": second, "to_ms": third},
        {"symbols": ["US.MSFT"], "from_ms": first + 100, "to_ms": third},
    ]


async def test_reconnect_after_a_restart_is_a_separate_gap(server, config, monkeypatch):
    clock = Clock(monkeypatch)
    await record_run(server, config, clock, (START, book(0)))
    server.live.clear()
    clock.ms = START + 1_000
    async with running(config):
        await until(lambda: server.live)
        server.live[0].transport.abort()  # 첫 시세를 받기 전에 끊겨도 꺼져 있던 구간은 남는다
        await until(lambda: len(server.live) == 2)
        await server.push(book(1))
        await until(lambda: len(messages(config, "order_book")) == 2)
        server.live[1].transport.abort()
        await until(lambda: len(server.live) == 3)
        clock.ms = START + 5_000
        await server.push(book(2))
        await until(lambda: len(messages(config, "order_book")) == 3)

    assert gaps(config) == [
        {"symbols": ["US.AAPL"], "from_ms": START, "to_ms": START + 1_000},
        {"symbols": ["US.AAPL", "US.MSFT"], "from_ms": START + 1_000, "to_ms": START + 5_000},
    ]


async def test_gap_is_not_joined_to_a_cut_line(server, config, monkeypatch, capsys):
    clock = Clock(monkeypatch)
    await record_run(server, config, clock, (START, book(0)))
    path = config.data_dir / "gaps" / "2026-12-22.jsonl"
    path.parent.mkdir()
    path.write_text('{"symbols": ["US.AA')

    await record_run(server, config, clock, (START + 200, book(1)))

    cut, line = path.read_text().splitlines()
    assert cut == '{"symbols": ["US.AA'
    assert json.loads(line) == {"symbols": ["US.AAPL"], "from_ms": START, "to_ms": START + 200}
    assert path.read_text().endswith("\n")
    assert summarize_folder(config.data_dir)["US.AAPL"].mid_change_bp[200] is None
    assert "1번째 줄" in capsys.readouterr().err


async def test_refreshes_periodically_with_new_values(server, config, private_key):
    async with running(config.model_copy(update={"refresh_seconds": 0.2})):
        await until(lambda: server.live)
        started = time.monotonic()
        await until(lambda: len(server.sent("refresh")) == 3)
        elapsed = time.monotonic() - started
        await server.push(book(1))
        await until(lambda: messages(config, "order_book"))

    assert 0.4 < elapsed < 3
    assert len(server.connections) == 1
    signed = [request["data"] for request in server.sent("auth") + server.sent("refresh")]
    assert len({data["timestamp_ms"] for data in signed}) == len(signed)
    assert len({data["nonce"] for data in signed}) == len(signed)
    for data in signed:
        assert data["credential_id"] == APP_KEY
        verify(private_key, data)


def test_refresh_period_limits():
    assert RecorderConfig(symbols=("US.AAPL",)).refresh_seconds == 300
    assert RecorderConfig(symbols=("US.AAPL",), refresh_seconds=599).refresh_seconds == 599
    for seconds in (600, 601, 0, -1, float("nan")):
        with pytest.raises(ValidationError):
            RecorderConfig(symbols=("US.AAPL",), refresh_seconds=seconds)


@pytest.mark.parametrize("action", ["auth", "subscribe", "refresh"])
async def test_rejection_ends_with_the_cause(server, config, tmp_path, action):
    server.replies[action] = DENIED
    code, output = await run_command(config.model_copy(update={"refresh_seconds": 0.2}), tmp_path)

    assert code == 1
    assert "ERROR" in output
    assert action in output
    assert "ret_code=-9" in output
    assert "permission_denied" in output
    assert "no quota" in output
    assert "Traceback" not in output
    assert len(server.sent(action)) == 1
    assert len(server.connections) == 1


@pytest.fixture
def no_delay(monkeypatch):
    """다시 연결하기 전에 기다리지 않는다."""
    monkeypatch.setattr(recorder_module.random, "uniform", lambda low, high: 0.01)
    monkeypatch.setattr(recorder_module, "MAX_RETRY_DELAY", 0.01)


@pytest.mark.parametrize("action", ["auth", "subscribe", "refresh"])
async def test_channel_error_ends_with_the_cause(server, config, tmp_path, action):
    """실제 서버는 인증 실패를 ret_code 없이 최상위 code와 msg로 알린다."""
    number = ["auth", "subscribe", "refresh"].index(action) + 1
    server.replies[action] = {"id": str(number), "code": 4002, "msg": "auth_failed"}
    code, output = await run_command(config.model_copy(update={"refresh_seconds": 0.2}), tmp_path)

    assert code == 1
    assert f"ERROR 기록을 끝냄: 서버가 {action} 요청을 거부함" in output
    assert "code=4002" in output
    assert "msg=auth_failed" in output
    assert "예상과 다름" not in output
    assert "Traceback" not in output
    assert len(server.sent(action)) == 1
    assert len(server.connections) == 1


@pytest.mark.parametrize("code", [4000, 4001, 4003, 4004, 5000, "4002", 9999])
async def test_permanent_channel_errors_are_not_retried(server, config, code):
    server.replies["auth"] = {"id": "1", "code": code, "msg": "no"}
    with pytest.raises(RecorderError, match=f"code={code}, msg=no"):
        await asyncio.wait_for(make_recorder(config).run(asyncio.Event()), 10)

    assert server.actions() == [["auth"]]


async def test_channel_error_between_requests_is_noticed(server, config):
    async def feed():
        await until(lambda: server.live)
        text = f"{APP_KEY} {server.session_ids[-1]} {server.sent('auth')[0]['data']['authorization']}"
        await server.push({"code": 4001, "msg": text})

    with pytest.raises(RecorderError, match=r"code=4001, msg=\*\*\* \*\*\* \*\*\*$"):
        async with asyncio.timeout(10):
            await asyncio.gather(make_recorder(config).run(asyncio.Event()), feed())
    assert len(server.connections) == 1


@pytest.mark.parametrize("code", [5002, 5003, 5004])
async def test_temporary_channel_error_is_retried(server, config, caplog, no_delay, code):
    busy = {"id": "1", "code": code, "msg": f"busy {APP_KEY}"}
    server.replies["auth"] = lambda request: busy if len(server.connections) == 1 else None
    async with running(config):
        await until(lambda: server.live)
        await server.push(book(1))
        await until(lambda: messages(config, "order_book"))

    assert server.actions() == [["auth"], ["auth", "subscribe"]]
    assert f"code={code}, msg=busy ***" in caplog.text
    assert APP_KEY not in caplog.text


async def test_lasting_temporary_error_ends_with_the_cause(server, config, no_delay):
    server.replies["auth"] = {"id": "1", "code": 5003, "msg": "busy"}
    with pytest.raises(RecorderError, match="code=5003, msg=busy"):
        await asyncio.wait_for(make_recorder(config).run(asyncio.Event()), 10)

    assert server.actions() == [["auth"]] * recorder_module.MAX_UNANSWERED


def rejected(symbol, reason="permission_denied"):
    return {"code": symbol, "reason": reason}


def started_with(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("구독 시작")]


def warned(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]


async def test_rejected_symbol_is_reported_and_the_rest_recorded(server, config, caplog):
    caplog.set_level(logging.INFO)
    server.skipped = {"skipped": [rejected("US.MSFT"), rejected("US.MSFT")]}
    async with running(config):
        await until(lambda: server.live)
        await server.push(book(1), ticks(2))
        await until(lambda: messages(config, "ticker"))
        assert started_with(caplog) == ["구독 시작: US.AAPL"]
        assert warned(caplog) == ["구독이 거부됨: US.MSFT 전부(permission_denied)"]
        server.live[0].transport.abort()
        await until(lambda: len(server.live) == 2)
        await server.push(book(3))
        await until(lambda: len(messages(config, "order_book")) == 2)

    [gap] = gaps(config)  # 거부된 종목이 있어도 받던 종목의 누락은 남는다
    assert "US.AAPL" in gap["symbols"]


async def test_partly_rejected_symbol_is_marked(server, config, caplog):
    caplog.set_level(logging.INFO)
    server.skipped = {"skipped": [rejected("US.MSFT", "unsupported")]}
    async with running(config):
        await until(lambda: server.live)
        await server.push(ticks(1, "US.MSFT"))
        await until(lambda: messages(config, "ticker", "US.MSFT"))

    assert started_with(caplog) == ["구독 시작: US.AAPL, US.MSFT(일부만)"]
    assert warned(caplog) == ["구독이 거부됨: US.MSFT 호가와 체결 중 일부(unsupported)"]


async def test_every_rejected_symbol_is_named(server, config, caplog):
    symbols = tuple(f"US.A{n}" for n in range(50))
    server.skipped = {"skipped": [rejected(symbol, f"no {APP_KEY}") for symbol in symbols[1:] * 2]}
    async with running(config.model_copy(update={"symbols": symbols})):
        await until(lambda: server.live and warned(caplog))

    [warning] = warned(caplog)
    assert all(f"{symbol} 전부(no ***)" in warning for symbol in symbols[1:])


async def test_nothing_left_to_record_ends_with_the_cause(server, config, tmp_path):
    reasons = ["permission_denied", "unsupported"]
    server.skipped = {"skipped": [rejected(s, reason) for s in config.symbols for reason in reasons]}
    code, output = await run_command(config, tmp_path)

    assert code == 1
    assert "US.AAPL 전부(permission_denied, unsupported); US.MSFT 전부" in output
    assert "구독 시작" not in output
    assert "Traceback" not in output
    assert len(server.sent("subscribe")) == 1


@pytest.mark.parametrize(
    ("skipped", "warnings"),
    [
        (None, 0),
        ([], 0),
        ("odd", 1),
        ({"code": ["US.MSFT"]}, 1),
        ([None, 3, {}, {"code": None}, {"code": {}}, rejected("US.OTHER"), rejected(APP_KEY)], 1),
    ],
)
async def test_unexpected_skipped_does_not_stop_recording(server, config, caplog, skipped, warnings):
    caplog.set_level(logging.INFO)
    server.skipped = {"skipped": skipped}
    async with running(config):
        await until(lambda: server.live)
        await server.push(book(1))
        await until(lambda: messages(config, "order_book"))

    assert started_with(caplog) == ["구독 시작: US.AAPL, US.MSFT"]
    assert len(warned(caplog)) == warnings
    assert APP_KEY not in caplog.text


@pytest.mark.parametrize("status", [401, 403])
async def test_refused_handshake_is_not_retried(server, config, status):
    attempts = []

    def refuse(connection, request):
        attempts.append(request.path)
        return connection.respond(status, "no")

    async with serve(server.handle, "127.0.0.1", 0, process_request=refuse) as other:
        port = next(iter(other.sockets)).getsockname()[1]
        recorder = make_recorder(config.model_copy(update={"connect_port": port}))
        with pytest.raises(RecorderError, match=f"HTTP {status}"):
            await asyncio.wait_for(recorder.run(asyncio.Event()), 10)

    assert len(attempts) == 1


async def test_other_handshake_failures_are_retried(server, config, no_delay):
    attempts = []

    def refuse(connection, request):
        attempts.append(request.path)
        # 답이 없는 연결을 세는 한도보다 많이 실패해도 끝내지 않는다.
        if len(attempts) <= recorder_module.MAX_UNANSWERED + 1:
            return connection.respond(503, "busy")
        return None

    async with serve(server.handle, "127.0.0.1", 0, process_request=refuse) as other:
        port = next(iter(other.sockets)).getsockname()[1]
        async with running(config.model_copy(update={"connect_port": port})):
            await until(lambda: server.live)


async def test_rejection_inside_data_is_noticed(server, config):
    server.replies["subscribe"] = {"ret_code": 0, "ret_msg": "partial", "data": {"code": -3}}
    with pytest.raises(RecorderError, match="partial"):
        await asyncio.wait_for(make_recorder(config).run(asyncio.Event()), 10)


async def test_text_zero_is_success(server, config):
    server.replies["auth"] = {"ret_code": "0", "session_id": "s"}
    server.replies["subscribe"] = {"ret_code": "0", "data": {"code": "0", "id": "2"}}
    async with running(config.model_copy(update={"refresh_seconds": 0.1})):
        await until(lambda: server.sent("refresh"))

    assert len(server.connections) == 1


@pytest.mark.parametrize(
    ("reply", "cause"),
    [
        ({"ret_code": None}, ""),
        ({"ret_code": None, "ret_msg": f"odd {APP_KEY}", "session_id": "s-secret"}, r"ret_msg=odd \*\*\*"),
        ({"ret_code": 0, "ret_msg": "ok", "error": {"detail": "?"}}, "ret_msg=ok"),
        ({"error": {"detail": "?"}}, ""),
    ],
)
async def test_unexpected_reply_is_explained(server, config, reply, cause):
    server.replies["subscribe"] = reply
    with pytest.raises(RecorderError, match=f"subscribe.*응답 형식이 예상과 다름.*{cause}") as raised:
        await asyncio.wait_for(make_recorder(config).run(asyncio.Event()), 10)

    assert APP_KEY not in str(raised.value)
    assert "s-secret" not in str(raised.value)
    assert len(server.connections) == 1


async def test_gives_up_when_auth_is_never_answered(server, config, monkeypatch):
    """거부한다는 응답 없이 끊기만 해도 같은 인증을 끝없이 보내지 않는다."""
    monkeypatch.setattr(recorder_module, "MAX_RETRY_DELAY", 0.01)
    monkeypatch.setattr(recorder_module.random, "uniform", lambda low, high: 0.01)
    server.replies["auth"] = "close"
    with pytest.raises(RecorderError, match="4001") as raised:
        await asyncio.wait_for(make_recorder(config).run(asyncio.Event()), 10)

    assert APP_KEY not in str(raised.value)
    assert server.actions() == [["auth"]] * recorder_module.MAX_UNANSWERED


async def test_silent_server_is_retried(server, config, monkeypatch):
    monkeypatch.setattr(recorder_module, "REPLY_TIMEOUT", 0.1)
    server.replies["auth"] = {"note": "응답이 아님"}
    async with running(config):
        await until(lambda: len(server.connections) == 1)
        await until(lambda: server.sent("auth"))
        await asyncio.sleep(0.15)
        del server.replies["auth"]
        await until(lambda: server.live)

    assert server.actions()[0] == ["auth"]


async def test_duration_ends_cleanly(server, config, tmp_path):
    async def feed():
        await until(lambda: server.live)
        await server.push(book(1), ticks(2))

    started = time.monotonic()
    (code, output), _ = await asyncio.gather(run_command(config, tmp_path, "--duration", "2"), feed())

    assert code == 0, output
    assert 2 <= time.monotonic() - started < 8
    assert messages(config, "order_book") == [book(1)]
    assert messages(config, "ticker") == [ticks(2)]
    for path in config.data_dir.rglob("*.zst"):
        assert zstd.decompress(path.read_bytes()).endswith(b"\n")  # 닫지 않은 파일이면 예외가 난다


async def test_secrets_never_leave_the_process(server, config, tmp_path, key_files, caplog):
    """인증, 갱신, 재연결, 비밀값을 되돌려 보내는 거부까지 거친 뒤 남은 것을 모두 뒤진다."""
    caplog.set_level(logging.DEBUG)
    refreshing = config.model_copy(update={"refresh_seconds": 0.2})
    echoed = []

    def echo(request):
        if len(server.sent("refresh")) < 3:
            return {"id": request["id"], "session_id": server.session_ids[-1], "server_time": 1}
        text = f"{APP_KEY} {request['data']['authorization']} {server.session_ids[-1]}"
        echoed.append(text)
        return {"ret_code": -1, "ret_msg": text, "session_id": "late-secret", "error": {"message": text}}

    async def feed():
        await until(lambda: server.live)
        await server.push(book(1), {"type": "NEW", "symbol": APP_KEY})
        await until(lambda: server.sent("refresh"))
        await server.live[0].close(1011, f"bye {APP_KEY}")

    server.replies["refresh"] = echo
    outcome, _ = await asyncio.gather(
        make_recorder(refreshing).run(asyncio.Event()), feed(), return_exceptions=True
    )
    assert isinstance(outcome, RecorderError)
    assert "ret_code=-1" in str(outcome)

    server.live.clear()
    (code, output), _ = await asyncio.gather(run_command(refreshing, tmp_path), feed_once(server))
    assert code == 1
    assert len(echoed) == 2

    signatures = [r["data"]["authorization"] for r in server.sent("auth") + server.sent("refresh")]
    pem = key_files["private_key_path"].read_text().splitlines()[1]
    hidden = [APP_KEY, pem, "late-secret", *server.session_ids, *signatures]
    # 같은 프로세스에 떠 있는 가짜 서버의 로그는 기록기가 남긴 것이 아니다.
    logged = [r.getMessage() for r in caplog.records if not r.name.startswith("websockets.server")]
    contents = [str(outcome), repr(outcome), output, *logged]
    for path in config.data_dir.rglob("*"):
        contents.append(str(path))
        if path.suffix == ".zst":
            contents.extend(json.dumps(message) for _, message in read_raw(path))
        elif path.is_file():
            contents.append(path.read_text())
    assert messages(config, "order_book")
    assert any("bye" in line for line in logged)
    for secret in hidden:
        assert not any(secret in content for content in contents)


async def feed_once(server):
    await until(lambda: server.live)
    await server.push(book(9))


def test_credential_errors_do_not_show_contents(tmp_path, key_files):
    broken = tmp_path / "broken.pem"
    broken.write_text("-----BEGIN PRIVATE KEY-----\nTOPSECRET\n-----END PRIVATE KEY-----\n")
    rsa = tmp_path / "rsa.pem"
    rsa_key = generate_private_key(public_exponent=65537, key_size=2048)
    rsa.write_bytes(rsa_key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
    for path in (broken, rsa, tmp_path / "missing.pem"):
        with pytest.raises(CredentialError, match=path.name) as raised:
            load_credentials(key_files["app_key_path"], path)
        assert "TOPSECRET" not in str(raised.value)

    empty = tmp_path / "empty.env"
    empty.write_text("OTHER=TOPSECRET\nMOOMOO_APP_KEY=\n")
    with pytest.raises(CredentialError, match="MOOMOO_APP_KEY") as raised:
        load_credentials(empty, key_files["private_key_path"])
    assert "TOPSECRET" not in str(raised.value)


@pytest.mark.parametrize("content", ["app_key: TOPSECRET", "TOPSECRET", "a: b: TOPSECRET"])
def test_config_errors_do_not_show_contents(tmp_path, content, caplog):
    path = tmp_path / "wrong.yaml"
    path.write_text(content)

    assert cli.main(["record", "--config", str(path)]) == 1
    assert "시작하지 못함" in caplog.text
    assert "TOPSECRET" not in caplog.text


def test_default_config_is_separate_from_collector():
    config = load_config(Path(__file__).parents[1] / "config" / "usstock.yaml")

    assert config.data_dir == Path("data/usstock")
    assert config.ws_url == f"wss://{SERVER_NAME}/ws"
    assert config.app_key_path == Path.home() / ".config/moomoo/api.env"
    assert config.private_key_path == Path.home() / ".config/moomoo/private.pem"


@pytest.mark.parametrize(
    "wrong",
    [
        {"data_dir": "data"},
        {"data_dir": "data/raw"},
        {"data_dir": "data/status/us"},
        {"ws_url": "ws://example.com/ws"},
        {"ws_url": "https://webapi-quote.moomoo.com/ws"},
        {"symbols": ["AAPL"]},
        {"symbols": ["US.../../etc"]},
        {"symbols": ["US.AAPL", "us.aapl"]},
        {"symbols": [f"US.A{n}" for n in range(51)]},
        {"connect_port": 0},
        {"unknown": 1},
    ],
)
def test_wrong_config_is_rejected(wrong):
    with pytest.raises(ValidationError):
        RecorderConfig.model_validate({"symbols": ["US.AAPL"], **wrong})


async def test_low_disk_ends_recording(server, config):
    with pytest.raises(RecorderError, match="디스크"):
        await make_recorder(config.model_copy(update={"min_free_gb": 1e9})).run(asyncio.Event())
    assert server.connections == []


async def test_storage_failure_is_not_retried(server, config):
    config.data_dir.mkdir()
    (config.data_dir / "raw").write_text("폴더 자리를 막는 파일")

    async def feed():
        await until(lambda: server.live)
        await server.push(book(1))

    with pytest.raises(RecorderError, match="저장하지 못함"):
        async with asyncio.timeout(10):
            await asyncio.gather(make_recorder(config).run(asyncio.Event()), feed())
    assert len(server.connections) == 1


def server_tls(tmp_path, name):
    """스스로 서명한 인증서로 서버 TLS 설정을 만들고 인증서 경로와 함께 돌려준다."""
    key = generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = tmp_path / "server.crt", tmp_path / "server.key"
    cert_path.write_bytes(certificate.public_bytes(Encoding.PEM))
    key_path.write_bytes(key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(cert_path, key_path)
    return context, cert_path


@pytest.mark.parametrize(("certified", "trusted"), [(SERVER_NAME, True), ("127.0.0.1.example", False)])
async def test_tunnel_keeps_the_tls_server_name(tmp_path, key_files, monkeypatch, certified, trusted):
    context, cert_path = server_tls(tmp_path, certified)
    monkeypatch.setenv("SSL_CERT_FILE", str(cert_path))
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:1")  # 프록시가 있어도 지정한 곳으로 간다
    names = []
    context.sni_callback = lambda sock, name, ctx: names.append(name)
    fake = FakeMoomoo()
    async with serve(fake.handle, "127.0.0.1", 0, ssl=context) as listening:
        port = next(iter(listening.sockets)).getsockname()[1]
        config = RecorderConfig(
            symbols=("US.AAPL",),
            data_dir=tmp_path / "data",
            connect_host="127.0.0.1",
            connect_port=port,
            min_free_gb=0,
            **key_files,
        )
        async with running(config):
            await until(lambda: fake.live if trusted else len(names) >= 2)

    assert set(names) == {SERVER_NAME}
    assert bool(fake.requests) is trusted  # 이름이 다른 서버에는 인증 정보를 보내지 않는다


async def test_only_quote_requests_are_sent(server, config):
    async with running(config.model_copy(update={"refresh_seconds": 0.1})):
        await until(lambda: server.sent("refresh"))

    assert {request["action"] for request in server.requests} == {"auth", "subscribe", "refresh"}
    assert set(server.sent("subscribe")[0]) == {"id", "action", "order_book", "ticker"}


def test_report_command_passes_arguments(monkeypatch):
    received = []

    def report(argv):
        received.append(argv)
        return 7

    monkeypatch.setattr("tradingbot.usstock.report.main", report)

    assert cli.main(["report", "data/usstock"]) == 7
    assert received == [["data/usstock"]]


@pytest.mark.parametrize("duration", ["0", "-1", "nan", "inf", "x"])
def test_wrong_duration_is_rejected(duration):
    with pytest.raises(SystemExit) as raised:
        cli.main(["record", f"--duration={duration}"])
    assert raised.value.code == 2
