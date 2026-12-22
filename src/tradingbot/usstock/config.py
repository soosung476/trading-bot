"""미국주식 시세 기록기와 중계 서버의 설정."""

import re
from pathlib import Path
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from tradingbot.collector.config import CollectorConfig

SYMBOL = re.compile(r"US\.[A-Z0-9]+([.-][A-Z0-9]+)*")
KEY_DIR = Path("~/.config/moomoo")


class RecorderConfig(BaseModel):
    # 키를 설정 파일에 잘못 적어도 검사 오류에 그 값이 찍히지 않게 입력값을 숨긴다.
    model_config = ConfigDict(
        extra="forbid", frozen=True, hide_input_in_errors=True, validate_default=True, allow_inf_nan=False
    )

    symbols: tuple[str, ...] = Field(min_length=1, max_length=50)
    """구독 한도는 100개이고, 한 종목이 기록기에서 2개, 중계 서버에서 10개를 쓴다."""

    data_dir: Path = Path("data/usstock")
    ws_url: str = "wss://webapi-quote.moomoo.com/ws"
    """TLS 인증서를 검증할 서버 이름도 이 주소에서 정해진다."""

    connect_host: str | None = Field(default=None, min_length=1)
    connect_port: int | None = Field(default=None, ge=1, le=65535)
    """SSH 터널처럼 다른 곳을 거칠 때 실제로 연결할 호스트와 포트. 비우면 ws_url의 것을 쓴다."""

    rest_url: str = "https://webapi.moomoo.com"
    """조회 API의 주소. 중계 서버만 쓴다. TLS 인증서를 검증할 서버 이름도 여기서 정해진다."""

    rest_connect_host: str | None = Field(default=None, min_length=1)
    rest_connect_port: int | None = Field(default=None, ge=1, le=65535)
    """조회 API에 실제로 연결할 호스트와 포트. 비우면 rest_url의 것을 쓴다."""

    app_key_path: Path = KEY_DIR / "api.env"
    private_key_path: Path = KEY_DIR / "private.pem"

    refresh_seconds: float = Field(default=300, gt=0, lt=600)
    """인증 갱신 주기. 10분 동안 갱신이 없으면 서버가 연결을 끊는다."""

    flush_seconds: float = Field(default=5, gt=0)
    """디스크에 내려쓰는 간격. 갑자기 죽으면 최대 이만큼을 잃는다."""

    min_free_gb: float = Field(default=3, ge=0)
    """디스크 여유가 이보다 적으면 같은 서버의 다른 프로그램이 멈추지 않도록 기록을 끝낸다."""

    zstd_level: int = Field(default=8, ge=1, le=19)

    @field_validator("symbols")
    @classmethod
    def _check_symbols(cls, symbols: tuple[str, ...]) -> tuple[str, ...]:
        upper = tuple(symbol.upper() for symbol in symbols)
        if len(set(upper)) != len(upper):
            raise ValueError("같은 종목이 두 번 들어 있습니다")
        if not all(SYMBOL.fullmatch(symbol) for symbol in upper):
            raise ValueError("미국 종목은 US.AAPL처럼 적어야 합니다")
        return upper

    @field_validator("ws_url")
    @classmethod
    def _check_url(cls, url: str) -> str:
        if not _is_safe(url, "wss", "ws"):
            raise ValueError("wss:// 주소여야 합니다(ws://는 이 컴퓨터에서 시험할 때만 됩니다)")
        return url

    @field_validator("rest_url")
    @classmethod
    def _check_rest_url(cls, url: str) -> str:
        if not _is_safe(url, "https", "http"):
            raise ValueError("https:// 주소여야 합니다(http://는 이 컴퓨터에서 시험할 때만 됩니다)")
        parts = urlsplit(url)
        # 경로는 요청마다 붙이고 서명에도 들어가므로 여기에는 서버만 적는다.
        if parts.path not in ("", "/") or parts.query or parts.fragment or "@" in parts.netloc:
            raise ValueError("서버 이름과 포트까지만 적어야 합니다")
        return url

    @field_validator("data_dir")
    @classmethod
    def _keep_apart(cls, path: Path) -> Path:
        """바이낸스 수집기가 쓰는 폴더와 섞이지 않게 한다."""
        collector: Path = CollectorConfig.model_fields["data_dir"].default
        taken = [(collector / name).resolve() for name in ("raw", "gaps", "status")]
        own = [(path / name).resolve() for name in ("raw", "gaps")]
        if any(a.is_relative_to(b) or b.is_relative_to(a) for a in own for b in taken):
            raise ValueError("바이낸스 수집 데이터와 겹치는 폴더입니다")
        return path

    @field_validator("app_key_path", "private_key_path")
    @classmethod
    def _expand_home(cls, path: Path) -> Path:
        return path.expanduser()


def _is_safe(url: str, secure: str, plain: str) -> bool:
    """암호화된 주소인지 본다. 암호화하지 않은 주소는 이 컴퓨터일 때만 괜찮다."""
    parts = urlsplit(url)
    local = parts.scheme == plain and parts.hostname in ("127.0.0.1", "::1", "localhost")
    return bool(parts.hostname) and (parts.scheme == secure or local)


def load_config(path: Path) -> RecorderConfig:
    try:
        content = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError:
        # 원래 오류에는 파일 내용이 섞인다. 키 파일을 잘못 지정했을 때 드러나지 않게 버린다.
        raise ValueError(f"YAML로 읽을 수 없습니다: {path}") from None
    return RecorderConfig.model_validate(content)
