from datetime import date
from pathlib import Path

import pytest

from tradingbot.history.config import ConfigError, load_config

HOLDOUT_MS = 1_782_864_000_000  # 2026-07-01 00:00:00 UTC


def load(tmp_path, text):
    path = tmp_path / "history.yaml"
    path.write_text(text, encoding="utf-8")
    return load_config(path)


def test_shipped_config():
    config = load_config(Path(__file__).parents[1] / "config/history.yaml")

    assert config.holdout_start == date(2026, 7, 1)
    assert config.holdout_start_ms == HOLDOUT_MS
    assert config.data_dir == Path("data")
    assert not config.is_sealed(HOLDOUT_MS - 1)
    assert config.is_sealed(HOLDOUT_MS)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "holdout_start: 필수 항목이 없습니다"),
        ("data_dir: data", "holdout_start: 필수 항목이 없습니다"),
        ("holdout_start:", "holdout_start: 값이 올바르지 않습니다"),
        ("holdout_start: 2026-07-02", "매월 1일이어야 합니다"),
        ("holdout_start: 2026-06-30", "매월 1일이어야 합니다"),
        ("holdout_start: 2026-07-01\nholdout_end: 2027-01-01", "holdout_end: 모르는 항목입니다"),
        ("holdout_start: [", "올바른 YAML이 아닙니다"),
    ],
)
def test_invalid_config_is_rejected(tmp_path, text, message):
    with pytest.raises(ConfigError, match=message):
        load(tmp_path, text)


@pytest.mark.parametrize("day", ["2026-06-31", "2026-13-01"])
def test_date_not_in_the_calendar_names_the_file(tmp_path, day):
    with pytest.raises(ConfigError, match=r"달력에 없는 날짜.*history\.yaml"):
        load(tmp_path, f"holdout_start: {day}")
    with pytest.raises(ConfigError, match="holdout_start: 값이 올바르지 않습니다"):
        load(tmp_path, f"holdout_start: '{day}'")


@pytest.mark.parametrize("text", ["2026-07-01", "'2026-07-01'", '"2026-07-01"'])
def test_holdout_start_is_read_with_or_without_quotes(tmp_path, text):
    assert load(tmp_path, f"holdout_start: {text}").holdout_start == date(2026, 7, 1)


@pytest.mark.parametrize(
    "text",
    [
        "2026-07-01 00:00:00",
        "2026-07-01 00:00:00+09:00",
        "2026-07-01T00:00:00Z",
        "'2026-07-01 00:00:00'",
        "'2026-07-01T00:00:00+09:00'",
        "'2026-07-01T00:00:00Z'",
        "1782864000",
        "'1782864000'",
    ],
)
def test_holdout_start_with_a_time_is_rejected(tmp_path, text):
    with pytest.raises(ConfigError, match="holdout_start: 시각이나 시간대 없이 날짜만"):
        load(tmp_path, f"holdout_start: {text}")


def test_config_that_is_not_utf8_is_reported(tmp_path):
    path = tmp_path / "history.yaml"
    path.write_bytes("holdout_start: 2026-07-01  # 봉인".encode("cp949"))

    with pytest.raises(ConfigError, match="UTF-8이 아닙니다"):
        load_config(path)


def test_missing_config_file_is_reported(tmp_path):
    with pytest.raises(ConfigError, match="설정 파일을 읽을 수 없습니다"):
        load_config(tmp_path / "none.yaml")
