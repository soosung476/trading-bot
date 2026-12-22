"""수집기 설정."""

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator


class CollectorConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    symbols: tuple[str, ...] = Field(min_length=1)
    data_dir: Path = Path("data")
    ws_host: str = "wss://fstream.binance.com"

    connection_hours: float = Field(default=23, gt=0, lt=24)
    """바이낸스는 24시간이 지난 연결을 끊으므로 그 전에 스스로 교대한다."""

    flush_seconds: float = Field(default=5, gt=0)
    """디스크에 내려쓰는 간격. 갑자기 죽으면 최대 이만큼을 잃는다."""

    min_free_gb: float = Field(default=3, ge=0)
    """디스크 여유가 이보다 적으면 서버 전체가 멈추지 않도록 기록을 중단한다."""

    zstd_level: int = Field(default=8, ge=1, le=19)
    """10으로 올리면 용량은 거의 같은데 압축용 메모리가 80MB에서 305MB로 늘어난다(스트림 15개 기준)."""

    @field_validator("symbols")
    @classmethod
    def _normalize(cls, symbols: tuple[str, ...]) -> tuple[str, ...]:
        upper = tuple(symbol.upper() for symbol in symbols)
        if len(set(upper)) != len(upper):
            raise ValueError("같은 종목이 두 번 들어 있습니다")
        return upper


def load_config(path: Path) -> CollectorConfig:
    return CollectorConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
