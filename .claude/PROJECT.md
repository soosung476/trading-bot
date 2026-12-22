# 프로젝트 공통 규약

<!-- 메인 세션은 CLAUDE.md를 통해 이 파일을 읽고, 하위 에이전트(explorer, developer, reviewer, fixer)는 직접 읽는다.
     하위 에이전트는 CLAUDE.md를 받지 않으므로, 모두가 알아야 할 것은 여기에 적는다.
     하위 에이전트는 이 파일을 고치지 않고 바꿀 내용을 보고에만 적는다. -->

## 찾는 곳

맡은 일에 해당하는 단계 문서 하나를 먼저 읽는다. 코드 위치, 결정한 이유, 확인한 값, 주의할 점이 있다. 전략, 위험 한도, 심사 기준은 [SPEC](../docs/SPEC.md)에서 해당 장만 읽는다. 문서끼리 다르면 SPEC이 맞다.

| 알고 싶은 것 | 문서 | 코드 |
|---|---|---|
| 시세 수집, 저장 형식, 누락 기록, 배포, 서버 점검 | [1-collector](../docs/phases/1-collector.md) | `src/tradingbot/collector/` |
| 과거 데이터, 체결 시뮬레이터, 추세 백테스트 | [2-backtest](../docs/phases/2-backtest.md) | `src/tradingbot/history/` (과거 데이터까지) |
| 모의 투자 엔진, 위험 관리, 대시보드, 알림 | [3-paper-trading](../docs/phases/3-paper-trading.md) | 없음 |
| 스캘핑, decision 모델 | [4-scalping](../docs/phases/4-scalping.md) | 없음 |
| LLM 국면 판단, 전략 제안 | [5-llm-regime](../docs/phases/5-llm-regime.md) | 없음 |
| 실거래 심사, 규제 | [6-live-review](../docs/phases/6-live-review.md) | 없음 |
| 미국주식 시세(moomoo), 기록기, 주식 시세 탭 | [us-stock](../docs/phases/us-stock.md) | `src/tradingbot/usstock/`, `site/stock/` |
| 실행 방법, 팀원의 서버 접속과 개발 환경 | [README](../README.md) | |
| 공개 진행 현황 페이지 | [README](../README.md) | `site/`, `.github/workflows/pages.yml` |

## 기술 스택과 폴더

- Python 3.14. 패키지는 uv로 관리하고, 의존성은 `pyproject.toml`과 `uv.lock`에 있다.
- 설정 검사는 pydantic, 시세 연결은 websockets, 저장은 표준 라이브러리의 `compression.zstd`를 쓴다.
- `src/tradingbot/`은 제품 코드, `tests/`는 테스트, `config/`는 설정 파일(YAML), `docs/`는 문서다.

## 검증 명령

네 가지를 적힌 그대로 실행하고, 모두 통과해야 한다. 필요한 패키지는 `uv run`이 알아서 설치한다. 예외는 하나다. 남은 실패가 모두 이번 변경 전부터 있었고 무관하다는 근거를 댈 수 있으면 통과로 본다. 이때 메인 세션은 그 실패를 사용자에게 알린다.

| 목적 | 명령 |
|---|---|
| 테스트 | `uv run pytest` |
| 린트 | `uv run ruff check .` |
| 형식 | `uv run ruff format --check .` |
| 타입 검사 | `uv run mypy` |

푸시하면 `.github/workflows/test.yml`이 같은 검사를 돌린다. 검사를 더하거나 빼면 두 곳을 함께 고친다.

형식을 고칠 때는 자기가 바꾼 파일만 지정한다(`uv run ruff format <파일>`).

## 코드 규약

- 이름은 영어로, 주석과 docstring, 사용자에게 보이는 메시지는 한국어로 쓴다. 주석에는 코드만 보고 알 수 없는 이유를 적는다.
- 시각은 UTC 기준 밀리초 정수로 다룬다. 단위가 있는 값은 이름에 단위를 붙인다(`recv_ms`, `flush_seconds`, `min_free_gb`).
- 설정은 pydantic 모델로 검사하고 모르는 항목은 거부한다(`CollectorConfig`).
- 테스트는 실제 거래소나 서버에 접속하지 않는다. 시세 연결은 가짜 서버로 시험한다(`tests/test_service.py`의 `FakeExchange`).

## 지킬 것

- 서버 주소, SSH 키, 팀원 계정, API 키를 저장소에 넣지 않는다. 바이낸스 추천인 링크도 넣지 않는다.
- 실제 주문을 내는 기능은 6단계 심사를 통과하고 사용자가 명시적으로 요청하기 전에는 만들지 않는다.
- 배포, 수집기 재시작, 서버 재부팅은 시세에 빈 구간을 만든다. 메인 세션은 하기 전에 [STATUS](../docs/STATUS.md)에서 진행 중인 시험을 확인한다. 하위 에이전트는 서버에 접속하지 않는다.
- 하위 에이전트는 `docs/`와 `site/`를 담당 파일로 배정받았을 때만 고친다. 진행 상황은 메인 세션이 마지막에 정리한다.

## 반복 주의사항

<!-- 여러 번 되풀이된 실수나 이 프로젝트에만 있는 함정을 짧게 적는다. 한 단계에만 해당하면 그 단계 문서에 적는다. -->

- 아직 없음
