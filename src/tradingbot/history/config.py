"""과거 데이터 설정."""

import re
from datetime import date, datetime
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from pydantic_core import ErrorDetails

from tradingbot.history.archive import month_start_ms


class ConfigError(ValueError):
    pass


class HistoryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    holdout_start: date
    """봉인 시작일(UTC). 기본값을 두면 빠뜨렸을 때 평가용 기간이 조용히 열릴 수 있어 필수로 받는다."""

    data_dir: Path = Path("data")

    list_url: str = Field(
        default="https://s3-ap-northeast-1.amazonaws.com/data.binance.vision", pattern=r"^https?://"
    )
    file_url: str = Field(default="https://data.binance.vision", pattern=r"^https?://")

    max_connections: int = Field(default=16, ge=1, le=64)
    """동시에 보내는 요청 수의 상한."""

    timeout_seconds: float = Field(default=30, gt=0)

    max_attempts: int = Field(default=5, ge=1)
    """요청 하나를 처음을 포함해 시도하는 횟수."""

    retry_seconds: float = Field(default=1, ge=0)
    """첫 재시도까지의 간격. 다시 실패할 때마다 두 배로 늘린다."""

    @field_validator("holdout_start", mode="before")
    @classmethod
    def _date_only(cls, value: object) -> object:
        # pydantic은 자정인 시각을 시간대를 버리고 날짜로 바꿔, 봉인이 적은 시각과 다르게 걸릴 수 있다.
        # 숫자도 유닉스 시각으로 받아들이므로 함께 막는다.
        if isinstance(value, datetime | int | float) or (
            isinstance(value, str) and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value)
        ):
            raise ValueError(f"시각이나 시간대 없이 날짜만 적어야 합니다(예: 2026-07-01): {value}")
        return value

    @field_validator("holdout_start")
    @classmethod
    def _first_day(cls, day: date) -> date:
        if day.day != 1:
            raise ValueError("봉인 시작일은 월별 파일과 경계가 맞도록 매월 1일이어야 합니다")
        return day

    @property
    def history_dir(self) -> Path:
        """원본 zip을 두는 폴더. 저장과 읽기가 함께 쓴다."""
        return self.data_dir / "history"

    @property
    def holdout_start_ms(self) -> int:
        return month_start_ms(self.holdout_start)

    def is_sealed(self, time_ms: int) -> bool:
        """평가용으로 봉인한 시각인지. 다운로드와 읽기가 모두 이 함수로 판단한다."""
        return time_ms >= self.holdout_start_ms


def load_config(path: Path) -> HistoryConfig:
    try:
        return HistoryConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")) or {})
    except OSError as error:
        raise ConfigError(f"설정 파일을 읽을 수 없습니다: {path}") from error
    except UnicodeDecodeError as error:
        raise ConfigError(f"설정 파일이 UTF-8이 아닙니다: {path}") from error
    except yaml.YAMLError as error:
        raise ConfigError(f"설정 파일이 올바른 YAML이 아닙니다: {path}\n{error}") from error
    except ValidationError as error:
        problems = "\n".join(f"- {_explain(detail)}" for detail in error.errors())
        raise ConfigError(f"설정이 잘못되었습니다: {path}\n{problems}") from error
    except ValueError as error:
        # PyYAML은 따옴표 없는 2026-06-31처럼 달력에 없는 날짜에 YAMLError가 아닌 ValueError를 낸다.
        # 앞에서 잡는 오류 일부도 ValueError의 하위 클래스라 맨 뒤에 둔다.
        raise ConfigError(
            f"설정 파일에 읽을 수 없는 값이 있습니다. 달력에 없는 날짜인지 확인하세요: {path} ({error})"
        ) from error


def _explain(detail: ErrorDetails) -> str:
    name = ".".join(map(str, detail["loc"])) or "전체"
    match detail["type"]:
        case "missing":
            return f"{name}: 필수 항목이 없습니다"
        case "extra_forbidden":
            return f"{name}: 모르는 항목입니다"
        case "value_error":
            return f"{name}: {detail['ctx']['error']}"
        case _:
            return f"{name}: 값이 올바르지 않습니다({detail['input']!r})"
