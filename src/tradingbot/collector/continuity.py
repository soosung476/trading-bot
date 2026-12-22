"""스트림의 일련번호로 중복과 누락을 가려낸다."""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any

from tradingbot.collector.streams import Stream

MARK_PRICE_TOLERANCE_MS = 3_000


class Verdict(Enum):
    NEW = "new"
    DUPLICATE = "duplicate"
    GAP = "gap"


@dataclass(frozen=True)
class Check:
    verdict: Verdict
    previous: int | None
    current: int


class Continuity:
    def __init__(self, last: Mapping[str, int] | None = None) -> None:
        self._last = dict(last or {})

    def check(self, stream: Stream, data: Mapping[str, Any]) -> Check:
        follows, current = _span(stream.kind.name, data)
        previous = self._last.get(stream.name)
        if previous is not None and current <= previous:
            return Check(Verdict.DUPLICATE, previous, current)
        self._last[stream.name] = current
        missed = previous is not None and follows is not None and follows > previous
        return Check(Verdict.GAP if missed else Verdict.NEW, previous, current)


def _span(kind: str, data: Mapping[str, Any]) -> tuple[int | None, int]:
    """(이 메시지 직전에 받았어야 할 번호, 이 메시지의 번호)."""
    match kind:
        case "depth20":
            return int(data["pu"]), int(data["u"])
        case "aggTrade":
            return int(data["a"]) - 1, int(data["a"])
        case "markPrice":  # 번호가 없고 1초마다 오므로 시각으로 대신한다
            return int(data["E"]) - MARK_PRICE_TOLERANCE_MS, int(data["E"])
        case _:
            return None, int(data["E"])
