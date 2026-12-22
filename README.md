# trading-bot

바이낸스 USDT 무기한 선물의 실시간 시세로 모의 투자를 돌리고, 그 결과로 실거래 전환 여부를 판단하는 봇이다.

지금은 1단계인 시세 수집기까지 구현했다. 실제 주문을 내는 기능은 없고, 거래소 계좌나 API 키도 쓰지 않는다.

## 실행

로컬에서 1분만 돌려 보기:

```sh
uv sync
uv run python -m tradingbot.collector --duration 60
```

서버에서 계속 돌리기:

```sh
mkdir -p data
docker compose up -d --build
docker compose ps        # STATUS가 healthy인지 확인
docker compose logs -f
```

## 수집 데이터

| 경로 | 내용 |
|---|---|
| `data/raw/<종류>/<종목>/<날짜>/*.jsonl.zst` | 받은 메시지 원본. 한 줄은 `수신 시각(ms)<탭>메시지` |
| `data/gaps/<날짜>.jsonl` | 받지 못한 구간 |
| `data/status/collector.json` | 현재 상태 |

종류는 호가 20단계(`depth20`), 체결(`aggTrade`), 기준 가격과 펀딩비(`markPrice`), 강제 청산(`forceOrder`)이다.
날짜와 시각은 모두 UTC다.

## 서버 접속(팀원)

팀원마다 계정과 키를 따로 쓴다. 비밀번호로는 로그인할 수 없다.

1. 자기 컴퓨터에서 키를 만든다.

   ```sh
   ssh-keygen -t ed25519 -f ~/.ssh/trading-bot
   ```

2. `~/.ssh/trading-bot.pub`의 내용과 원하는 계정 이름을 서버 관리자에게 보낸다. 이름이 `.pub`로 끝나지 않는 파일은 개인 키이므로 누구에게도 보내지 않는다.
3. 관리자가 계정을 만들고 서버 주소를 알려 주면 접속한다.

   ```sh
   ssh -i ~/.ssh/trading-bot <계정>@<서버 주소>
   ```

봇은 서버의 `/srv/trading-bot`에서 돌고, 수집한 데이터는 그 아래 `data/`에 쌓인다. 저장소가 공개되어 있으므로 서버 주소와 키는 커밋하지 않는다.

## 진행 현황 페이지

https://bot.soosungcloud.com 에서 볼 수 있다. `site/progress.json`의 단계별 상태(`done`, `doing`, `todo`)를 고쳐 `main`에 올리면 GitHub Pages에 자동으로 배포된다.

배포 과정은 [배포 과정 탭](https://bot.soosungcloud.com/#deploy)에 그림으로 정리했다. 배포 방법이 바뀌면 `site/index.html`의 그 탭도 함께 고친다.

## 개발

```sh
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run mypy
```

푸시하면 GitHub Actions가 같은 검사를 자동으로 돌린다(`.github/workflows/test.yml`).

## 문서

| 문서 | 내용 |
|---|---|
| [STATUS](docs/STATUS.md) | 어디까지 했고 다음이 무엇인지 |
| [phases](docs/phases/) | 단계별 코드 위치, 확인한 값, 주의할 점 |
| [SPEC](docs/SPEC.md) | 설계와 설정값의 근거 |
