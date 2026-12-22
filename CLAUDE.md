# trading-bot

바이낸스 USDT 무기한 선물의 실제 시세로 모의 투자를 돌려, 실거래로 옮겨도 되는지 판단하는 봇이다. 팀 프로젝트이고 저장소는 공개되어 있다.

## 읽는 순서

1. [docs/STATUS.md](docs/STATUS.md): 어디까지 했고 다음이 무엇인지. 항상 여기서 시작한다.
2. `docs/phases/`: 맡은 단계의 문서 하나만 읽는다. 코드 위치, 결정한 이유, 확인한 값, 주의할 점이 있다.
3. [docs/SPEC.md](docs/SPEC.md): 전략, 위험 한도, 심사 기준이 필요할 때 해당 장만 읽는다. 다른 문서와 다르면 SPEC이 맞다.

코드 조사를 다른 에이전트에게 맡길 때는 프롬프트에 해당 단계 문서의 경로를 적는다.

## 찾는 곳

| 알고 싶은 것 | 문서 | 코드 |
|---|---|---|
| 시세 수집, 저장 형식, 누락 기록, 배포, 서버 점검 | [1-collector](docs/phases/1-collector.md) | `src/tradingbot/collector/` |
| 과거 데이터, 체결 시뮬레이터, 추세 백테스트 | [2-backtest](docs/phases/2-backtest.md) | 없음 |
| 모의 투자 엔진, 위험 관리, 대시보드, 알림 | [3-paper-trading](docs/phases/3-paper-trading.md) | 없음 |
| 스캘핑, decision 모델 | [4-scalping](docs/phases/4-scalping.md) | 없음 |
| LLM 국면 판단, 전략 제안 | [5-llm-regime](docs/phases/5-llm-regime.md) | 없음 |
| 실거래 심사, 규제 | [6-live-review](docs/phases/6-live-review.md) | 없음 |
| 실행 방법, 팀원의 서버 접속 | [README](README.md) | |
| 공개 진행 현황 페이지 | [README](README.md) | `site/`, `.github/workflows/pages.yml` |

## 검사

```sh
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run mypy
```

푸시하면 `.github/workflows/test.yml`이 같은 검사를 돌린다. 검사를 더하거나 빼면 두 곳을 함께 고친다.

## 지킬 것

- 서버 주소, SSH 키, 팀원 계정, API 키를 커밋하지 않는다. 바이낸스 추천인 링크도 넣지 않는다.
- 실제 주문을 내는 기능은 6단계 심사를 통과하고 사용자가 명시적으로 요청하기 전에는 만들지 않는다.
- 배포, 수집기 재시작, 서버 재부팅은 시세에 빈 구간을 만든다. 하기 전에 STATUS.md에서 진행 중인 시험을 확인한다.

## 작업을 끝낼 때

- STATUS.md의 상태와 다음 할 일을 고친다. 여러 세션이 함께 쓰므로 고치기 직전에 다시 읽는다. 60줄을 넘기지 않고, 끝난 일의 자세한 내용은 단계 문서로 옮긴다.
- 단계나 세부 작업의 상태가 바뀌면 공개 현황 페이지의 원본인 `site/progress.json`도 함께 고친다.
- 새로 알게 된 값, 결정한 이유, 주의할 점은 단계 문서에 적는다.
- 파일이나 함수의 이름과 위치가 바뀌면 단계 문서의 "어디를 보면 되나"를 함께 고친다.
