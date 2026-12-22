# trading-bot

바이낸스 USDT 무기한 선물의 실시간 시세로 모의 투자를 돌리고, 그 결과로 실거래 전환 여부를 판단하는 봇이다.

지금은 1단계인 시세 수집기와 2단계의 과거 데이터 다운로더까지 구현했다. 실제 주문을 내는 기능은 없고, 거래소 계좌나 API 키도 쓰지 않는다.

## 실행

로컬에서 1분만 돌려 보기:

```sh
uv sync
uv run python -m tradingbot.collector --duration 60
```

과거 데이터 받기([자세한 설명](docs/phases/2-backtest.md#과거-데이터-받기)):

```sh
uv run python -m tradingbot.history --symbols BTCUSDT ETHUSDT
```

서버에서 계속 돌리기:

```sh
mkdir -p data
docker compose up -d --build
docker compose ps        # STATUS가 healthy인지 확인
docker compose logs -f
```

## 실시간 차트와 호가

[실시간 시세](https://bot.soosungcloud.com/market/)에서 차트와 호가를 볼 수 있다. 브라우저가 바이낸스 공개 시세를 직접 받으므로 수집기나 API 키가 필요 없다.

로컬에서 보려면 저장소 루트에서 아래 명령을 실행한 뒤 [로컬 시세 화면](http://127.0.0.1:8765/market/)을 연다.

```sh
uv run python -m http.server 8765 --bind 127.0.0.1 --directory site
```

- 상단에서 BTC, ETH, SOL, XRP, ZEC를 고른다. 가격은 USDT, 차트와 수신 시각은 한국 시간이다.
- 차트 왼쪽 위의 드롭다운에서 1분봉부터 월봉까지 8개 주기를 고른다. 기본값은 15분봉이고 종목을 바꿔도 선택한 주기는 유지된다.
- 오른쪽 위의 ‘−’를 누르면 더 긴 기간이 보이고, ‘+’를 누르면 봉이 커진다. 옆의 초기화 버튼을 누르면 기본 배율로 최신 봉을 보여 준다.
- 캔들 위에 포인터를 올리면 해당 봉의 가격과 거래량이 나온다. MA 7과 MA 25를 누르면 이동평균선을 켜고 끌 수 있다.
- 호가창은 매도와 매수 각 10단계를 보여 준다. 오른쪽 위 버튼으로 한쪽만 20단계까지 볼 수 있다. 하단 잔량 비율은 항상 양쪽 20단계를 기준으로 한다.
- ‘주기 갱신’은 실시간 연결을 복구하는 동안 시세를 주기적으로 조회한다는 뜻이다. ‘수신 지연’이 뜨면 연결이 돌아올 때까지 오래된 값은 가린다.

## 주식 실시간 시세

미국주식의 차트와 호가를 본다. moomoo 키가 필요하고 시세를 공개하지 않으므로 자기 컴퓨터에서만 열린다. 공개 페이지의 탭에는 실행 방법만 나온다.

키는 `~/.config/moomoo/`에 둔다. `api.env`에는 `MOOMOO_APP_KEY=값`을, `private.pem`에는 Ed25519 개인 키를 넣는다. 저장소에는 넣지 않는다.

moomoo는 등록한 IP에서 온 접속만 받는다. 등록하지 않은 컴퓨터에서는 등록된 서버로 SSH 터널을 연다.

1. 처음 한 번만 터널용 설정 파일을 만든다.

   ```sh
   cat > ~/.config/moomoo/usstock-tunnel.yaml <<'YAML'
   symbols: [US.AAPL, US.NVDA, US.TSLA, US.SPY, US.QQQ]
   data_dir: data/usstock
   connect_host: 127.0.0.1
   connect_port: 18444
   rest_connect_host: 127.0.0.1
   rest_connect_port: 18443
   YAML
   ```

2. 터널을 열고 그대로 둔다. 아무것도 나오지 않는 것이 정상이다.

   ```sh
   ssh -N -i ~/.ssh/trading-bot -o ExitOnForwardFailure=yes -o ServerAliveInterval=15 \
     -L 127.0.0.1:18443:webapi.moomoo.com:443 \
     -L 127.0.0.1:18444:webapi-quote.moomoo.com:443 \
     <계정>@<서버 주소>
   ```

3. 다른 터미널에서 중계 서버를 켜고 [주식 시세 화면](http://127.0.0.1:8766/stock/)을 연다. Ctrl+C로 끝낸다.

   ```sh
   uv run python -m tradingbot.usstock serve --config ~/.config/moomoo/usstock-tunnel.yaml
   ```

등록한 IP의 컴퓨터에서는 터널과 `--config` 없이 실행한다. `4002, auth_failed`가 나오면 터널을 거치지 않았거나 등록되지 않은 서버로 연 것이다.

시세를 `data/usstock/`에 저장하려면 `serve` 대신 `record`를 쓴다. `--duration 600`을 붙이면 10분 뒤 끝난다. 저장한 시세의 품질은 `uv run python -m tradingbot.usstock report data/usstock`으로 잰다.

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

## Claude Code로 개발하기(팀원)

저장소에 팀 공용 설정이 들어 있다. 저장소를 내려받아 그 폴더에서 Claude Code를 켜면 모두 같은 규칙과 같은 검수 기준으로 작업하게 된다.

### 처음 한 번만

1. 아래 세 가지를 설치한다. Claude 유료 요금제나 API(Console) 계정이 필요하다.
   - [Git](https://git-scm.com/downloads). Windows에서는 Git for Windows를 설치한다. 이것이 없으면 위험한 git 명령을 막는 규칙이 적용되지 않는다.
   - [uv](https://docs.astral.sh/uv/getting-started/installation/)
   - [Claude Code](https://code.claude.com/docs/en/setup) 2.1.354 이상. `claude --version`으로 확인하고, 낮으면 `claude update`로 올린다. Homebrew나 WinGet으로 설치했으면 [업데이트 안내](https://code.claude.com/docs/en/setup#update-claude-code)를 따른다.
2. 저장소를 내려받고 켠다. 이 폴더를 믿을 수 있는지 물으면 그렇다고 답한다.

   ```sh
   git clone https://github.com/soosung476/trading-bot.git
   cd trading-bot
   claude
   ```

3. Pro 요금제라면 Claude Code 안에서 `/config`를 입력하고 **Dynamic workflows**를 켠다.

### 부탁하는 방법

| 하고 싶은 일 | 말하는 방법 |
|---|---|
| 설명 듣기, 조사, 간단한 수정 | "수집기가 누락을 어떻게 찾는지 설명해 줘" |
| 꼼꼼히 검수받아야 하는 기능 | "2단계의 펀딩비 내려받기를 **dev 워크플로로** 만들어 줘" |

`dev` 워크플로를 쓰면 구현한 에이전트와 다른 에이전트가 검수한다. 검수자는 구현한 쪽의 설명을 받지 않고, 처음에 정한 완료 기준과 코드만 본다. 문제가 나오면 고치고 다시 검수한다.

- 여러 에이전트가 돌아가서 사용량이 많이 든다. 작은 수정은 평소처럼 부탁한다.
- 중간에 테스트 같은 명령을 실행해도 되는지 물어본다. "다시 묻지 않기"를 고르면 다음부터 묻지 않는다.
- 작업은 브랜치에서 하고 PR로 올린다. "작업 브랜치를 만들고 시작해 줘", "PR로 올려 줘"라고 부탁하면 된다.

역할별 모델은 [CLAUDE.md](CLAUDE.md)에, 자세한 절차는 [dev-workflow](docs/dev-workflow.md)에 있다.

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
| [dev-workflow](docs/dev-workflow.md) | 여러 에이전트로 구현하고 검수하는 절차 |
