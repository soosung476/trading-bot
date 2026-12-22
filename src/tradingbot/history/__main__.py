"""과거 데이터 다운로더 실행: python -m tradingbot.history"""

import argparse
import logging
import sys
from pathlib import Path

from tradingbot.history.config import ConfigError, load_config
from tradingbot.history.download import download_history

logger = logging.getLogger(__name__)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="바이낸스 선물 과거 데이터 다운로더. 일봉은 USDT 종목 전체를 받는다."
    )
    parser.add_argument("--config", type=Path, default=Path("config/history.yaml"))
    parser.add_argument(
        "--symbols", nargs="+", default=[], metavar="종목", help="1시간봉과 펀딩비도 받을 종목(예: BTCUSDT)"
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    symbols = list(dict.fromkeys(symbol.upper() for symbol in args.symbols))
    if wrong := [symbol for symbol in symbols if not symbol.endswith("USDT")]:
        parser.error(f"USDT로 끝나는 종목만 받을 수 있습니다: {', '.join(wrong)}")
    try:
        config = load_config(args.config)
    except ConfigError as error:
        logger.error("%s", error)
        return 2
    try:
        report = download_history(config, symbols)
    except KeyboardInterrupt:
        logger.error("중단했습니다. 다시 실행하면 이어서 받습니다")
        return 130

    logger.info("새로 받음 %d개, 이미 있음 %d개", report.downloaded, report.existing)
    if not report.failures:
        return 0
    logger.error("실패 %d건. 다시 실행하면 실패한 것만 받습니다", len(report.failures))
    for failure in report.failures:
        logger.error("실패: %s (%s)", failure.target, failure.reason)
    return 1


if __name__ == "__main__":
    sys.exit(main())
