"""시세 수집기 실행: python -m tradingbot.collector"""

import argparse
import asyncio
import logging
import signal
from pathlib import Path

from tradingbot.collector.config import CollectorConfig, load_config
from tradingbot.collector.service import Collector


async def run(config: CollectorConfig, duration: float | None) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, stop.set)
    if duration is not None:
        loop.call_later(duration, stop.set)
    await Collector(config).run(stop)


def main() -> None:
    parser = argparse.ArgumentParser(description="바이낸스 선물 시세 수집기")
    parser.add_argument("--config", type=Path, default=Path("config/collector.yaml"))
    parser.add_argument("--duration", type=float, help="지정한 초만큼만 실행한다(시험용)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(run(load_config(args.config), args.duration))


if __name__ == "__main__":
    main()
