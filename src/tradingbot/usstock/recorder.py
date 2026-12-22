"""미국주식 호가와 체결 기록.

받은 원문을 그대로 저장하고 받지 못한 구간을 누락으로 남긴다. 연결은 connection.py가 맡는다.
"""

import asyncio
import json
import logging
import os
import random
import shutil
from collections.abc import Iterator, Sequence
from compression import zstd
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tradingbot.collector.reader import read_raw
from tradingbot.collector.writer import RawWriter
from tradingbot.usstock.auth import Credentials
from tradingbot.usstock.config import RecorderConfig
from tradingbot.usstock.connection import (
    MAX_RETRY_DELAY,
    MAX_UNANSWERED,
    REPLY_TIMEOUT,
    QuoteConnection,
    Redactor,
    RejectedError,
    RetryPolicy,
    Subscription,
    now_ms,
)

log = logging.getLogger(__name__)

KINDS = {"ORDER_BOOK": "order_book", "TICKER": "ticker"}


class RecorderError(Exception):
    """다시 연결해도 나아지지 않아 기록을 끝내야 한다."""


class Recorder:
    def __init__(self, config: RecorderConfig, credentials: Credentials) -> None:
        self._config = config
        self._writer = RawWriter(config.data_dir / "raw", config.zstd_level)
        self._last_recv_ms: int | None = None
        self._resumed_ms = self._restore()
        self._interrupted = False
        self._connection = QuoteConnection(
            config,
            credentials,
            Subscription(
                symbols=config.symbols,
                body={kind: list(config.symbols) for kind in KINDS.values()},
                per_symbol=len(KINDS),
                partial="호가와 체결 중 일부",
            ),
            on_push=self._on_push,
            on_drop=self._on_drop,
            redact=Redactor(),
            policy=RetryPolicy(REPLY_TIMEOUT, MAX_UNANSWERED, MAX_RETRY_DELAY, random.uniform),
            clock=now_ms,
        )

    def _restore(self) -> dict[str, int]:
        """이전 실행이 종목마다 마지막으로 받은 시각을 구한다. 처음 기록하는 종목은 빠진다.

        강제로 종료된 뒤에도 맞아야 하고 실행마다 종목이 다를 수 있어, 저장된 시세에서 직접 읽는다.
        """
        raw = self._config.data_dir / "raw"
        restored = {}
        with _storing():
            for symbol in self._config.symbols:
                found = [_last_saved_ms(raw / kind / symbol) for kind in KINDS.values()]
                times = [recv_ms for recv_ms in found if recv_ms is not None]
                if times:
                    restored[symbol] = max(times)
        return restored

    async def run(self, stop: asyncio.Event) -> None:
        """stop이 켜질 때까지 기록한다. 이어 갈 수 없으면 RecorderError를 낸다."""
        self._check_disk()
        tasks: list[asyncio.Task[Any]] = [
            asyncio.create_task(self._keep_connected()),
            asyncio.create_task(self._housekeep()),
            asyncio.create_task(stop.wait()),
        ]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            results = await asyncio.gather(*tasks, return_exceptions=True)
            with _storing():
                try:
                    if self._interrupted:
                        self._record_gap(now_ms())
                finally:
                    self._writer.close()
        for result in results:
            if isinstance(result, Exception):
                raise result

    async def _keep_connected(self) -> None:
        try:
            await self._connection.run()
        except RejectedError as error:
            raise RecorderError(str(error)) from error

    def _on_drop(self) -> None:
        self._interrupted = self._last_recv_ms is not None

    def _on_push(self, message: dict[str, Any], raw: str, recv_ms: int) -> None:
        push_type = message["type"]
        kind = KINDS.get(str(push_type))
        symbol = message.get("symbol")
        if kind is not None and symbol in self._config.symbols:
            self._record(kind, str(symbol), recv_ms, raw)
        elif push_type != "MARKET_STATE":
            self._connection.skip(f"type={push_type}, symbol={symbol}")

    def _record(self, kind: str, symbol: str, recv_ms: int, raw: str) -> None:
        with _storing():
            if self._resumed_ms:
                self._record_downtime(recv_ms)
            if self._interrupted:
                self._record_gap(recv_ms)
            # 한 줄에 한 메시지를 쓰는 형식이다. JSON에서 줄바꿈 문자는 값 바깥의 공백으로만 나온다.
            self._writer.write(kind, symbol, recv_ms, raw.replace("\r", " ").replace("\n", " "))
        self._last_recv_ms = recv_ms

    def _record_downtime(self, to_ms: int) -> None:
        """이전 실행의 마지막 수신부터 이번 실행의 첫 수신까지를 누락으로 남긴다.

        첫 시세를 받기 전에 끝나면 남기지 않는다. 다음 실행이 같은 시각을 다시 이어받는다.
        """
        symbols_by_start: dict[int, list[str]] = {}
        for symbol, from_ms in self._resumed_ms.items():
            symbols_by_start.setdefault(from_ms, []).append(symbol)
        self._resumed_ms = {}
        for from_ms, symbols in symbols_by_start.items():
            if from_ms < to_ms:
                self._write_gap(symbols, from_ms, to_ms)

    def _record_gap(self, to_ms: int) -> None:
        self._interrupted = False
        if self._last_recv_ms is not None:
            self._write_gap(self._config.symbols, self._last_recv_ms, to_ms)

    def _write_gap(self, symbols: Sequence[str], from_ms: int, to_ms: int) -> None:
        log.warning("누락: %s %.1f초 구간", ", ".join(symbols), (to_ms - from_ms) / 1000)
        path = self._config.data_dir / "gaps" / f"{datetime.fromtimestamp(to_ms / 1000, UTC):%Y-%m-%d}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {"symbols": symbols, "from_ms": from_ms, "to_ms": to_ms}
        line = json.dumps(record).encode() + b"\n"
        with path.open("a+b") as file:
            # 쓰다가 죽어 줄이 잘려 있으면, 이어 쓴 기록까지 깨진 줄에 붙지 않게 줄을 바꾼다.
            if file.tell() > 0:
                file.seek(-1, os.SEEK_END)
                if file.read(1) != b"\n":
                    line = b"\n" + line
            file.write(line)

    async def _housekeep(self) -> None:
        while True:
            await asyncio.sleep(self._config.flush_seconds)
            with _storing():
                self._writer.flush(now_ms())
            self._check_disk()

    def _check_disk(self) -> None:
        with _storing():
            self._config.data_dir.mkdir(parents=True, exist_ok=True)
            free_gb = shutil.disk_usage(self._config.data_dir).free / 1e9
        if free_gb < self._config.min_free_gb:
            raise RecorderError(f"디스크 여유가 {free_gb:.1f}GB뿐이라 기록을 끝냄")


def _last_saved_ms(folder: Path) -> int | None:
    """폴더에 저장된 마지막 수신 시각. 최근 파일에 온전한 줄이 없으면 그 앞 파일을 본다."""
    for path in sorted(folder.glob("*/*.jsonl.zst"), reverse=True):
        last_ms = None
        try:
            for recv_ms, _ in read_raw(path):
                last_ms = recv_ms
        except (ValueError, zstd.ZstdError) as error:
            # 깨진 파일 하나 때문에 다시 기록하지 못하는 일이 없게, 읽은 데까지만 쓴다.
            log.warning("이전 기록을 끝까지 읽지 못함: %s(%s)", path, type(error).__name__)
        if last_ms is not None:
            return last_ms
    return None


@contextmanager
def _storing() -> Iterator[None]:
    """저장 실패가 연결 오류(OSError)로 잡혀 재연결만 되풀이되지 않게 구분한다."""
    try:
        yield
    except OSError as error:
        raise RecorderError(f"저장하지 못함: {error}") from error
