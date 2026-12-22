"""수집기 상태 점검. 문제가 있으면 이유를 출력하고 1로 끝난다(Docker healthcheck용)."""

import json
import sys
import time
from pathlib import Path
from typing import Any

MAX_STATUS_AGE = 30.0


def find_problems(status: dict[str, Any], now_ms: int) -> list[str]:
    age = (now_ms - status["updated_ms"]) / 1000
    if age > MAX_STATUS_AGE:
        return [f"수집기가 {age:.0f}초 동안 상태를 갱신하지 않음"]
    problems = []
    if status["disk_low"]:
        problems.append(f"디스크 여유가 {status['disk_free_gb']}GB뿐이라 기록을 중단함")
    for name, stream in status["streams"].items():
        if stream["max_silence"] is None:
            continue
        silence = (now_ms - stream["last_recv_ms"]) / 1000
        if silence > stream["max_silence"] * 2:
            problems.append(f"{name}에서 데이터가 오지 않음")
    return problems


def main() -> int:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("data/status/collector.json")
    try:
        status = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        print(f"상태 파일이 없음: {path}")
        return 1
    problems = find_problems(status, time.time_ns() // 1_000_000)
    print("\n".join(problems) or "정상")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
