"""브라우저가 접속하는 중계 서버. 화면 파일, 조회 API, 시세 WebSocket을 한 포트에서 준다.

이 컴퓨터에서만 접속을 받는다. 다른 웹페이지가 브라우저를 시켜 시세를 읽지 못하게 Host와 Origin도 확인한다.
"""

import asyncio
import logging
from http import HTTPStatus
from pathlib import Path
from urllib.parse import parse_qsl, quote, unquote

import orjson
from websockets.asyncio.server import Server, ServerConnection, serve
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request, Response

from tradingbot.usstock.candles import INTERVALS, CandleError, CandleRefusedError
from tradingbot.usstock.relay import CANDLE_TIMEOUT, Relay, Subscriber

log = logging.getLogger(__name__)

# websockets는 요청마다 INFO를 남긴다. 화면 파일까지 찍히면 정작 볼 로그가 묻힌다.
http_log = logging.getLogger(f"{__name__}.http")
http_log.setLevel(logging.WARNING)

HOST = "127.0.0.1"
DEFAULT_PORT = 8766
SITE_DIR = Path(__file__).resolve().parents[3] / "site"
API = "/api/stock/"
SEND_TIMEOUT = 10.0
"""브라우저가 이만큼 받지 않으면 연결을 끊는다. 화면은 스스로 다시 접속한다."""

SHUTDOWN_SECONDS = 2.0

CONTENT_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".ico": "image/x-icon",
    ".jpg": "image/jpeg",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".txt": "text/plain; charset=utf-8",
    ".webp": "image/webp",
    ".woff2": "font/woff2",
}


class ServerError(Exception):
    """서버를 열지 못했다."""


class StockServer:
    def __init__(self, relay: Relay, port: int = DEFAULT_PORT, site_dir: Path = SITE_DIR) -> None:
        if not site_dir.is_dir():
            raise ValueError(f"화면 파일 폴더가 없습니다: {site_dir}")
        self._relay = relay
        self._port = port
        self._site = site_dir.resolve()
        self.port: int | None = None
        """실제로 연 포트. 열기 전에는 None이다."""

    async def run(self, stop: asyncio.Event) -> None:
        """stop이 켜질 때까지 떠 있는다."""
        try:
            server = await serve(
                self._stream,
                HOST,
                self._port,
                process_request=self._respond,
                server_header=None,
                compression=None,
                # 과거 봉은 한 번에 하나씩 조회해 오래 걸릴 수 있다. 그동안 연결을 끊지 않는다.
                open_timeout=CANDLE_TIMEOUT + 20,
                close_timeout=SHUTDOWN_SECONDS,
                max_size=1024,
                logger=http_log,
            )
        except OSError as error:
            raise ServerError(f"{HOST}:{self._port}을 열지 못함: {error}") from error
        self.port = server.sockets[0].getsockname()[1]
        log.info("브라우저에서 http://%s:%d/stock/ 을 여세요. 끝내려면 Ctrl+C를 누르세요.", HOST, self.port)
        relaying = asyncio.create_task(self._relay.run())
        stopping = asyncio.create_task(stop.wait())
        try:
            await asyncio.wait({relaying, stopping}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            relaying.cancel()
            stopping.cancel()
            results = await asyncio.gather(relaying, stopping, return_exceptions=True)
            await _close(server)
        for result in results:
            if isinstance(result, Exception):
                raise result

    # 시세 WebSocket

    async def _stream(self, ws: ServerConnection) -> None:
        subscriber = self._relay.join()
        sending = asyncio.create_task(_send(ws, subscriber))
        try:
            async for _ in ws:  # 브라우저가 보내는 것은 쓰지 않지만, 읽어야 끊긴 것을 안다
                pass
        except ConnectionClosed:
            pass
        finally:
            self._relay.leave(subscriber)
            sending.cancel()
            await asyncio.gather(sending, return_exceptions=True)

    # 일반 요청

    async def _respond(self, connection: ServerConnection, request: Request) -> Response | None:
        """응답을 돌려주면 일반 요청으로 끝나고, None이면 WebSocket을 연다."""
        if not _is_allowed(request.headers, connection.local_address[1]):
            return _error(HTTPStatus.FORBIDDEN, "허용하지 않은 주소에서 온 요청입니다")
        if request.method != "GET":
            return _error(HTTPStatus.METHOD_NOT_ALLOWED, "GET만 받습니다")
        raw_path, _, query = request.path.partition("?")
        path = unquote(raw_path)
        if path == API + "stream":
            return None
        if path == API + "config":
            return _json(HTTPStatus.OK, {"symbols": self._relay.listing()})
        if path == API + "candles":
            return await self._candles(query)
        if path.startswith("/api/"):
            return _error(HTTPStatus.NOT_FOUND, "없는 주소입니다")
        return await asyncio.to_thread(self._file, path)

    async def _candles(self, query: str) -> Response:
        pairs = parse_qsl(query)
        params = dict(pairs)
        symbol, interval = params.get("symbol", ""), params.get("interval", "")
        if len(pairs) != len(params) or symbol not in self._relay.symbols:
            return _error(HTTPStatus.BAD_REQUEST, "설정에 없는 종목입니다")
        if interval not in INTERVALS:
            return _error(HTTPStatus.BAD_REQUEST, f"봉 주기는 {', '.join(INTERVALS)} 중 하나여야 합니다")
        try:
            return _json(HTTPStatus.OK, {"candles": await self._relay.candles(symbol, interval)})
        except CandleRefusedError as error:
            return _error(HTTPStatus.BAD_GATEWAY, f"moomoo가 과거 봉 조회를 거부했습니다: {error}")
        except CandleError as error:
            return _error(HTTPStatus.SERVICE_UNAVAILABLE, f"moomoo에서 과거 봉을 받지 못했습니다: {error}")

    def _file(self, path: str) -> Response:
        try:
            # 심볼릭 링크와 ..을 모두 푼 진짜 위치가 site/ 안이어야 한다.
            target = (self._site / path.lstrip("/")).resolve()
            if "\\" not in path and target.is_relative_to(self._site):
                relative = quote(target.relative_to(self._site).as_posix())
                if target.is_dir() and not path.endswith("/"):
                    # 화면이 상대 경로로 파일을 찾으므로 폴더 주소는 /로 끝나야 한다.
                    return _response(HTTPStatus.FOUND, b"", CONTENT_TYPES[".txt"], Location=f"/{relative}/")
                if target.is_dir():
                    target = (target / "index.html").resolve()
                elif path.endswith("/"):
                    return _error(HTTPStatus.NOT_FOUND, "없는 파일입니다")
                if target.is_relative_to(self._site) and target.is_file():
                    content_type = CONTENT_TYPES.get(target.suffix.lower(), "application/octet-stream")
                    return _response(HTTPStatus.OK, target.read_bytes(), content_type)
        except OSError, ValueError:
            pass  # 읽을 수 없거나 경로로 쓸 수 없는 글자가 들어 있다
        return _error(HTTPStatus.NOT_FOUND, "없는 파일입니다")


async def _send(ws: ServerConnection, subscriber: Subscriber) -> None:
    try:
        while True:
            text = await subscriber.next()
            async with asyncio.timeout(SEND_TIMEOUT):
                await ws.send(text)
    except ConnectionClosed:
        pass
    except TimeoutError:
        log.warning("시세를 받지 않는 브라우저의 연결을 끊음")
        ws.transport.abort()


async def _close(server: Server) -> None:
    server.close()
    try:
        async with asyncio.timeout(SHUTDOWN_SECONDS):
            await server.wait_closed()
    except TimeoutError:
        # 브라우저가 미리 열어 두기만 한 연결이나 멈춘 브라우저 때문에 끝나지 않는 일을 막는다.
        server.server.abort_clients()
        await server.wait_closed()


def _is_allowed(headers: Headers, port: int) -> bool:
    """이 서버의 주소로 온 요청인지, 다른 출처의 웹페이지가 보낸 요청은 아닌지 확인한다."""
    names = {f"127.0.0.1:{port}", f"localhost:{port}"}
    if port == 80:  # 기본 포트는 주소에서 생략된다
        names |= {"127.0.0.1", "localhost"}
    hosts = [host.lower() for host in headers.get_all("Host")]
    origins = [origin.lower() for origin in headers.get_all("Origin")]
    if len(hosts) != 1 or hosts[0] not in names:
        return False
    return all(origin.removeprefix("http://") in names and "://" in origin for origin in origins)


def _response(status: HTTPStatus, body: bytes, content_type: str, **headers: str) -> Response:
    fields = {
        "Content-Type": content_type,
        "Content-Length": str(len(body)),
        "Cache-Control": "no-store",
        "Connection": "close",
        "X-Content-Type-Options": "nosniff",
        "Cross-Origin-Resource-Policy": "same-origin",
        **headers,
    }
    return Response(status.value, status.phrase, Headers(fields), body)


def _json(status: HTTPStatus, content: object) -> Response:
    return _response(status, orjson.dumps(content), CONTENT_TYPES[".json"])


def _error(status: HTTPStatus, message: str) -> Response:
    return _json(status, {"error": message})
