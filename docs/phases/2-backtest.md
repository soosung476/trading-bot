# 2단계: 과거 데이터, 체결 시뮬레이터, 추세 백테스트

- 상태: 시작 전. 코드가 없다. 서버 없이 로컬에서 할 수 있다.
- 완료 조건: 비용을 뺀 기간별 성과 리포트
- 설계: [SPEC](../SPEC.md) 3장(자금과 한도), 4.1(추세 매매), 5장(체결), 6장(검증)

## 만들 순서

1. 과거 1시간봉, 일간 거래대금, 펀딩비 내려받기
2. 매월 1일 기준의 종목 5개 선정
3. 추세 신호와 목표 수량 계산
4. 수수료, 펀딩비, 주문 규격을 반영하는 체결 시뮬레이터
5. 백테스트와 기간별 리포트. 롱만 썼을 때의 성과도 따로 낸다.

추세 백테스트에는 1시간봉이면 충분하다. 호가를 쓰는 시장가·지정가 체결은 3단계 전까지 만들면 되고, 시험에는 1단계에서 모은 호가를 쓴다.

## 지킬 것

- **최근 6개월은 열어 보지 않는다.** 마지막에 한 번만 평가하는 기간이다. 신호를 고치는 동안에는 데이터에서 빼 둔다.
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
