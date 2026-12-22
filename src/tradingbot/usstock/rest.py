"""moomoo 조회 API. 과거 봉과 종목 이름만 묻는다.

과거 봉을 동시에 조회하면 거부되고(history_quota_busy) 한도가 IP마다 있어, 모든 요청을 한 번에 하나씩 보낸다.
"""

import asyncio
import io
import json
import logging
import ssl
from collections.abc import Sequence
from datetime import datetime, timedelta
from email.message import Message
from http.client import HTTPException, parse_headers
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

import orjson

from tradingbot.usstock.auth import Credentials
from tradingbot.usstock.candles import (
    INTERVALS,
    MAX_CANDLES,
    NEW_YORK,
    Candle,
    CandleError,
    CandleRefusedError,
    parse_history,
)
from tradingbot.usstock.config import RecorderConfig
from tradingbot.usstock.connection import Redactor, explain, is_success, now_ms

log = logging.getLogger(__name__)

REQUEST_TIMEOUT = 10.0
MAX_BODY = 10_000_000
MAX_ATTEMPTS = 4
RETRY_DELAY = 1.0
"""한도에 걸린 뒤 첫 번째로 기다리는 시간. 다시 걸릴 때마다 두 배로 늘린다."""

MAX_WAIT = 15.0
"""서버가 이보다 오래 기다리라고 하면 기다리지 않고 실패로 답한다."""

RATE_LIMITED = -11
# 서버 내부 오류와 일시 사용 불가. 잠시 뒤에는 될 수 있다.
TEMPORARY_RET_CODES = {-5, -6, -13}
AUTH_FAILED_STATUSES = {401, 403, 439}


class RestError(CandleError):
    """조회에 실패했지만 나중에는 될 수 있다."""


class RestRefusedError(CandleRefusedError):
    """서버가 요청을 거부했다."""


class RestClient:
    def __init__(self, config: RecorderConfig, credentials: Credentials, redact: Redactor) -> None:
        self._credentials = credentials
        self._redact = redact
        self._redact.add(credentials.app_key)
        url = urlsplit(config.rest_url)
        secure = url.scheme == "https"
        self._server_name = url.hostname or ""
        self._host_header = url.netloc
        self._connect_host = config.rest_connect_host or self._server_name
        self._connect_port = config.rest_connect_port or url.port or (443 if secure else 80)
        self._tls = ssl.create_default_context() if secure else None
        self._lock = asyncio.Lock()
        self._resume_at = 0.0
        self.blocked: str | None = None
        """인증이 거부된 원인. 한 번 거부되면 더 요청하지 않는다."""

    async def history(self, symbol: str, interval: str) -> list[Candle]:
        spec = INTERVALS[interval]
        today = datetime.fromtimestamp(now_ms() / 1000, NEW_YORK).date()
        # 날짜만 적으면 분·시간 봉은 그날 0시까지만 오므로, 오늘 봉까지 받으려면 내일을 적는다.
        end = today if spec.minutes is None else today + timedelta(days=1)
        query = {
            "autype": 1,
            "end": end.isoformat(),
            "extended_time": 0,
            "ktype": spec.ktype,
            "num": MAX_CANDLES,
        }
        path = f"/api/v1.0/quote/{quote(symbol)}/history-kline"
        data = await self._call("GET", path, urlencode(query))
        rows = data.get("kline_list")
        if not isinstance(rows, list):
            raise RestError("응답 형식이 예상과 다름(kline_list가 없음)")
        return parse_history(interval, rows, data.get("volume_precision"))

    async def names(self, symbols: Sequence[str]) -> dict[str, str]:
        body = json.dumps({"code_list": list(symbols)}).encode()
        data = await self._call("POST", "/api/v1.0/quote/snapshot", body=body)
        rows = data.get("snapshot_list")
        found = {}
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and row.get("code") in symbols and isinstance(row.get("name"), str):
                if name := self._redact(row["name"].strip()):
                    found[row["code"]] = name
        return found

    async def _call(self, method: str, path: str, query: str = "", body: bytes = b"") -> dict[str, Any]:
        """성공 응답의 data를 돌려준다. 한도에 걸리면 간격을 두고 몇 번만 다시 보낸다."""
        loop = asyncio.get_running_loop()
        async with self._lock:
            delay = RETRY_DELAY
            reason = "한도에 걸림"
            for _ in range(MAX_ATTEMPTS):
                if self.blocked is not None:
                    raise RestRefusedError(self.blocked)
                wait_seconds = self._resume_at - loop.time()
                if wait_seconds > MAX_WAIT:
                    raise RestError(
                        f"요청 한도에 걸려 {wait_seconds:.0f}초 뒤에 다시 조회할 수 있음({reason})"
                    )
                await asyncio.sleep(max(wait_seconds, 0))
                status, headers, message = await self._send(method, path, query, body)
                limited = (
                    status == 429
                    or str(message.get("ret_code")) == str(RATE_LIMITED)
                    or str(message.get("code")) == "-12011"
                )
                if not limited:
                    return self._check(status, message)
                reason = explain(message, self._redact)
                # 다음 요청까지 함께 늦춘다. 한도는 종목이 아니라 IP마다 있다.
                self._resume_at = loop.time() + max(_retry_after(headers), delay)
                delay *= 2
            raise RestError(f"{MAX_ATTEMPTS}번 요청했지만 한도에 걸림({reason})")

    def _check(self, status: int, message: dict[str, Any]) -> dict[str, Any]:
        reason = f"HTTP {status}, {explain(message, self._redact)}"
        if "ret_code" not in message:
            if status in AUTH_FAILED_STATUSES or str(message.get("code")) == "-12006":
                self.blocked = f"moomoo가 조회 API 인증을 거부함: {reason}"
                raise RestRefusedError(self.blocked)
            raise RestError(reason)
        code = message["ret_code"]
        if not is_success(code):
            if status >= 500 or str(code) in {str(known) for known in TEMPORARY_RET_CODES}:
                raise RestError(reason)
            raise RestRefusedError(reason)
        data = message.get("data")
        if status != 200 or not isinstance(data, dict):
            raise RestError(reason)
        return data

    async def _send(
        self, method: str, path: str, query: str, body: bytes
    ) -> tuple[int, Message, dict[str, Any]]:
        signed = self._credentials.sign_request(now_ms(), method, path, query, body)
        self._redact.add(signed["Authorization"])
        headers = {
            "Host": self._host_header,
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "Connection": "close",
            **signed,
        }
        if body:
            headers |= {"Content-Type": "application/json", "Content-Length": str(len(body))}
        target = f"{path}?{query}" if query else path
        lines = [f"{method} {target} HTTP/1.1", *(f"{name}: {value}" for name, value in headers.items())]
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                status, received, content = await self._exchange(
                    "\r\n".join([*lines, "", ""]).encode() + body
                )
        except TimeoutError:
            raise RestError(f"{REQUEST_TIMEOUT:g}초 안에 응답이 오지 않음") from None
        except (OSError, EOFError, ValueError, asyncio.LimitOverrunError, HTTPException) as error:
            raise RestError(f"{type(error).__name__}: {self._redact(str(error))}") from None
        try:
            message = orjson.loads(content)
        except orjson.JSONDecodeError:
            message = None
        return status, received, message if isinstance(message, dict) else {}

    async def _exchange(self, request: bytes) -> tuple[int, Message, bytes]:
        """요청 하나를 보내고 응답 하나를 받는다.

        표준 라이브러리의 HTTP 클라이언트는 취소할 수 없어 끝낼 때 멈출 수 있으므로 직접 주고받는다.
        """
        reader, writer = await asyncio.open_connection(
            self._connect_host,
            self._connect_port,
            ssl=self._tls,
            # 다른 곳을 거쳐 연결해도 인증서는 원래 서버 이름으로 검증한다.
            server_hostname=self._server_name if self._tls else None,
        )
        try:
            writer.write(request)
            await writer.drain()
            head = await reader.readuntil(b"\r\n\r\n")
            status_line, _, raw_headers = head.partition(b"\r\n")
            status = int(status_line.split()[1])
            headers = parse_headers(io.BytesIO(raw_headers))
            return status, headers, await _read_body(reader, headers)
        except IndexError:
            raise ValueError("HTTP 응답이 아님") from None
        finally:
            writer.transport.abort()


async def _read_body(reader: asyncio.StreamReader, headers: Message) -> bytes:
    if "chunked" in headers.get("Transfer-Encoding", "").lower():
        content = b""
        while size := int((await reader.readline()).split(b";")[0], 16):
            if size < 0 or len(content) + size > MAX_BODY:
                raise ValueError("응답이 너무 큼")
            content += await reader.readexactly(size)
            await reader.readexactly(2)
        return content
    length = headers.get("Content-Length")
    size = MAX_BODY + 1 if length is None else int(length)
    if length is not None:
        if not 0 <= size <= MAX_BODY:
            raise ValueError("응답이 너무 큼")
        return await reader.readexactly(size)
    content = b""
    while chunk := await reader.read(65536):
        content += chunk
        if len(content) > MAX_BODY:
            raise ValueError("응답이 너무 큼")
    return content


def _retry_after(headers: Message) -> float:
    """서버가 기다리라고 한 초. 날짜로 적혀 있거나 없으면 0이다."""
    value = headers.get("Retry-After", "").strip()
    return float(value) if value.isascii() and value.isdecimal() and len(value) < 6 else 0
