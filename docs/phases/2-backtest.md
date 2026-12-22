# 2단계: 과거 데이터, 체결 시뮬레이터, 추세 백테스트

- 상태: 진행 중. 과거 데이터 다운로더까지 만들었다. 서버 없이 로컬에서 할 수 있다.
- 완료 조건: 비용을 뺀 기간별 성과 리포트
- 설계: [SPEC](../SPEC.md) 3장(자금과 한도), 4.1(추세 매매), 5장(체결), 6장(검증)

## 어디를 보면 되나

경로는 `src/tradingbot/history/` 기준이다.

| 알고 싶은 것 | 파일 | 이름 |
|---|---|---|
| 실행 진입점, 종료 코드 | `__main__.py` | `main` |
| 설정 항목과 기본값, 봉인 판단 | `config.py` | `HistoryConfig`, `is_sealed` (값은 `config/history.yaml`) |
| 파일의 종류, 폴더 구조, 파일 이름 | `archive.py` | `Kind`, `folder`, `file_month` |
| 목록 읽기, 받기, 재시도, 체크섬 | `download.py` | `download_history`, `_list`, `_save`, `_fetch` |
| 봉과 펀딩비 읽기 | `reader.py` | `read_klines`, `read_funding` |
| 1시간봉의 빠진 구간 찾기 | `reader.py` | `find_gaps` |

테스트는 `tests/test_history_config.py`, `tests/test_history_download.py`(가짜 저장소 `FakeArchive`), `tests/test_history_reader.py`에 있다.

## 과거 데이터 받기

```sh
uv run python -m tradingbot.history                            # 일봉만. USDT 종목 전체
uv run python -m tradingbot.history --symbols BTCUSDT ETHUSDT  # 지정한 종목의 1시간봉과 펀딩비도
```

- 원본 zip을 `data/history/`에 그대로 저장한다. 체크섬이 맞는 파일만 남고, 다시 실행하면 없는 파일만 받는다.
- 종료 코드는 성공 0, 받지 못한 파일이 있으면 1, 설정이나 인자가 잘못되면 2, 직접 중단하면 130이다.
- 읽는 기간은 시작을 포함하고 끝을 포함하지 않는다. 받지 않은 달은 조용히 건너뛰므로 `find_gaps`로 따로 확인한다.
- 설정을 시험할 때도 `--config`에 실제 주소가 들어 있으면 다운로드가 시작된다. 주소와 `data_dir`을 바꾸고 시험한다.
- 저장하는 도중 강제 종료되면 `.part` 임시 파일이 남을 수 있다. 읽기와 이어받기에는 영향이 없고, 실행 중인 다운로드가 없을 때 지워도 된다.

## 만들 순서

1. ~~과거 1시간봉, 일간 거래대금, 펀딩비 내려받기~~ (2026-12-22)
2. 매월 1일 기준의 종목 5개 선정
3. 추세 신호와 목표 수량 계산
4. 수수료, 펀딩비, 주문 규격을 반영하는 체결 시뮬레이터
5. 백테스트와 기간별 리포트. 롱만 썼을 때의 성과도 따로 낸다.

추세 백테스트에는 1시간봉이면 충분하다. 호가를 쓰는 시장가·지정가 체결은 3단계 전까지 만들면 되고, 시험에는 1단계에서 모은 호가를 쓴다.

## 지킬 것

- **2026-07-01(UTC)부터는 열어 보지 않는다.** SPEC 6장의 "최근 6개월"이다. 마지막에 한 번만 평가하는 기간이라 다운로더가 받지 않고 읽는 함수도 거부한다. "오늘부터 6개월 전"으로 계산하면 날이 지날수록 봉인한 데이터가 개발용으로 넘어오므로 `config/history.yaml`에 날짜로 고정했다. 2026년 12월까지가 정확히 6개월이다.
- **종목은 그 시점의 정보로만 고른다.** 지금은 상장 폐지된 종목도 후보에 넣는다.
- 애매한 체결은 불리한 쪽으로 처리한다.

## 확인한 것 (2026-12-22)

### 과거 파일

주소는 `https://data.binance.vision/data/futures/um/`으로 시작한다.

| 종류 | 있나 | 경로 예 |
|---|---|---|
| 봉(1시간) | 2020-01부터 | `monthly/klines/BTCUSDT/1h/BTCUSDT-1h-2026-11.zip` |
| 펀딩비 | 2020-01부터 | `monthly/fundingRate/BTCUSDT/BTCUSDT-fundingRate-2026-11.zip` |
| 체결 | 2020-01부터 | `monthly/aggTrades/BTCUSDT/BTCUSDT-aggTrades-2026-11.zip` (677MB) |
| 호가 요약, 시장 지표 | 있음 | `daily/bookDepth/…`, `daily/metrics/…` |
| 최우선 호가, 개별 체결, 강제 청산 | **없음** | `daily/bookTicker/…`, `daily/trades/…`, `daily/liquidationSnapshot/…` |

- BTC의 2020-01과 최근 파일로 확인했다. 다른 종목의 시작 시점은 상장일에 따라 다르다.
- 상장 폐지된 종목의 봉도 남아 있다(LUNAUSDT 2022-04, FTTUSDT 2022-10).
- **봉 파일이 있다고 거래 중인 종목은 아니다.** FTTUSDT는 펀딩비가 2025-06에 끝나는데 봉은 2026-11까지 있고, LUNAUSDT의 마지막 봉은 거래량이 0이다. 종목을 고를 때 거래량이 있는지 확인한다.
- **월별 봉 파일에 빠진 날이 있다.** 2022-02-26~28은 48개, 2022-04-01~02는 49개 종목의 일봉에 없다. SOL, XRP, ZEC, LUNA의 1시간봉도 같은 날짜가 비어 있고, BTC와 ETH는 빠진 봉이 없다. 확인한 네 종목(SOL, XRP, ZEC, LUNA)은 `daily/klines/…`에 그 날짜의 일별 파일이 있어 채울 수 있다. 다운로더는 아직 일별 파일을 받지 않는다.
- 봉인 전 일봉이 있는 종목은 790개다. 일봉 전체와 6종목의 1시간봉, 펀딩비를 합쳐 파일 20,545개, 93MB다.
- 봉 파일의 제목 줄은 있는 것도 있고 없는 것도 있다(BTCUSDT 2020-01에는 없고 2022-06에는 있다). 펀딩비 파일은 2020-01에도 있다.
- 펀딩비의 정산 시각은 정각에서 몇 밀리초 어긋난다(예: 1780272000001). 정각과 같은지로 비교하지 않는다. 정산 간격(시간)은 파일의 열에 있다.

### 종목 선정에 쓰는 API

- `GET https://fapi.binance.com/fapi/v1/exchangeInfo`에서 `quoteAsset`이 `USDT`, `contractType`이 `PERPETUAL`, `underlyingType`이 `COIN`인 것만 남긴다. 주식·원자재 연동 종목은 `TRADIFI_PERPETUAL`이라 여기서 빠진다. 상장일은 `onboardDate`다.
- 일간 거래대금은 `GET /fapi/v1/klines?interval=1d` 응답에서 각 봉의 8번째 값이다. 아직 끝나지 않은 오늘 봉은 뺀다.
- 상장 폐지된 종목은 `exchangeInfo`에 없을 수 있다(LUNAUSDT는 없고, FTTUSDT는 `SETTLING`으로 남아 있다). 과거 시점의 후보는 과거 파일 저장소의 폴더 목록에서 얻는다. 주소는 `https://s3-ap-northeast-1.amazonaws.com/data.binance.vision?delimiter=/&prefix=data/futures/um/monthly/klines/`이고, 다음 쪽은 응답의 `NextMarker`를 `marker`로 넘겨 받는다.
- 이 목록에서 `USDT`로 끝나는 종목은 935개이고, 그중 29개가 `exchangeInfo`에 없다. 이 29개에는 지수 상품(BLUEBIRDUSDT 등)도 섞여 있어 직접 걸러야 한다. 거래 기간과 거래대금은 과거 봉 파일에서 구한다.

### 주문 규격

| 종목 | 가격 단위 | 수량 단위 | 최소 주문 금액(USDT) |
|---|---|---|---|
| BTCUSDT | 0.1 | 0.001 | 50 |
| ETHUSDT | 0.01 | 0.001 | 20 |
| SOLUSDT | 0.01 | 0.01 | 5 |
| XRPUSDT | 0.0001 | 0.1 | 5 |
| ZECUSDT | 0.01 | 0.001 | 5 |

규격은 바뀔 수 있으므로 코드에 적지 말고 `exchangeInfo`에서 읽는다.

## 정해야 할 것

- **주문 지연값.** SPEC 5장은 서버에서 잰 지연을 쓰라고 한다. 그런데 지금까지 잰 것은 시세를 받는 지연(약 0.02초)뿐이고, 주문이 거래소에 닿는 시간은 재지 못했다. 재기 전까지는 여유 있게 가정한다.
- 리포트의 형식과 기간을 나누는 단위
