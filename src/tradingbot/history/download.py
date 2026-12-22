"""과거 파일 저장소에서 월별 zip을 받아 체크섬을 확인하고 저장한다."""

import hashlib
import logging
import os
import time
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import urlopen
from xml.etree import ElementTree

from tradingbot.history.archive import Kind, file_month, folder, month_start_ms
from tradingbot.history.config import HistoryConfig

logger = logging.getLogger(__name__)

ARCHIVE_ROOT = "data/futures/um/monthly/"
PROGRESS_EVERY = 500


class DownloadError(Exception):
    pass


@dataclass(frozen=True)
class Failure:
    target: str
    reason: str


@dataclass
class Report:
    downloaded: int = 0
    existing: int = 0
    sealed: int = 0
    failures: list[Failure] = field(default_factory=list)


@dataclass(frozen=True)
class _Folder:
    kind: Kind
    symbol: str

    @property
    def path(self) -> str:
        return folder(self.kind, self.symbol)


def download_history(config: HistoryConfig, symbols: Iterable[str] = ()) -> Report:
    """일봉은 USDT 종목 전체를, 1시간봉과 펀딩비는 `symbols`만 받는다. 실패는 모아서 돌려준다."""
    report = Report()
    folders = [_Folder(kind, symbol) for symbol in symbols for kind in (Kind.HOURLY, Kind.FUNDING)]
    logger.info("종목 목록을 읽습니다")
    try:
        daily = _list_symbols(config)
        logger.info("USDT 종목 %d개를 찾았습니다", len(daily))
        folders += [_Folder(Kind.DAILY, symbol) for symbol in daily]
    except DownloadError as error:
        report.failures.append(Failure("종목 목록", str(error)))

    executor = ThreadPoolExecutor(config.max_connections)
    try:
        paths: list[str] = []
        for listed in _progress(
            "파일 목록", executor.map(lambda at: _plan(config, at), folders), len(folders)
        ):
            if isinstance(listed, Failure):
                report.failures.append(listed)
                continue
            report.sealed += listed.sealed
            report.existing += listed.existing
            paths += listed.missing
        logger.info(
            "새로 받을 파일 %d개, 이미 받은 파일 %d개, 봉인 기간이라 받지 않는 파일 %d개",
            len(paths),
            report.existing,
            report.sealed,
        )
        for failure in _progress("파일", executor.map(lambda path: _save(config, path), paths), len(paths)):
            if failure is None:
                report.downloaded += 1
            else:
                report.failures.append(failure)
    finally:
        # 중간에 멈추면 줄 서 있는 수만 개를 마저 받지 않고 끝낸다.
        executor.shutdown(cancel_futures=True)
    return report


@dataclass(frozen=True)
class _Plan:
    missing: list[str]
    existing: int
    sealed: int


def _plan(config: HistoryConfig, at: _Folder) -> _Plan | Failure:
    """폴더 하나의 목록을 읽고 새로 받을 파일을 고른다."""
    prefix = ARCHIVE_ROOT + at.path
    try:
        names = [key.removeprefix(prefix) for key in _list(config, prefix)]
    except DownloadError as error:
        return Failure(f"{at.path} 목록", str(error))
    missing: list[str] = []
    existing = sealed = 0
    for name in names:
        month = file_month(at.kind, at.symbol, name)
        if month is None:
            if not name.endswith(".CHECKSUM"):
                logger.warning("이름을 알아볼 수 없어 건너뜁니다: %s%s", at.path, name)
        elif config.is_sealed(month_start_ms(month)):
            sealed += 1
        elif (config.history_dir / at.path / name).exists():
            existing += 1
        else:
            missing.append(at.path + name)
    if not (missing or existing or sealed):
        if at.kind is not Kind.DAILY:  # 직접 지정한 종목이므로 오타일 수 있다
            return Failure(f"{at.path} 목록", "저장소에 이 종목의 파일이 없음")
        logger.warning("일봉 파일이 없는 종목입니다: %s", at.symbol)
    return _Plan(missing, existing, sealed)


def _save(config: HistoryConfig, path: str) -> Failure | None:
    try:
        url = f"{config.file_url.rstrip('/')}/{quote(ARCHIVE_ROOT + path)}"
        try:
            checksum = _fetch(config, url + ".CHECKSUM")
        except DownloadError as error:
            raise DownloadError(f"체크섬 파일을 받지 못함: {error}") from error
        content = _fetch(config, url)
        # 내용은 "해시  파일 이름"이다.
        expected = checksum.split(maxsplit=1)[:1]
        if expected != [hashlib.sha256(content).hexdigest().encode()]:
            raise DownloadError("체크섬이 다름")
        _write(config.history_dir / path, content)
    except DownloadError as error:
        return Failure(path, str(error))
    except OSError as error:
        return Failure(path, f"디스크에 저장하지 못함: {error}")
    return None


def _write(path: Path, content: bytes) -> None:
    """최종 이름의 파일은 항상 온전하도록, 임시 파일에 다 쓴 뒤 이름을 바꾼다."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # 두 번 겹쳐 실행해도 서로의 임시 파일을 건드리지 않도록 프로세스 번호를 붙인다.
    temporary = path.with_name(f"{path.name}.{os.getpid()}.part")
    try:
        with temporary.open("wb") as file:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _list_symbols(config: HistoryConfig) -> list[str]:
    prefix = f"{ARCHIVE_ROOT}klines/"
    names = [entry.removeprefix(prefix).removesuffix("/") for entry in _list(config, prefix)]
    symbols = [name for name in names if name.endswith("USDT")]
    if not symbols:
        raise DownloadError("USDT 종목이 하나도 없음")
    return symbols


def _list(config: HistoryConfig, prefix: str) -> list[str]:
    """`prefix` 바로 아래의 폴더와 파일을 마지막 쪽까지 읽는다. 폴더는 `/`로 끝난다."""
    entries: list[str] = []
    marker = ""
    while True:
        query = {"delimiter": "/", "prefix": prefix} | ({"marker": marker} if marker else {})
        body = _fetch(config, f"{config.list_url}?{urlencode(query)}")
        try:
            page = ElementTree.fromstring(body)
        except ElementTree.ParseError as error:
            raise DownloadError("목록 응답이 올바른 XML이 아님") from error
        found = [
            element.text or ""
            for path in ("{*}CommonPrefixes/{*}Prefix", "{*}Contents/{*}Key")
            for element in page.findall(path)
        ]
        entries += found
        match page.findtext("{*}IsTruncated"):
            case "false":
                return entries
            case "true":
                following = page.findtext("{*}NextMarker") or max(found, default="")
                if following <= marker:
                    raise DownloadError("목록의 다음 쪽으로 넘어갈 수 없음")
                marker = following
            case _:
                raise DownloadError("목록 응답의 형식이 예상과 다름")


def _fetch(config: HistoryConfig, url: str) -> bytes:
    reason = ""
    for attempt in range(config.max_attempts):
        if attempt:
            time.sleep(config.retry_seconds * 2 ** (attempt - 1))
        try:
            with urlopen(url, timeout=config.timeout_seconds) as response:
                body: bytes = response.read()
                return body
        except HTTPError as error:
            error.close()
            reason = f"HTTP {error.code}"
            if error.code != 429 and error.code < 500:
                raise DownloadError(reason) from error
        except (OSError, HTTPException) as error:
            cause = error.reason if isinstance(error, URLError) else error
            reason = "시간 초과" if isinstance(cause, TimeoutError) else f"연결 실패({cause})"
    raise DownloadError(f"{reason}, {config.max_attempts}번 시도함")


def _progress[T](label: str, results: Iterator[T], total: int) -> Iterator[T]:
    for done, result in enumerate(results, start=1):
        if done % PROGRESS_EVERY == 0 or done == total:
            logger.info("%s %d/%d", label, done, total)
        yield result
