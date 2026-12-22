# 1단계: 시세 수집기

- 상태: 서버에서 가동 중, 24시간 시험 중
- 완료 조건: 서버에서 24시간 연속 수집
- 설계: [SPEC](../SPEC.md) 8장

## 어디를 보면 되나

경로는 `src/tradingbot/collector/` 기준이다.

| 알고 싶은 것 | 파일 | 이름 |
|---|---|---|
| 실행 진입점, 종료 신호 | `__main__.py` | `main`, `run` |
| 설정 항목과 기본값 | `config.py` | `CollectorConfig` (값은 `config/collector.yaml`) |
| 어떤 스트림을 어느 주소로 받나 | `streams.py` | `KINDS`, `build_routes`, `stream_url` |
| 연결 유지, 재접속, 정기 교대 | `service.py` | `Collector._keep_connected` |
| 연결은 됐는데 데이터가 안 오는 고장 | `service.py` | `Collector._read`, `SilentStreamError` |
| 메시지 하나를 처리하는 순서 | `service.py` | `Collector._handle` |
| 중복 제거와 누락 판정 | `continuity.py` | `Continuity.check`, `_span` |
| 누락 구간 기록 | `service.py` | `Collector._record_gap` |
| 재시작한 뒤 이전 번호 이어받기 | `service.py` | `Collector._restore` |
| 디스크가 부족할 때 기록 중단 | `service.py` | `Collector._check_disk` |
| 상태 파일의 항목 | `service.py` | `Collector.status`, `StreamStats` |
| 파일 저장, 시간별로 나누기 | `writer.py` | `RawWriter` |
| 수집 파일 읽기 | `reader.py` | `read_raw` |
| Docker의 healthy 판정 | `health.py` | `find_problems` |

컨테이너 설정은 저장소 최상위의 `compose.yaml`과 `Dockerfile`에 있다.

| 테스트 | 확인하는 것 |
|---|---|
| `tests/test_service.py` | 가짜 거래소(`FakeExchange`)로 끊김, 교대, 누락, 재시작, 침묵, 디스크 부족을 재현 |
| `tests/test_continuity.py` | 스트림 종류별 중복·누락 판정 |
| `tests/test_storage.py` | 시간별 파일, 잘린 파일 읽기 |
| `tests/test_streams.py` | 접속 경로와 주소, 종목 중복 설정 거부 |
| `tests/test_health.py` | 상태 점검 |

## 실시간 시세 화면

[실행 방법](../../README.md#실시간-차트와-호가) · [화면 코드](../../site/market/)

진행 현황 페이지에서 ‘실시간 시세’를 누르면 열린다. 서버의 24시간 시험과 별개로 쓸 수 있게 브라우저에서 바이낸스에 직접 접속한다. 이 화면의 연결 상태는 해당 브라우저 기준이다. 서버 수집 상태는 아래 운영 절차로 확인한다.

- `feed.js`에서 24시간 통계와 캔들은 [market](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/ws-streams/market), 호가는 [public](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/ws-streams/public) 경로로 받는다. 캔들 400개를 처음 열 때와 재접속 때 조회한다. 실시간 수신이 멈추면 호가는 3초, 통계와 캔들은 5초 간격으로 조회한다.
- 주봉(`1w`)과 월봉(`1M`)도 거래소에서 직접 받는다. 1분봉(`1m`)과 월봉은 대소문자로 구분한다. 달마다 일수가 달라서 다음 봉을 판별할 때는 거래소가 보낸 종료 시각을 쓴다.
- `market.js`는 종목과 주기 선택, 호가 표시를 맡는다. `switchInterval`은 차트 드롭다운에서 주기를 읽고 이전 캔들 구독을 해제한다. 종목이나 표시 자릿수가 바뀌면 `config/collector.yaml`과 `feed.js`의 `coins`를 함께 확인한다.
- `chart.js`는 차트에 한국 시간을 표시한다. `zoomRange`는 최신 봉이 보일 때는 그 봉을 오른쪽에 두고, 과거 구간에서는 화면 중앙을 기준으로 배율을 바꾼다. 좁은 화면에서는 모든 봉이 보이기 전에 봉 사이의 최소 간격에 도달할 수 있어 화면 폭도 축소 한계에 반영한다.
- `vendor/`에는 [Lightweight Charts 5.4.0](https://www.npmjs.com/package/lightweight-charts/v/5.4.0)의 독립 실행용 모듈과 라이선스가 있다. 별도 빌드 과정은 없다.
- 화면에 쓰는 데이터 처리는 Node.js 22.7 이상에서 `node --test tests/market.test.mjs`로 따로 점검할 수 있다. 가짜 응답으로 순서 뒤바뀜, 누락 복구, 종목 전환, 누적 수량과 이동평균을 확인한다.

## 동작 흐름

```text
바이낸스 ─▶ 연결 4개(public-a, public-b, market-a, market-b)
              └▶ _handle ─▶ 중복이면 버림
                          ─▶ 번호가 건너뛰면 data/gaps/<날짜>.jsonl에 구간 기록
                          ─▶ data/raw/<종류>/<종목>/<날짜>/*.jsonl.zst에 원본 저장
5초마다 ─▶ 파일 내려쓰기, 디스크 확인, data/status/collector.json 갱신
```

## 수집 파일 읽기

```python
from pathlib import Path
from tradingbot.collector.reader import read_raw

for path in sorted(Path("data/raw/depth20/BTCUSDT/2026-12-22").glob("*.zst")):
    for recv_ms, message in read_raw(path):
        data = message["data"]  # data["E"]는 거래소가 찍은 시각(ms)
```

- 날짜와 파일 이름은 UTC다. 이름은 첫 메시지의 수신 시각(`HHMMSSmmm`)이다.
- 매시 정각과 재시작 때마다 새 파일이 생긴다.
- 해석하지 못한 메시지는 `data/raw/unknown/ALL/`에 남는다.

## 결정과 이유

- **두 연결로 받는다.** 한쪽이 끊겨도 다른 쪽이 이어 준다. 교대 시점이 겹치지 않도록 b 연결의 첫 수명을 절반으로 줄였다.
- **원본을 그대로 저장한다.** 나중에 필요한 항목이 늘어도 다시 뽑을 수 있다.
- **압축은 8단계다.** 10단계는 용량이 거의 같은데 압축용 메모리가 80MB에서 305MB로 늘어난다(스트림 15개로 측정).
- **디스크 여유가 3GB 아래로 떨어지면 기록만 멈춘다.** 서버 전체가 멈추는 것을 막는다.
- **재시작하면 상태 파일의 마지막 번호를 이어받는다.** 멈춰 있던 시간도 누락으로 기록된다. 번호가 없는 강제 청산은 예외다.

## 바이낸스에서 조심할 점

- 접속 경로가 틀리면 오류 없이 데이터만 오지 않는다. 호가는 `/public`, 나머지는 `/market`이다.
- 연결은 24시간이 지나면 끊긴다. 그래서 23시간마다 스스로 교대한다.
- 누락 판정 기준이 종류마다 다르다. 호가는 `pu`와 `u`, 체결은 `a`, 기준 가격은 시각 `E`(3초까지 허용)를 쓴다. 강제 청산은 번호가 없고 드물게 와서 누락을 알 수 없다. 그래서 `data/gaps`에도 남지 않는다.

## 확인한 값 (2026-12-22, 서버)

| 항목 | 값 |
|---|---|
| 수신 지연 | 호가 약 0.02초, 기준 가격 약 0.07초(chrony로 시계를 맞춘 뒤 측정) |
| 자원 | 메모리 약 170MB, CPU 4~6% |
| 용량 | 하루 약 460MB(짧은 표본으로 추정). 여유 94GB 기준 약 200일 |
| 시세가 비는 시간 | 재부팅 약 20초, 패키지 업데이트 약 12초, 수집기 재시작 약 7초(로컬에서 측정) |

## 분석할 때 뺄 구간 (2026-12-22, UTC)

수집은 02:59:31에 시작했다. 그 전 시간은 `data/gaps`에 남지 않는다. 강제 청산(`forceOrder`)은 어떤 구간도 기록되지 않으므로 아래 구간을 모두 직접 뺀다.

| 구간 | 이유 | `data/gaps`에 있나 |
|---|---|---|
| 03:00:38~03:00:59 | 재부팅 시험 | 있음 |
| 03:11:45~03:11:58 | 패키지 업데이트 중 네트워크 끊김 | 있음 |
| 03:22:24~03:22:46 | 재부팅 | 있음 |
| 03:00:59~03:02:00, 03:22:46~03:24:00(수신 시각 기준) | 재부팅 직후 서버 시계가 빨라 수신 시각이 최대 0.2초 늦게 찍힘 | **없음** |

03:28:30에 chrony로 바꾸기 전에는 평소에도 수신 시각이 0.02초 안팎으로 어긋났다. 거래소 시각 `E`는 영향을 받지 않는다.

## 운영

서버의 `/srv/trading-bot`에서 돌아간다. 서버 주소와 접속 권한은 관리자에게 받는다.

배포(관리자). 하는 동안 시세가 몇 초 비므로, 먼저 [STATUS](../STATUS.md)에서 진행 중인 시험이 없는지 확인한다.

```sh
cd /srv/trading-bot && git pull && sudo docker compose up -d --build
sudo docker compose ps          # healthy인지 확인
tail -n 3 data/gaps/*.jsonl     # 배포하는 동안 빈 구간 확인
```

수집 중인지 확인(팀원 계정도 가능). 파일 이름이 나오면 최근 1분 안에 갱신된 것이다.

```sh
find /srv/trading-bot/data/status/*.json -mmin -1
```

서버 패키지는 `sudo apt-get --with-new-pkgs upgrade`로 올린다. `--with-new-pkgs`가 없으면 커널 보안 업데이트가 빠진다.

### 24시간 시험 판정

켜져 있던 시간이 24시간 이상이고 누락이 0건이면 통과다. 팀원 계정으로도 실행할 수 있다.

```sh
python3 - <<'PY'
import glob, json
ROOT = "/srv/trading-bot/data"
START = 1797909765000  # 2026-12-22 03:22:45 UTC, 마지막 재부팅이 끝난 때
status = json.load(open(f"{ROOT}/status/collector.json"))
hours = (status["updated_ms"] - status["started_ms"]) / 3_600_000
gaps = [json.loads(line) for path in sorted(glob.glob(f"{ROOT}/gaps/*.jsonl")) for line in open(path)]
late = [gap for gap in gaps if gap["from_ms"] >= START]
print(f"켜져 있던 시간 {hours:.1f}시간, 시험 시작 뒤 누락 {len(late)}건")
for gap in late:
    print(gap)
PY
```

## 남은 일

- 24시간 시험 판정. 이때 하루 용량도 실제 값으로 고친다.
- chrony로 바꾼 뒤에는 재부팅을 해 보지 않았다. 다음 재부팅 때 수신 시각이 어긋나지 않는지 확인한다.
- 수집 데이터 백업 방법 결정
