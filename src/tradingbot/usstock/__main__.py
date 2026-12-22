"""미국주식 시세 기록기와 중계 서버 실행: python -m tradingbot.usstock record|serve|report"""

import argparse
import asyncio
import logging
import math
import signal
import sys
from pathlib import Path
from typing import Protocol

from tradingbot.usstock.auth import CredentialError, load_credentials
from tradingbot.usstock.config import load_config
from tradingbot.usstock.recorder import Recorder, RecorderError
from tradingbot.usstock.relay import Relay
from tradingbot.usstock.server import DEFAULT_PORT, ServerError, StockServer

log = logging.getLogger(__name__)


class Service(Protocol):
    async def run(self, stop: asyncio.Event) -> None: ...


async def run(service: Service, duration: float | None = None) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, stop.set)
    if duration is not None:
        loop.call_later(duration, stop.set)
    await service.run(stop)


def record(config_path: Path, duration: float | None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        config = load_config(config_path)
        credentials = load_credentials(config.app_key_path, config.private_key_path)
    except (OSError, ValueError, CredentialError) as error:
        log.error("시작하지 못함: %s", error)
        return 1
    try:
        asyncio.run(run(Recorder(config, credentials), duration))
    except RecorderError as error:
        log.error("기록을 끝냄: %s", error)
        return 1
    return 0


def serve(config_path: Path, port: int) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        config = load_config(config_path)
        credentials = load_credentials(config.app_key_path, config.private_key_path)
        server = StockServer(Relay(config, credentials), port)
    except (OSError, ValueError, CredentialError) as error:
        log.error("시작하지 못함: %s", error)
        return 1
    try:
        asyncio.run(run(server))
    except ServerError as error:
        log.error("시작하지 못함: %s", error)
        return 1
    return 0


def _seconds(text: str) -> float:
    value = float(text)
    if not (math.isfinite(value) and value > 0):
        raise argparse.ArgumentTypeError("0보다 큰 초여야 합니다")
    return value


def _port(text: str) -> int:
    value = int(text)
    if not 1 <= value <= 65535:
        raise argparse.ArgumentTypeError("1에서 65535 사이여야 합니다")
    return value


def main(argv: list[str]) -> int:
    if argv[:1] == ["report"]:
        from tradingbot.usstock.report import main as report

        return report(argv[1:])

    parser = argparse.ArgumentParser(
        prog="python -m tradingbot.usstock", description="미국주식 시세 기록기와 중계 서버"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    recording = commands.add_parser("record", help="실시간 호가와 체결을 기록한다")
    recording.add_argument("--config", type=Path, default=Path("config/usstock.yaml"))
    recording.add_argument("--duration", type=_seconds, help="지정한 초만큼만 기록한다")
    serving = commands.add_parser("serve", help="이 컴퓨터의 브라우저에 실시간 시세를 보여 준다")
    serving.add_argument("--config", type=Path, default=Path("config/usstock.yaml"))
    serving.add_argument("--port", type=_port, default=DEFAULT_PORT, help=f"열 포트(기본 {DEFAULT_PORT})")
    commands.add_parser("report", help="기록한 데이터 폴더로 시세 품질을 잰다")
    args = parser.parse_args(argv)
    if args.command == "serve":
        return serve(args.config, args.port)
    return record(args.config, args.duration)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
