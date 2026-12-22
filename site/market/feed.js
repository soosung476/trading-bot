export const coins = {
  BTC: { name: "비트코인", price: 2, size: 3 },
  ETH: { name: "이더리움", price: 2, size: 3 },
  SOL: { name: "솔라나", price: 2, size: 2 },
  XRP: { name: "리플", price: 4, size: 1 },
  ZEC: { name: "지캐시", price: 2, size: 3 },
};

const symbols = Object.keys(coins).map((coin) => coin + "USDT");
const historyLimit = 400;
let retryAfterMs = 0;

// REST 응답을 기다리는 동안 종목이나 주기가 바뀌면 이전 화면의 응답을 버린다.
async function snapshot(signal, path, params, receive) {
  if (Date.now() < retryAfterMs) return;
  const url = new URL("https://fapi.binance.com/fapi/v1/" + path);
  url.search = new URLSearchParams(params);
  let data;
  try {
    const response = await fetch(url, {
      signal: AbortSignal.any([signal, AbortSignal.timeout(8000)]),
      cache: "no-store",
    });
    if (response.status === 429 || response.status === 418) {
      retryAfterMs = Date.now() + (Number(response.headers.get("Retry-After")) || 60) * 1000;
    }
    if (!response.ok) return;
    data = await response.json();
  } catch {
    // 다음 조회 때 다시 시도한다. 장시간 실패하면 화면에 수신 지연을 표시한다.
    return;
  }
  if (!signal.aborted) receive(data);
}

function repeat(signal, delayMs, callback) {
  let timer;
  async function run() {
    await callback();
    if (!signal.aborted) timer = setTimeout(run, delayMs);
  }
  signal.addEventListener("abort", () => clearTimeout(timer), { once: true });
  run();
}

function stream(signal, path, receive, onReconnect) {
  let socket, timer, silence;
  let delayMs = 1000;
  function connect() {
    if (signal.aborted) return;
    const reconnecting = !!socket;
    socket = new WebSocket("wss://fstream.binance.com/" + path);
    if (reconnecting) socket.onopen = onReconnect;
    // 잘못된 경로나 네트워크 장애로 연결만 유지되고 메시지가 끊길 수도 있다.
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
      timer = setTimeout(connect, delayMs);
      delayMs = Math.min(delayMs * 2, 30000);
    };
  }
  signal.addEventListener("abort", () => {
    clearTimeout(timer);
    clearTimeout(silence);
    // 종목을 빠르게 바꿔도 연결 도중인 소켓의 핸드셰이크가 끝나면 정상 종료한다.
    if (socket.readyState === WebSocket.CONNECTING) socket.onopen = () => socket.close();
    else socket.close();
  }, { once: true });
  connect();
}

export function watchMarkets(signal, onTicker, onSpark) {
  const updated = new Map();
  const streams = symbols.map((symbol) => symbol.toLowerCase() + "@ticker");
  function publish(symbol, ticker, live) {
    if (ticker.timeMs < updated.get(symbol)?.timeMs) return;
    updated.set(symbol, { timeMs: ticker.timeMs, receivedMs: Date.now() });
    onTicker(symbol, ticker, live);
  }
  stream(signal, "market/stream?streams=" + streams.join("/"), ({ data }) => {
    if (!symbols.includes(data?.s)) return;
    publish(data.s, {
      price: +data.c, change: +data.P, high: +data.h, low: +data.l, volume: +data.v, timeMs: data.C,
    }, true);
  });
  for (const symbol of symbols) {
    repeat(signal, 5000, () => {
      if (Date.now() - updated.get(symbol)?.receivedMs < 4500) return;
      return snapshot(signal, "ticker/24hr", { symbol }, (d) => {
        publish(symbol, {
          price: +d.lastPrice, change: +d.priceChangePercent, high: +d.highPrice,
          low: +d.lowPrice, volume: +d.volume, timeMs: d.closeTime,
        }, false);
      });
    });
    let sparkMs = 0;
    repeat(signal, 30000, () => {
      if (Date.now() - sparkMs < 900000) return;
      return snapshot(signal, "klines", { symbol, interval: "15m", limit: 96 }, (rows) => {
        sparkMs = Date.now();
        onSpark(symbol, rows.map((row) => +row[4]));
      });
    });
  }
}

export function levels(rows, bid) {
  let total = 0;
  return rows.map(([price, size]) => ({ price: +price, size: +size }))
    .sort((a, b) => bid ? b.price - a.price : a.price - b.price)
    .map((row) => {
      total += row.size;
      return { ...row, total };
    });
}

export function watchBook(signal, symbol, onBook) {
  let updateId = 0, receivedMs = 0;
  function publish(id, asks, bids, live) {
    if (id < updateId || !asks?.length || !bids?.length) return;
    updateId = id;
    receivedMs = Date.now();
    onBook({ asks: levels(asks, false), bids: levels(bids, true) }, live);
  }
  // depth20은 매번 상위 20단계 전체가 오므로 이전 호가와 합치지 않는다.
  stream(signal, "public/ws/" + symbol.toLowerCase() + "@depth20@100ms", (d) => {
    if (d.s === symbol) publish(d.u, d.a, d.b, true);
  });
  repeat(signal, 3000, () => {
    if (Date.now() - receivedMs < 2500) return;
    return snapshot(signal, "depth", { symbol, limit: 20 }, (d) => {
      publish(d.lastUpdateId, d.asks, d.bids, false);
    });
  });
}

export function candle([timeMs, open, high, low, close, volume, endMs, , trades]) {
  return { timeMs, open: +open, high: +high, low: +low, close: +close, volume: +volume, endMs, trades };
}

// 같은 봉은 체결 수가 더 많은 쪽이 최신이다. 다음 봉 사이에 빈 구간이 있으면 다시 조회한다.
export function mergeCandle(rows, next) {
  const last = rows.at(-1);
  if (!last || next.timeMs > last.endMs + 1) return "gap";
  if (next.timeMs < last.timeMs || (next.timeMs === last.timeMs && next.trades < last.trades)) {
    return "old";
  }
  if (next.timeMs === last.timeMs) {
    rows[rows.length - 1] = next;
    return "update";
  }
  rows.push(next);
  if (rows.length > historyLimit) rows.shift();
  return "append";
}

export function watchCandles(signal, symbol, interval, onCandles) {
  let rows = [], latest, receivedMs = 0, loading = false, gap = false;
  async function reload() {
    if (loading) return;
    loading = true;
    await snapshot(signal, "klines", { symbol, interval, limit: historyLimit }, (data) => {
      const history = data.map(candle);
      if (!history.length) return;
      if (latest && mergeCandle(history, latest) === "gap") return;
      rows = history;
      gap = false;
      receivedMs = Date.now();
      onCandles(rows, true, false);
    });
    loading = false;
  }
  // 재접속 중 이전 봉의 마지막 체결을 놓쳤을 수 있어 접속이 복구되면 이력도 다시 받는다.
  stream(signal, "market/ws/" + symbol.toLowerCase() + "@kline_" + interval, ({ s, k }) => {
    if (s !== symbol || k.i !== interval) return;
    latest = candle([k.t, k.o, k.h, k.l, k.c, k.v, k.T, null, k.n]);
    if (!rows.length || gap) return;
    const result = mergeCandle(rows, latest);
    if (result === "gap") {
      gap = true;
      reload();
    } else if (result !== "old") {
      receivedMs = Date.now();
      onCandles(rows, result === "append", true);
    }
  }, reload);
  repeat(signal, 5000, () => {
    if (gap || Date.now() - receivedMs >= 4500) return reload();
  });
}
