"""수집할 바이낸스 선물 스트림과 연결 주소."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class StreamKind:
    name: str
    route: str
    suffix: str
    max_silence: float | None
    """이 시간(초) 넘게 메시지가 없으면 고장으로 본다. None이면 원래 드문드문 오는 스트림이다."""


DEPTH = StreamKind("depth20", "public", "depth20@100ms", 10)
AGG_TRADE = StreamKind("aggTrade", "market", "aggTrade", 120)
MARK_PRICE = StreamKind("markPrice", "market", "markPrice@1s", 10)
FORCE_ORDER = StreamKind("forceOrder", "market", "forceOrder", None)

KINDS = (DEPTH, AGG_TRADE, MARK_PRICE, FORCE_ORDER)


@dataclass(frozen=True)
class Stream:
    symbol: str
    kind: StreamKind

    @property
    def name(self) -> str:
        return f"{self.symbol.lower()}@{self.kind.suffix}"


def build_routes(symbols: Sequence[str], kinds: Iterable[StreamKind] = KINDS) -> dict[str, list[Stream]]:
    """스트림을 접속 경로별로 묶는다.

    경로가 틀리면 바이낸스는 오류를 내지 않고 그 스트림의 데이터만 보내지 않는다.
    """
    routes: dict[str, list[Stream]] = {}
    for kind in kinds:
        routes.setdefault(kind.route, []).extend(Stream(symbol, kind) for symbol in symbols)
    return routes


def stream_url(host: str, route: str, streams: Iterable[Stream]) -> str:
    return f"{host}/{route}/stream?streams=" + "/".join(stream.name for stream in streams)
