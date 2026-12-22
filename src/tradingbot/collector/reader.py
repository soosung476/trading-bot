"""수집 파일 읽기."""

from collections.abc import Iterator
from compression import zstd
from pathlib import Path
from typing import Any

import orjson


def read_raw(path: Path) -> Iterator[tuple[int, dict[str, Any]]]:
    """(수신 시각 ms, 메시지)를 차례로 돌려준다.

    수집기가 갑자기 죽으면 마지막 파일의 끝이 잘린다. 그때는 온전한 줄까지만 읽는다.
    """
    with zstd.open(path, "rb") as file:
        while True:
            try:
                line = file.readline()
            except EOFError:
                return
            if not line.endswith(b"\n"):
                return
            recv_ms, raw = line.split(b"\t", 1)
            yield int(recv_ms), orjson.loads(raw)
