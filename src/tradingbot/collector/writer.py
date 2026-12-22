"""받은 메시지를 스트림별, 시간별 zstd 파일로 남긴다.

한 줄은 `수신 시각(ms)<탭>원본 메시지`다. 원본을 그대로 두면 나중에 필요한 항목이 늘어도 다시 뽑을 수 있다.
"""

from compression import zstd
from datetime import UTC, datetime
from pathlib import Path

HOUR_MS = 3_600_000


class RawWriter:
    def __init__(self, root: Path, level: int = 8) -> None:
        self._root = root
        self._level = level
        self._files: dict[tuple[str, str], tuple[int, zstd.ZstdFile]] = {}

    def write(self, kind: str, symbol: str, recv_ms: int, raw: str) -> None:
        key = (kind, symbol)
        hour = recv_ms // HOUR_MS
        opened = self._files.get(key)
        if opened is None or opened[0] < hour:
            if opened is not None:
                opened[1].close()
            opened = (hour, self._create(kind, symbol, recv_ms))
            self._files[key] = opened
        opened[1].write(f"{recv_ms}\t{raw}\n".encode())

    def flush(self, now_ms: int) -> None:
        """지금까지 받은 내용을 내려쓰고, 지난 시간대의 파일은 닫는다."""
        for key, (hour, file) in list(self._files.items()):
            if hour < now_ms // HOUR_MS:
                file.close()
                del self._files[key]
            else:
                file.flush()

    def close(self) -> None:
        for _, file in self._files.values():
            file.close()
        self._files.clear()

    def _create(self, kind: str, symbol: str, recv_ms: int) -> zstd.ZstdFile:
        at = datetime.fromtimestamp(recv_ms // 1000, UTC)
        folder = self._root / kind / symbol / f"{at:%Y-%m-%d}"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{at:%H%M%S}{recv_ms % 1000:03d}.jsonl.zst"
        return zstd.ZstdFile(path, "xb", level=self._level)
