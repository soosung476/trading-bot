import { levels } from "../market/feed.js";

const api = "/api/stock/";
const historyLimit = 400;
const statusTimeoutMs = 12000;
const historyRetryMs = [10000, 20000, 40000];
const sparkBars = 26;

const sessions = { pre: "장전", regular: "정규장", after: "장후", overnight: "야간", closed: "장 마감" };

export function priceDigits(value) {
  return Math.abs(value) < 1 ? 4 : 2;
}

function fixed(value, digits) {
  return value.toLocaleString("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits });
}

// 차트 라이브러리가 축의 눈금을 그릴 때 순번도 함께 넘기므로 인자를 하나만 받는다.
export function formatPrice(value) {
  return value == null ? "—" : fixed(value, priceDigits(value));
}

export function ticker(symbol) {
  return symbol.slice(symbol.indexOf(".") + 1);
}

// 공개 페이지의 404 안내문처럼 JSON이 아닌 응답은 data가 undefined다. 연결 실패와 시간 초과는 예외로 알린다.
async function getJson(signal, path, timeoutMs) {
  const response = await fetch(api + path, {
    signal: AbortSignal.any([signal, AbortSignal.timeout(timeoutMs)]),
    cache: "no-store",
  });
  const text = await response.text();
  let data;
  try {
    data = JSON.parse(text);
  } catch { /* 중계 서버의 응답이 아니다. */ }
  return { response, data };
}

/** 종목 목록을 받는다. state가 "absent"면 이 주소에는 중계 서버가 없으므로 더 접속하지 않는다. */
export async function loadSymbols(signal) {
  let result;
  try {
    result = await getJson(signal, "config", 8000);
  } catch {
    return { state: "error", message: "중계 서버에 연결하지 못했습니다. 서버가 실행 중인지 확인해 주세요." };
  }
  const { response, data } = result;
  if (response.status === 404 || data === undefined) return { state: "absent" };
  if (response.ok && data?.symbols?.length) return { state: "ready", symbols: data.symbols };
  return { state: "error", message: data?.error ?? "중계 서버에서 종목 목록을 받지 못했습니다." };
}

async function loadCandles(signal, symbol, interval) {
  const failure = "과거 봉을 받지 못했습니다.";
  try {
    // 서버가 과거 봉을 한 번에 하나씩 조회하므로 앞선 요청을 기다리는 시간까지 넉넉히 둔다.
    const { response, data } = await getJson(signal, "candles?" + new URLSearchParams({ symbol, interval }), 60000);
    if (response.ok && Array.isArray(data?.candles)) return { candles: data.candles };
    // 요청 자체가 잘못됐다는 응답은 다시 보내도 결과가 같다.
    const retry = response.status >= 500 || response.status === 429;
    return { error: data?.error ?? failure, retry };
  } catch {
    return { error: failure, retry: true };
  }
}

// 장이 닫힌 동안에는 봉이 없으므로 봉 사이가 비어도 누락으로 보지 않는다.
export function mergeCandle(rows, next) {
  const last = rows.at(-1);
  if (last && next.timeMs < last.timeMs) return "old";
  if (last && next.timeMs === last.timeMs) {
    rows[rows.length - 1] = next;
    return "update";
  }
  rows.push(next);
  if (rows.length > historyLimit) rows.shift();
  return "append";
}

/**
 * 과거 봉에 실시간 봉을 이어 붙인다. reload()를 부르면 과거 봉을 받고, 그때까지 온 실시간 봉은 모아 두었다가 합친다.
 * 서버가 조회를 계속 거부할 때 끝없이 요청하지 않도록 실패하면 정해진 횟수만 다시 시도한다.
 */
export function watchCandles(signal, symbol, interval, { onLoading, onCandles, onError }) {
  let rows, pending = [], request, timer, failures = 0;
  async function load() {
    clearTimeout(timer);
    request?.abort();
    request = new AbortController();
    const current = AbortSignal.any([signal, request.signal]);
    rows = undefined;
    pending = [];
    onLoading();
    const { candles, error, retry } = await loadCandles(current, symbol, interval);
    if (current.aborted) return;
    if (error) {
      const delayMs = retry ? historyRetryMs[failures++] : undefined;
      if (delayMs) timer = setTimeout(load, delayMs);
      onError(error, !!delayMs);
      return;
    }
    failures = 0;
    rows = candles;
    for (const candle of pending) {
      // 과거 봉 응답이 더 늦게 만들어졌으면 같은 봉의 거래량이 더 많다.
      const last = rows.at(-1);
      if (candle.timeMs === last?.timeMs && candle.volume < last.volume) continue;
      mergeCandle(rows, candle);
    }
    onCandles(rows, true);
  }
  signal.addEventListener("abort", () => clearTimeout(timer), { once: true });
  return {
    reload() {
      if (signal.aborted) return;
      failures = 0;
      load();
    },
    push(message) {
      if (signal.aborted || message.symbol !== symbol || message.interval !== interval) return;
      if (!rows) {
        mergeCandle(pending, message.candle);
        return;
      }
      const result = mergeCandle(rows, message.candle);
      if (result !== "old") onCandles(rows, result === "append");
    },
  };
}

/** 종목 카드의 추세선에 쓸 최근 하루의 15분봉 종가를 받는다. 정규장이 열린 종목만 15분마다 다시 받는다. */
export function watchSparks(signal, symbols, isTrading, onSpark) {
  let request, timer;
  async function load(targets) {
    clearTimeout(timer);
    request?.abort();
    request = new AbortController();
    const current = AbortSignal.any([signal, request.signal]);
    // 서버의 조회 순서를 독차지하지 않도록 하나씩 받는다.
    for (const symbol of targets) {
      const { candles } = await loadCandles(current, symbol, "15m");
      if (current.aborted) return;
      if (candles?.length) onSpark(symbol, candles.slice(-sparkBars).map((row) => row.close));
    }
    timer = setTimeout(() => load(symbols.filter(isTrading)), 900000);
  }
  signal.addEventListener("abort", () => clearTimeout(timer), { once: true });
  return {
    reload() {
      if (!signal.aborted) load(symbols);
    },
  };
}

/**
 * 중계 서버의 시세를 받는다. 반환하는 link는 연결 상태이고 connectionState로 판단한다.
 * onLost()는 연결이 끊길 때 한 번 부른다. 그 전에 받은 시세는 더 이상 지금 값이 아니다.
 * onConnect(recovered)는 moomoo와 연결됐을 때 부르며, 끊겼다가 돌아온 것이면 recovered가 true다.
 */
export function watchStream(signal, { onStatus, onLost, onConnect, onQuote, onBook, onCandle }) {
  const link = { connected: null, receivedMs: 0, startedMs: Date.now() };
  const handlers = { quote: onQuote, book: onBook, candle: onCandle };
  let socket, timer, silence, delayMs = 1000;

  function lose() {
    const first = link.connected !== false;
    link.connected = false;
    if (first) onLost();
  }
  function receive(message) {
    if (message.type !== "status") {
      handlers[message.type]?.(message);
      return;
    }
    const now = Date.now();
    // 컴퓨터가 잠들었다 깨면 소켓이 닫히지 않은 채 메시지만 놓칠 수 있다.
    const lost = link.connected === false || (link.receivedMs > 0 && now - link.receivedMs >= statusTimeoutMs);
    const connecting = message.connected && (lost || link.connected === null);
    if (message.connected) link.connected = true;
    else lose();
    link.receivedMs = now;
    onStatus(message.message);
    if (connecting) onConnect(lost);
  }
  function connect() {
    const url = new URL(api + "stream", location.href);
    url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
    socket = new WebSocket(url);
    function checkSilence() {
      clearTimeout(silence);
      silence = setTimeout(() => socket.close(), 20000);
    }
    checkSilence();
    socket.onmessage = (event) => {
      if (signal.aborted) return;
      delayMs = 1000;
      checkSilence();
      receive(JSON.parse(event.data));
    };
    socket.onclose = () => {
      clearTimeout(silence);
      if (signal.aborted) return;
      lose();
      onStatus("중계 서버와 연결이 끊겼습니다. 서버가 실행 중인지 확인해 주세요.");
      timer = setTimeout(connect, delayMs);
      delayMs = Math.min(delayMs * 2, 15000);
    };
  }
  signal.addEventListener("abort", () => {
    clearTimeout(timer);
    clearTimeout(silence);
    if (socket.readyState === WebSocket.CONNECTING) socket.onopen = () => socket.close();
    else socket.close();
  }, { once: true });
  connect();
  return link;
}

/** 중계 서버와 moomoo의 연결만 본다. 거래가 뜸해 시세가 오지 않는 것은 지연이 아니다. */
export function connectionState({ connected, receivedMs, startedMs }, nowMs) {
  if (connected && nowMs - receivedMs < statusTimeoutMs) return "live";
  if (connected === null && nowMs - startedMs <= 10000) return "loading";
  return "delayed";
}

/** 지금 거래되는 가격과 세션, 함께 보여 줄 정규장 종가를 정한다. */
export function quoteView(quote) {
  const { session, price, changePercent, regular } = quote;
  // 장 마감 때는 마지막 시간 외 가격 대신 정규장 종가가 대표 가격으로 올 수도 있다.
  const closing = session === "closed" && price === regular?.price && changePercent === regular?.changePercent;
  const extended = session !== "regular" && !closing;
  return {
    session: sessions[session] ?? "",
    price,
    changePercent,
    basis: extended ? "정규장 종가 대비" : "전일 종가 대비",
    close: extended && regular?.price != null ? regular : null,
  };
}

/** 정규장이 아닐 때 차트가 움직이지 않는 이유를 알린다. */
export function chartNote(session) {
  if (!sessions[session] || session === "regular") return "";
  const reason = session === "closed" ? "지금은 장이 닫혀" : "지금은 " + sessions[session] + " 거래 중이라";
  return "차트는 정규장 봉만 표시합니다. " + reason + " 움직이지 않습니다.";
}

/** 호가창에 그릴 값을 계산한다. 단계가 1개뿐이거나 한쪽 또는 양쪽이 비어 있어도 된다. */
export function bookView(message, side) {
  const asks = levels(message.asks ?? [], false), bids = levels(message.bids ?? [], true);
  const limit = side === "both" ? 10 : 20;
  const shown = {
    asks: side === "bids" ? [] : asks.slice(0, limit),
    bids: side === "asks" ? [] : bids.slice(0, limit),
  };
  const buy = bids.at(-1)?.total ?? 0, sell = asks.at(-1)?.total ?? 0;
  return {
    ...shown,
    // 단계가 적어도 행 높이가 늘어나지 않게 최소 10행의 자리를 둔다.
    rows: Math.max(10, shown.asks.length, shown.bids.length),
    max: Math.max(shown.asks.at(-1)?.total ?? 0, shown.bids.at(-1)?.total ?? 0) || 1,
    spread: asks.length && bids.length
      ? fixed(asks[0].price - bids[0].price, priceDigits(asks[0].price)) : "—",
    buyShare: buy + sell > 0 ? Math.round(buy / (buy + sell) * 1000) / 10 : null,
  };
}
