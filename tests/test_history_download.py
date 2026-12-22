"""가짜 파일 저장소를 띄워 목록 읽기, 체크섬, 재시도, 이어받기를 확인한다."""

import hashlib
import io
import os
import signal
import subprocess
import sys
import threading
import zipfile
from collections import Counter
from contextlib import suppress
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit
from xml.sax.saxutils import escape

import pytest

from tradingbot.history import download
from tradingbot.history.__main__ import main
from tradingbot.history.config import HistoryConfig

ROOT = "data/futures/um/monthly/"
BTC_1D = "klines/BTCUSDT/1d/BTCUSDT-1d-2026-05.zip"
BTC_1H = "klines/BTCUSDT/1h/BTCUSDT-1h-2026-05.zip"
BTC_FUNDING = "fundingRate/BTCUSDT/BTCUSDT-fundingRate-2026-05.zip"
CHINESE_1D = "klines/币安人生USDT/1d/币安人生USDT-1d-2026-05.zip"


def make_zip(text):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("data.csv", text)
    return buffer.getvalue()


class FakeArchive(ThreadingHTTPServer):
    """S3 목록 API와 파일 주소를 흉내 낸다. `faults`에는 경로별로 차례로 낼 장애를 넣는다."""

    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server_port}"
        self.files = {}
        self.page_size = 1000
        self.send_next_marker = True
        self.faults = {}
        self.requests = []
        self.list_queries = []
        self.stalled = threading.Event()
        self.release = threading.Event()
        self.lock = threading.Lock()
        self.active = self.max_active = 0
        self.rendezvous = None

    def add(self, path, content=None):
        content = make_zip(path) if content is None else content
        name = path.rsplit("/", 1)[-1]
        self.files[path] = content
        self.files[f"{path}.CHECKSUM"] = f"{hashlib.sha256(content).hexdigest()}  {name}\n".encode()

    def count(self, path):
        return Counter(self.requests)[path]

    def page(self, query):
        prefix, marker = query["prefix"][0], query.get("marker", [""])[0]
        assert query["delimiter"] == ["/"]
        entries = set()
        for path in self.files:
            key = ROOT + path
            if key.startswith(prefix):
                head, slash, _ = key.removeprefix(prefix).partition("/")
                entries.add(prefix + head + slash)
        left = sorted(entry for entry in entries if entry > marker)
        shown = left[: self.page_size]
        more = len(left) > len(shown)
        body = "".join(
            f"<CommonPrefixes><Prefix>{escape(entry)}</Prefix></CommonPrefixes>"
            if entry.endswith("/")
            else f"<Contents><Key>{escape(entry)}</Key><Size>1</Size></Contents>"
            for entry in shown
        )
        following = f"<NextMarker>{escape(shown[-1])}</NextMarker>" if more and self.send_next_marker else ""
        return (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            f"<Name>data.binance.vision</Name><Prefix>{escape(prefix)}</Prefix><Marker>{escape(marker)}</Marker>"
            f"{following}<IsTruncated>{str(more).lower()}</IsTruncated>{body}</ListBucketResult>"
        ).encode()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        server = self.server
        assert self.path.isascii()
        url = urlsplit(self.path)
        if url.path == "/list":
            query = parse_qs(url.query)
            path = query["prefix"][0].removeprefix(ROOT)
            body = server.page(query)
            with server.lock:
                server.list_queries.append(query)
        else:
            path = unquote(url.path).removeprefix(f"/{ROOT}")
            body = server.files.get(path)
        with server.lock:
            server.requests.append(path)
            waiting = server.faults.get(path)
            fault = waiting.pop(0) if waiting else None
        if server.rendezvous and url.path != "/list":
            self.meet_others()
        if body is None:
            fault = 404
        if fault == "timeout":
            server.release.wait(10)
            return
        if fault == "disconnect":
            return
        if isinstance(fault, bytes):
            body, fault = fault, None
        self.send_response(fault or 200)
        self.send_header("Content-Length", "0" if fault in (404, 429, 500, 503) else str(len(body)))
        self.end_headers()
        if fault in (404, 429, 500, 503):
            return
        if fault in ("cut", "stall"):
            self.wfile.write(body[: len(body) // 2])
            self.wfile.flush()
            if fault == "stall":
                server.stalled.set()
                server.release.wait(30)
            return
        self.wfile.write(body)

    def meet_others(self):
        # 응답을 보낸 뒤에 세면 클라이언트의 다음 요청과 겹칠 수 있어, 보내기 전에 센다.
        server = self.server
        with server.lock:
            server.active += 1
            server.max_active = max(server.max_active, server.active)
        with suppress(threading.BrokenBarrierError):
            server.rendezvous.wait(5)
        with server.lock:
            server.active -= 1

    def send_response(self, code, message=None):
        super().send_response(code if isinstance(code, int) else 200, message)

    def log_message(self, *args):
        pass


@pytest.fixture
def archive():
    with FakeArchive() as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        yield server
        server.release.set()
        server.shutdown()
        thread.join()


@pytest.fixture
def config(archive, tmp_path):
    return HistoryConfig(
        data_dir=tmp_path / "data",
        holdout_start=date(2026, 7, 1),
        list_url=f"{archive.url}/list",
        file_url=archive.url,
        max_connections=4,
        max_attempts=3,
        retry_seconds=0,
        timeout_seconds=5,
    )


@pytest.fixture
def run(config, tmp_path, monkeypatch):
    path = tmp_path / "history.yaml"
    path.write_text(config.model_dump_json(), encoding="utf-8")  # JSON은 YAML이기도 하다

    def run(*args):
        monkeypatch.setattr(sys, "argv", ["history", "--config", str(path), *args])
        return main()

    run.config_path = path
    return run


def saved(config):
    root = config.data_dir / "history"
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_reads_every_page_and_stores_original_files(archive, config, run):
    archive.page_size = 2
    wanted = [
        "klines/LUNAUSDT/1d/LUNAUSDT-1d-2021-01.zip",
        "klines/LUNAUSDT/1d/LUNAUSDT-1d-2022-04.zip",
        "klines/LUNAUSDT/1d/LUNAUSDT-1d-2022-05.zip",
        "klines/ETHUSDT/1d/ETHUSDT-1d-2026-05.zip",
        "klines/龙虾USDT/1d/龙虾USDT-1d-2026-05.zip",
        BTC_1D,
        CHINESE_1D,
    ]
    unwanted = [
        "klines/BTCBUSD/1d/BTCBUSD-1d-2022-05.zip",
        "klines/BTCUSDT_210326/1d/BTCUSDT_210326-1d-2021-01.zip",
        "klines/ETHUSDC/1d/ETHUSDC-1d-2026-05.zip",
    ]
    for path in [*wanted, *unwanted]:
        archive.add(path)

    assert run() == 0

    assert saved(config) == {path: archive.files[path] for path in wanted}
    # 종목 폴더 8개를 두 개씩 네 번에 나누어 읽었다.
    assert archive.count("klines/") == 4


def test_last_key_is_the_marker_when_next_marker_is_absent(archive, config, run):
    archive.page_size = 2
    archive.send_next_marker = False
    paths = [f"klines/BTCUSDT/1d/BTCUSDT-1d-2026-0{month}.zip" for month in range(1, 6)]
    for path in paths:
        archive.add(path)

    assert run() == 0

    assert sorted(saved(config)) == paths
    markers = [query["marker"][0] for query in archive.list_queries if "marker" in query]
    assert markers[0] == f"{ROOT}{paths[0]}.CHECKSUM"


def test_hourly_and_funding_only_for_given_symbols(archive, config, run):
    eth = ["klines/ETHUSDT/1h/ETHUSDT-1h-2026-05.zip", "klines/ETHUSDT/1d/ETHUSDT-1d-2026-05.zip"]
    for path in [BTC_1D, BTC_1H, BTC_FUNDING, *eth]:
        archive.add(path)

    assert run() == 0
    assert set(saved(config)) == {BTC_1D, eth[1]}

    assert run("--symbols", "btcusdt", "BTCUSDT") == 0
    assert set(saved(config)) == {BTC_1D, BTC_1H, BTC_FUNDING, eth[1]}


def test_unknown_symbol_is_a_failure(archive, run, caplog):
    archive.add(BTC_1D)

    assert run("--symbols", "BTTCUSDT") == 1

    assert "klines/BTTCUSDT/1h/ 목록" in caplog.text
    assert "fundingRate/BTTCUSDT/ 목록" in caplog.text


def test_symbol_not_ending_in_usdt_is_refused(archive, run, capsys):
    with pytest.raises(SystemExit) as exit_info:
        run("--symbols", "BTCBUSD")

    assert exit_info.value.code == 2
    assert "USDT로 끝나는 종목만" in capsys.readouterr().err
    assert archive.requests == []


def test_bad_or_missing_checksum_is_not_saved(archive, config, run, caplog):
    missing = "klines/ETHUSDT/1d/ETHUSDT-1d-2026-05.zip"
    empty = "klines/XRPUSDT/1d/XRPUSDT-1d-2026-05.zip"
    for path in [BTC_1D, CHINESE_1D, missing, empty]:
        archive.add(path)
    archive.files[f"{BTC_1D}.CHECKSUM"] = f"{'0' * 64}  BTCUSDT-1d-2026-05.zip\n".encode()
    archive.files[f"{empty}.CHECKSUM"] = b""
    del archive.files[f"{missing}.CHECKSUM"]

    assert run() == 1

    assert set(saved(config)) == {CHINESE_1D}
    assert "실패 3건" in caplog.text
    assert f"실패: {BTC_1D} (체크섬이 다름)" in caplog.text
    assert f"실패: {empty} (체크섬이 다름)" in caplog.text
    assert f"실패: {missing} (체크섬 파일을 받지 못함: HTTP 404)" in caplog.text


def test_second_run_requests_only_what_is_missing(archive, config, run):
    archive.add(BTC_1D)
    assert run() == 0
    archive.add("klines/BTCUSDT/1d/BTCUSDT-1d-2026-06.zip")

    assert run() == 0

    assert archive.count(BTC_1D) == 1
    assert len(saved(config)) == 2


@pytest.mark.parametrize("fault", [429, 500, 503, "disconnect", "cut"])
@pytest.mark.parametrize("target", [BTC_1D, f"{BTC_1D}.CHECKSUM", "klines/", "klines/BTCUSDT/1d/"])
def test_temporary_failures_are_retried(archive, config, run, fault, target):
    archive.add(BTC_1D)
    archive.faults[target] = [fault, fault]

    assert run() == 0

    assert archive.count(target) == 3
    assert saved(config) == {BTC_1D: archive.files[BTC_1D]}


def test_timeout_is_retried(archive, config):
    archive.add(BTC_1D)
    archive.faults[BTC_1D] = ["timeout"]

    report = download.download_history(config.model_copy(update={"timeout_seconds": 0.5}))

    assert (report.downloaded, report.failures) == (1, [])
    assert archive.count(BTC_1D) == 2


def test_retry_interval_doubles_and_attempts_are_limited(archive, config, monkeypatch):
    waits = []
    monkeypatch.setattr(download.time, "sleep", waits.append)
    archive.add(BTC_1D)
    archive.faults[BTC_1D] = [503] * 10

    report = download.download_history(config.model_copy(update={"max_attempts": 4, "retry_seconds": 1}))

    assert waits == [1, 2, 4]
    assert archive.count(BTC_1D) == 4
    assert [failure.target for failure in report.failures] == [BTC_1D]


def test_failed_files_do_not_stop_the_rest(archive, config, run, caplog):
    gone, broken = "klines/AUSDT/1d/AUSDT-1d-2026-05.zip", "klines/BUSDT/1d/BUSDT-1d-2026-05.zip"
    for path in [gone, broken, BTC_1D, CHINESE_1D]:
        archive.add(path)
    archive.faults = {gone: [404], broken: ["cut"] * 3}

    assert run() == 1

    assert set(saved(config)) == {BTC_1D, CHINESE_1D}
    assert archive.count(gone) == 1  # 다시 해도 소용없는 오류는 재시도하지 않는다
    assert f"실패: {gone}" in caplog.text
    assert f"실패: {broken}" in caplog.text

    assert run() == 0
    assert set(saved(config)) == {gone, broken, BTC_1D, CHINESE_1D}


def test_unfinished_symbol_list_is_a_failure(archive, config, run, caplog):
    archive.page_size = 1
    for path in [BTC_1D, BTC_1H, BTC_FUNDING, CHINESE_1D]:
        archive.add(path)
    first_page = archive.page({"prefix": [f"{ROOT}klines/"], "delimiter": ["/"]})
    archive.faults["klines/"] = [first_page, 503, 503, 503]

    assert run("--symbols", "BTCUSDT") == 1

    assert "실패: 종목 목록" in caplog.text
    assert {BTC_1H, BTC_FUNDING} <= set(saved(config))


@pytest.mark.parametrize(
    "body",
    [
        b"<html>",
        b"<html></html>",
        b"<ListBucketResult><IsTruncated>true</IsTruncated></ListBucketResult>",
        b"<ListBucketResult><IsTruncated>false</IsTruncated></ListBucketResult>",
    ],
)
def test_strange_symbol_list_is_a_failure(archive, run, body):
    archive.add(BTC_1D)
    archive.faults["klines/"] = [body]

    assert run() == 1


def test_unfinished_file_list_is_a_failure_and_others_continue(archive, config, run, caplog):
    archive.add(BTC_1D)
    archive.add(CHINESE_1D)
    archive.faults["klines/BTCUSDT/1d/"] = [503] * 3

    assert run() == 1

    assert set(saved(config)) == {CHINESE_1D}
    assert "실패: klines/BTCUSDT/1d/ 목록" in caplog.text


def test_sealed_months_are_never_requested(archive, config, run):
    folders = {
        "klines/BTCUSDT/1d/": "BTCUSDT-1d",
        "klines/BTCUSDT/1h/": "BTCUSDT-1h",
        "fundingRate/BTCUSDT/": "BTCUSDT-fundingRate",
    }
    for folder, name in folders.items():
        for month in ["2026-06", "2026-07", "2026-08", "2027-01"]:
            archive.add(f"{folder}{name}-{month}.zip")
    last_open = {f"{folder}{name}-2026-06.zip" for folder, name in folders.items()}

    assert run("--symbols", "BTCUSDT") == 0

    assert set(saved(config)) == last_open
    requested = {path for path in archive.requests if ".zip" in path}
    assert requested == last_open | {f"{path}.CHECKSUM" for path in last_open}


def test_killed_process_leaves_no_partial_file(archive, config, run):
    archive.add(BTC_1D)
    archive.faults[BTC_1D] = ["stall"]
    process = subprocess.Popen(
        [sys.executable, "-m", "tradingbot.history", "--config", str(run.config_path)],
        stderr=subprocess.DEVNULL,
    )
    try:
        assert archive.stalled.wait(30)
    finally:
        process.kill()
        process.wait()

    assert BTC_1D not in saved(config)
    assert run() == 0
    assert saved(config)[BTC_1D] == archive.files[BTC_1D]


def test_interrupt_drops_waiting_files(archive, config, run):
    paths = [f"klines/BTCUSDT/1d/BTCUSDT-1d-20{year}-01.zip" for year in range(20, 27)]
    paths += [path.replace("BTC", "ETH") for path in paths]
    for path in paths:
        archive.add(path)
        archive.faults[path] = ["stall"]
    short = config.model_copy(update={"timeout_seconds": 0.5})
    run.config_path.write_text(short.model_dump_json(), encoding="utf-8")
    process = subprocess.Popen(
        [sys.executable, "-m", "tradingbot.history", "--config", str(run.config_path)],
        stderr=subprocess.PIPE,
    )
    try:
        assert archive.stalled.wait(30)
        process.send_signal(signal.SIGINT)
        _, output = process.communicate(timeout=30)
    finally:
        process.kill()

    assert process.returncode == 130
    assert "중단했습니다" in output.decode()
    assert len(saved(config)) < len(paths)


def test_final_name_appears_only_after_everything_is_written(archive, config, run, monkeypatch):
    archive.add(BTC_1D)
    target = config.data_dir / "history" / BTC_1D
    seen = []

    def die(fd):
        seen.append((target.exists(), [path.stat().st_size for path in target.parent.iterdir()]))
        raise OSError("디스크 오류")

    with monkeypatch.context() as patch:
        patch.setattr(download.os, "fsync", die)
        assert run() == 1

    assert seen == [(False, [len(archive.files[BTC_1D])])]
    assert saved(config) == {}
    assert run() == 0
    assert saved(config) == {BTC_1D: archive.files[BTC_1D]}


def test_verified_temporary_file_becomes_the_final_file(archive, config, run, monkeypatch):
    archive.add(BTC_1D)
    target = config.data_dir / "history" / BTC_1D
    written = []
    monkeypatch.setattr(download.os, "fsync", lambda fd: written.append(os.fstat(fd).st_ino))

    assert run() == 0

    # 최종 이름으로 다시 쓰지 않고 이름만 바꿨다면 같은 파일이다.
    assert written == [target.stat().st_ino]
    assert list(target.parent.iterdir()) == [target]


def test_simultaneous_requests_are_capped(archive, config):
    for month in range(1, 6):
        for symbol in ["AUSDT", "BUSDT", "CUSDT", "DUSDT"]:
            archive.add(f"klines/{symbol}/1d/{symbol}-1d-2026-0{month}.zip")
    archive.rendezvous = threading.Barrier(4)  # 네 요청이 함께 와야 응답한다

    report = download.download_history(config)

    assert (report.downloaded, report.failures) == (20, [])
    assert not archive.rendezvous.broken
    assert archive.max_active == 4


@pytest.mark.parametrize(
    ("holdout", "message"),
    [
        ("", "holdout_start: 필수 항목이 없습니다"),
        ("holdout_start: 2026-06-31", "달력에 없는 날짜"),
        ("holdout_start: 2026-13-01", "달력에 없는 날짜"),
    ],
)
def test_invalid_config_stops_before_any_request(archive, tmp_path, monkeypatch, caplog, holdout, message):
    path = tmp_path / "bad.yaml"
    urls = f"list_url: {archive.url}/list\nfile_url: {archive.url}\n"
    path.write_text(f"data_dir: {tmp_path / 'data'}\n{urls}{holdout}\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["history", "--config", str(path)])

    assert main() == 2

    assert message in caplog.text
    assert archive.requests == []
