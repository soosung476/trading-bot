"""시세 수집 서비스.

같은 스트림을 두 연결로 동시에 받는다. 한쪽이 끊겨도 다른 쪽이 이어 주고,
겹쳐 온 메시지는 일련번호로 걸러 한 번만 기록한다.
"""

import asyncio
import json
import logging
import random
import shutil
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any

import orjson
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import WebSocketException

from tradingbot.collector.config import CollectorConfig
from tradingbot.collector.continuity import Check, Continuity, Verdict
from tradingbot.collector.streams import KINDS, Stream, StreamKind, build_routes, stream_url
from tradingbot.collector.writer import RawWriter

log = logging.getLogger(__name__)

SLOTS = ("a", "b")
MAX_RETRY_DELAY = 60.0
STABLE_AFTER = 60.0


class SilentStreamError(Exception):
    """연결은 살아 있지만 와야 할 데이터가 오지 않는다."""


@dataclass
class StreamStats:
    messages: int = 0
    duplicates: int = 0
    gaps: int = 0
    sequence: int | None = None
    last_event_ms: int = 0
    last_recv_ms: int = 0


def now_ms() -> int:
    return time.time_ns() // 1_000_000


class Collector:
    def __init__(self, config: CollectorConfig, kinds: Sequence[StreamKind] = KINDS) -> None:
        self._config = config
        self._routes = build_routes(config.symbols, kinds)
        self._streams = {s.name: s for streams in self._routes.values() for s in streams}
        self._stats = {name: StreamStats() for name in self._streams}
        self._connections = {f"{route}-{slot}": False for route in self._routes for slot in SLOTS}
        self._reconnects = 0
        self._unknown = 0
        self._disk_low = False
        self._disk_free_gb = 0.0
        self._started_ms = now_ms()
        self._status_path = config.data_dir / "status" / "collector.json"
        self._restore()
        self._continuity = Continuity(
            {name: stats.sequence for name, stats in self._stats.items() if stats.sequence is not None}
        )
        self._writer = RawWriter(config.data_dir / "raw", config.zstd_level)

    async def run(self, stop: asyncio.Event) -> None:
        self._check_disk()
        try:
            async with asyncio.TaskGroup() as group:
                tasks = [
                    group.create_task(self._keep_connected(route, slot))
                    for route in self._routes
                    for slot in SLOTS
                ]
                tasks.append(group.create_task(self._housekeep()))
                await stop.wait()
                for task in tasks:
                    task.cancel()
        finally:
            self._writer.close()
            self._write_status()

    def status(self) -> dict[str, Any]:
        return {
            "started_ms": self._started_ms,
            "updated_ms": now_ms(),
            "connections": dict(self._connections),
            "reconnects": self._reconnects,
            "unknown_messages": self._unknown,
            "disk_free_gb": round(self._disk_free_gb, 1),
            "disk_low": self._disk_low,
            "streams": {
                name: {**asdict(stats), "max_silence": self._streams[name].kind.max_silence}
                for name, stats in self._stats.items()
            },
        }

    async def _keep_connected(self, route: str, slot: str) -> None:
        name = f"{route}-{slot}"
        streams = self._routes[route]
        url = stream_url(self._config.ws_host, route, streams)
        full_lifetime = self._config.connection_hours * 3600
        # 두 연결이 같은 때에 교대하지 않도록 한쪽의 첫 수명을 절반으로 줄인다.
        lifetime = full_lifetime / 2 if slot == "b" else full_lifetime
        delay = 1.0
        while True:
            opened = time.monotonic()
            try:
                async with connect(url, open_timeout=10, close_timeout=1) as ws:
                    self._connections[name] = True
                    log.info("%s 연결됨", name)
                    await self._read(ws, streams, lifetime)
                log.info("%s 정기 교대", name)
                lifetime, delay = full_lifetime, 1.0
                continue
            except (OSError, WebSocketException, SilentStreamError) as error:
                log.warning("%s 끊김: %s: %s", name, type(error).__name__, error)
            finally:
                self._connections[name] = False
            self._reconnects += 1
            if time.monotonic() - opened > STABLE_AFTER:
                delay = 1.0
            await asyncio.sleep(delay * random.uniform(0.5, 1.5))
            delay = min(delay * 2, MAX_RETRY_DELAY)

    async def _read(self, ws: ClientConnection, streams: Sequence[Stream], lifetime: float) -> None:
        """수명이 다할 때까지 메시지를 받는다."""
        opened = checked = time.monotonic()
        heard = dict.fromkeys((stream.name for stream in streams), opened)
        while True:
            raw: str | None = None
            try:
                async with asyncio.timeout(1):
                    raw = await ws.recv(decode=True)
            except TimeoutError:
                pass
            now = time.monotonic()
            if raw is not None and (name := self._handle(raw)) is not None:
                heard[name] = now
            if now - checked < 1:
                continue
            checked = now
            for stream in streams:
                limit = stream.kind.max_silence
                if limit is not None and now - heard[stream.name] > limit:
                    raise SilentStreamError(f"{stream.name}에서 {limit:g}초 넘게 데이터가 오지 않음")
            if now - opened >= lifetime:
                return

    def _handle(self, raw: str) -> str | None:
        """메시지 하나를 기록하고 스트림 이름을 돌려준다."""
        recv_ms = now_ms()
        try:
            message = orjson.loads(raw)
            stream = self._streams[message["stream"]]
            if self._disk_low:
                return stream.name
            event_ms = int(message["data"]["E"])
            check = self._continuity.check(stream, message["data"])
        except KeyError, TypeError, ValueError:
            self._keep_unknown(recv_ms, raw)
            return None

        stats = self._stats[stream.name]
        if check.verdict is Verdict.DUPLICATE:
            stats.duplicates += 1
            return stream.name
        if check.verdict is Verdict.GAP:
            stats.gaps += 1
            self._record_gap(stream, check, stats.last_event_ms, event_ms)
        self._writer.write(stream.kind.name, stream.symbol, recv_ms, raw)
        stats.messages += 1
        stats.sequence = check.current
        stats.last_event_ms = event_ms
        stats.last_recv_ms = recv_ms
        return stream.name

    def _keep_unknown(self, recv_ms: int, raw: str) -> None:
        """형식이 바뀌어 해석하지 못한 메시지도 나중에 복구할 수 있게 남긴다."""
        self._unknown += 1
        if self._unknown == 1 or self._unknown % 1000 == 0:
            log.warning("해석하지 못한 메시지(누적 %d건): %.200s", self._unknown, raw)
        if not self._disk_low:
            self._writer.write("unknown", "ALL", recv_ms, raw)

    def _record_gap(self, stream: Stream, check: Check, from_ms: int, to_ms: int) -> None:
        log.warning("%s 누락: %.1f초 구간", stream.name, (to_ms - from_ms) / 1000)
        path = self._config.data_dir / "gaps" / f"{datetime.fromtimestamp(to_ms / 1000, UTC):%Y-%m-%d}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "stream": stream.name,
            "from_sequence": check.previous,
            "to_sequence": check.current,
            "from_ms": from_ms,
            "to_ms": to_ms,
        }
        with path.open("a", encoding="utf-8") as file:
            file.write(json.dumps(record) + "\n")

    async def _housekeep(self) -> None:
        while True:
            await asyncio.sleep(self._config.flush_seconds)
            self._writer.flush(now_ms())
            self._check_disk()
            self._write_status()

    def _check_disk(self) -> None:
        self._config.data_dir.mkdir(parents=True, exist_ok=True)
        self._disk_free_gb = shutil.disk_usage(self._config.data_dir).free / 1e9
        low = self._disk_free_gb < self._config.min_free_gb
        if low and not self._disk_low:
            log.error("디스크 여유가 %.1fGB뿐이라 기록을 중단함", self._disk_free_gb)
        elif self._disk_low and not low:
            log.info("디스크 여유가 %.1fGB로 늘어 기록을 재개함", self._disk_free_gb)
        self._disk_low = low

    def _write_status(self) -> None:
        self._status_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._status_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.status(), indent=1), encoding="utf-8")
        temporary.replace(self._status_path)

    def _restore(self) -> None:
        """직전 실행의 마지막 번호를 이어받아, 멈춰 있던 동안의 누락도 기록되게 한다."""
        try:
            saved = json.loads(self._status_path.read_text(encoding="utf-8"))["streams"]
            for name, stats in self._stats.items():
                if name in saved:
                    stats.sequence = saved[name]["sequence"]
                    stats.last_event_ms = saved[name]["last_event_ms"]
        except FileNotFoundError:
            return
        except (KeyError, TypeError, ValueError) as error:
            log.warning("이전 상태를 읽지 못해 새로 시작함: %r", error)
