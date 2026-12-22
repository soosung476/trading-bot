"""과거 파일 저장소의 폴더 구조와 파일 이름. 디스크에도 같은 구조로 저장한다."""

import re
from datetime import UTC, date, datetime
from enum import Enum


class Kind(Enum):
    """값은 파일 이름에 들어가는 표기다."""

    DAILY = "1d"
    HOURLY = "1h"
    FUNDING = "fundingRate"


def folder(kind: Kind, symbol: str) -> str:
    if kind is Kind.FUNDING:
        return f"fundingRate/{symbol}/"
    return f"klines/{symbol}/{kind.value}/"


def file_month(kind: Kind, symbol: str, name: str) -> date | None:
    """월별 zip 파일 이름에서 그 달의 1일을 얻는다. 다른 파일이면 None."""
    pattern = rf"{re.escape(symbol)}-{kind.value}-(20[0-9]{{2}})-(0[1-9]|1[0-2])\.zip"
    found = re.fullmatch(pattern, name)
    return date(int(found[1]), int(found[2]), 1) if found else None


def month_start_ms(month: date) -> int:
    return int(datetime(month.year, month.month, 1, tzinfo=UTC).timestamp()) * 1000


def month_of(time_ms: int) -> date:
    return datetime.fromtimestamp(time_ms // 1000, UTC).date().replace(day=1)
