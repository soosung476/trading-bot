import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { setImmediate } from "node:timers/promises";
import test from "node:test";
import {
  bookView, chartNote, connectionState, formatPrice, loadSymbols, mergeCandle, quoteView, ticker,
  watchCandles, watchSparks, watchStream,
} from "../site/stock/feed.js";

const page = (path) => readFileSync(new URL("../site/" + path, import.meta.url), "utf8");
const bar = (timeMs, close = 100, volume = 10) => ({ timeMs, open: 100, high: 110, low: 90, close, volume });
const closes = (rows) => rows.map((row) => row.close);

// 실제 서버에 접속하지 않고 응답과 메시지가 도착하는 순서를 직접 정한다.
function fakeServer(t, { nowMs = 1_000_000 } = {}) {
  const original = { WebSocket: globalThis.WebSocket, location: globalThis.location };
  const sockets = [], requests = [];
  const controller = new AbortController();
  t.mock.timers.enable({ apis: ["setTimeout", "Date"], now: nowMs });
  globalThis.location = { href: "http://127.0.0.1:8766/stock/" };
  globalThis.WebSocket = class {
    static CONNECTING = 0;
    constructor(url) {
      this.url = String(url);
      this.readyState = 1;
      sockets.push(this);
    }
    emit(data) { this.onmessage({ data: JSON.stringify(data) }); }
    close() { this.onclose(); }
  };
  t.mock.method(globalThis, "fetch", (url) => new Promise((resolve, reject) => {
    requests.push({
      url,
      fail: () => reject(new TypeError("Failed to fetch")),
      respond: async (body, status = 200) => {
        const text = typeof body === "string" ? body : JSON.stringify(body);
        resolve({ ok: status < 400, status, text: async () => text });
        await setImmediate();
      },
    });
  }));
  t.after(() => {
    controller.abort();
    Object.assign(globalThis, original);
  });
  return { sockets, requests, controller, signal: controller.signal };
}

function candleEvents(signal, symbol = "US.AAPL", interval = "15m") {
  const events = [];
  const feed = watchCandles(signal, symbol, interval, {
    onLoading: () => events.push(["loading"]),
    onCandles: (rows, full) => events.push(["candles", closes(rows), full]),
    onError: (error, retrying) => events.push(["error", error, retrying]),
  });
  const push = (candle, changes) => feed.push({ type: "candle", symbol, interval, candle, ...changes });
  return { feed, push, events };
}

function streamEvents(signal) {
  const events = [];
  const link = watchStream(signal, {
    onStatus: (message) => events.push(["status", message]),
    onLost: () => events.push(["lost"]),
    onConnect: (recovered) => events.push(["connect", recovered]),
    onQuote: (quote) => events.push(["quote", quote.symbol]),
    onBook: (book) => events.push(["book", book.symbol]),
    onCandle: (candle) => events.push(["candle", candle.symbol]),
  });
  return { link, events, connects: () => events.filter(([type]) => type === "connect") };
}

const status = (connected, message = null) => ({ type: "status", connected, message });

test("같은 봉은 갱신하고 새 봉은 추가하며 지난 봉은 버린다", () => {
  const rows = [bar(0), bar(900000, 101)];
  assert.equal(mergeCandle(rows, bar(900000, 102)), "update");
  assert.equal(mergeCandle(rows, bar(0, 50)), "old");
  // 금요일 마지막 봉 다음에 월요일 첫 봉이 와도 누락으로 보지 않는다.
  assert.equal(mergeCandle(rows, bar(900000 + 3 * 86400000, 103)), "append");
  assert.deepEqual(closes(rows), [100, 102, 103]);
  assert.equal(mergeCandle([], bar(0)), "append");
});

test("새 봉을 추가해도 최대 400개를 유지한다", () => {
  const rows = Array.from({ length: 400 }, (_, i) => bar(i));
  mergeCandle(rows, bar(400));
  assert.equal(rows.length, 400);
  assert.equal(rows[0].timeMs, 1);
});

test("과거 봉에 실시간 봉을 이어 붙이고 장이 닫혔던 구간은 다시 조회하지 않는다", async (t) => {
  const { requests, signal } = fakeServer(t);
  const { feed, push, events } = candleEvents(signal);
  feed.reload();
  assert.equal(requests[0].url, "/api/stock/candles?symbol=US.AAPL&interval=15m");
  await requests[0].respond({ candles: [bar(0, 1), bar(900000, 2)] });
  push(bar(900000, 3));
  push(bar(90000000, 4));
  push(bar(0, 5));
  push(bar(90000000, 6), { symbol: "US.TSLA" });
  push(bar(90000000, 7), { interval: "1m" });
  assert.deepEqual(events, [
    ["loading"], ["candles", [1, 2], true], ["candles", [1, 3], false], ["candles", [1, 3, 4], true],
  ]);
  assert.equal(requests.length, 1);
});

test("과거 봉을 기다리는 동안 온 실시간 봉을 합치고 거래량이 더 적은 봉으로 되돌리지 않는다", async (t) => {
  const { requests, signal } = fakeServer(t);
  const { feed, push, events } = candleEvents(signal);
  feed.reload();
  push(bar(900000, 3, 30));
  push(bar(1800000, 4));
  await requests[0].respond({ candles: [bar(0, 1), bar(900000, 2, 20)] });
  assert.deepEqual(events.at(-1), ["candles", [1, 3, 4], true]);

  feed.reload();
  push(bar(1800000, 5, 10));
  await requests[1].respond({ candles: [bar(1800000, 6, 11)] });
  assert.deepEqual(events.at(-1), ["candles", [6], true]);
});

test("다시 조회하거나 종목을 바꾸면 이전 요청의 늦은 응답을 버린다", async (t) => {
  const { requests, controller, signal } = fakeServer(t);
  const { feed, push, events } = candleEvents(signal);
  feed.reload();
  feed.reload();
  await requests[1].respond({ candles: [bar(0, 2)] });
  await requests[0].respond({ candles: [bar(0, 1)] });
  assert.deepEqual(events.at(-1), ["candles", [2], true]);

  feed.reload();
  const count = events.length;
  controller.abort();
  await requests[2].respond({ candles: [bar(0, 3)] });
  push(bar(900000, 4));
  feed.reload();
  assert.equal(events.length, count);
  assert.equal(requests.length, 3);
});

test("과거 봉 조회가 실패하면 서버의 설명을 알리고 세 번까지만 다시 시도한다", async (t) => {
  const { requests, signal } = fakeServer(t);
  const { feed, events } = candleEvents(signal);
  feed.reload();
  for (const delayMs of [10000, 20000, 40000]) {
    await requests.at(-1).respond({ error: "조회 한도를 넘었습니다." }, 503);
    assert.deepEqual(events.at(-1), ["error", "조회 한도를 넘었습니다.", true]);
    const count = requests.length;
    t.mock.timers.tick(delayMs - 1);
    assert.equal(requests.length, count);
    t.mock.timers.tick(1);
    assert.equal(requests.length, count + 1);
  }
  requests.at(-1).fail();
  await setImmediate();
  assert.deepEqual(events.at(-1), ["error", "과거 봉을 받지 못했습니다.", false]);
  t.mock.timers.tick(3600000);
  assert.equal(requests.length, 4);

  // 연결이 복구되면 횟수를 다시 센다.
  feed.reload();
  await requests[4].respond("<html>", 502);
  assert.equal(events.at(-1)[2], true);
});

test("잘못된 요청이라는 응답은 다시 보내지 않는다", async (t) => {
  const { requests, signal } = fakeServer(t);
  const { feed, events } = candleEvents(signal);
  feed.reload();
  await requests[0].respond({ error: "모르는 종목입니다." }, 400);
  assert.deepEqual(events.at(-1), ["error", "모르는 종목입니다.", false]);
  t.mock.timers.tick(3600000);
  assert.equal(requests.length, 1);
});

test("봉이 하나도 없는 응답 뒤에도 실시간 봉을 이어 간다", async (t) => {
  const { requests, signal } = fakeServer(t);
  const { feed, push, events } = candleEvents(signal);
  feed.reload();
  await requests[0].respond({ candles: [] });
  push(bar(0, 7));
  assert.deepEqual(events.slice(1), [["candles", [], true], ["candles", [7], true]]);
});

test("moomoo 연결이 끊겼다 돌아온 때에만 복구로 알린다", (t) => {
  const { sockets, signal } = fakeServer(t);
  const { events, connects } = streamEvents(signal);
  assert.equal(sockets[0].url, "ws://127.0.0.1:8766/api/stock/stream");
  sockets[0].emit(status(true));
  sockets[0].emit(status(true));
  assert.deepEqual(connects(), [["connect", false]]);
  sockets[0].emit(status(false, "다시 연결하는 중입니다."));
  assert.deepEqual(events.at(-1), ["status", "다시 연결하는 중입니다."]);
  assert.equal(connects().length, 1);
  sockets[0].emit(status(true));
  assert.deepEqual(connects().at(-1), ["connect", true]);
  assert.equal(connects().length, 2);
});

test("중계 서버와의 소켓이 닫히면 다시 접속하고 연결 상태를 받은 뒤 복구로 알린다", (t) => {
  const { sockets, controller, signal } = fakeServer(t);
  const { link, connects } = streamEvents(signal);
  sockets[0].emit(status(true));
  sockets[0].close();
  assert.equal(connectionState(link, Date.now()), "delayed");
  t.mock.timers.tick(1000);
  assert.equal(sockets.length, 2);
  assert.equal(connects().length, 1);
  sockets[1].emit(status(true));
  assert.deepEqual(connects().at(-1), ["connect", true]);
  assert.equal(connectionState(link, Date.now()), "live");
  controller.abort();
  t.mock.timers.tick(60000);
  assert.equal(sockets.length, 2);
});

test("소켓은 열려 있는데 상태가 오래 끊겼다가 오면 과거 봉을 다시 받게 한다", (t) => {
  const { sockets, signal } = fakeServer(t);
  const { connects } = streamEvents(signal);
  sockets[0].emit(status(true));
  t.mock.timers.tick(12000);
  sockets[0].emit(status(true));
  assert.deepEqual(connects(), [["connect", false], ["connect", true]]);
  t.mock.timers.tick(20000);
  t.mock.timers.tick(1000);
  assert.equal(sockets.length, 2);
});

test("끊길 때마다 한 번씩 알려 이전 시세를 지우게 하고, 끊긴 동안 온 새 시세는 지우지 않는다", (t) => {
  const { sockets, signal } = fakeServer(t);
  const { events } = streamEvents(signal);
  const seen = () => events.splice(0).filter(([type]) => type !== "status").map(([type]) => type);
  const quote = { type: "quote", symbol: "US.AAPL" };
  sockets[0].emit(status(true));
  sockets[0].emit(quote);
  sockets[0].emit(status(false));
  // 구독이 끝나기 직전에 온 시세는 새 연결의 것이다.
  sockets[0].emit(quote);
  sockets[0].emit(status(false));
  sockets[0].emit(status(true));
  assert.deepEqual(seen(), ["connect", "quote", "lost", "quote", "connect"]);
  sockets[0].close();
  assert.deepEqual(seen(), ["lost"]);
});

test("시세 종류별로 나누어 전달하고 모르는 메시지는 무시한다", (t) => {
  const { sockets, signal } = fakeServer(t);
  const { events } = streamEvents(signal);
  for (const type of ["quote", "book", "candle", "unknown"]) sockets[0].emit({ type, symbol: "US.SPY" });
  assert.deepEqual(events, [["quote", "US.SPY"], ["book", "US.SPY"], ["candle", "US.SPY"]]);
});

test("상태를 12초 안에 받았으면 시세가 없어도 연결이고 끊기면 수신 지연이다", (t) => {
  const { sockets, signal } = fakeServer(t);
  const { link } = streamEvents(signal);
  assert.equal(connectionState(link, Date.now()), "loading");
  assert.equal(connectionState(link, Date.now() + 10001), "delayed");
  // 5분 동안 시세 없이 상태만 온다.
  for (let i = 0; i < 60; i++) {
    sockets[0].emit(status(true));
    t.mock.timers.tick(5000);
    assert.equal(connectionState(link, Date.now()), "live");
  }
  sockets[0].emit(status(true));
  assert.equal(connectionState(link, Date.now() + 11999), "live");
  assert.equal(connectionState(link, Date.now() + 12000), "delayed");
  sockets[0].emit(status(false, "moomoo가 인증을 거부했습니다."));
  assert.equal(connectionState(link, Date.now()), "delayed");
});

test("404나 JSON이 아닌 응답이면 중계 서버가 없다고 보고 더 접속하지 않는다", async (t) => {
  const { requests, sockets, signal } = fakeServer(t);
  for (const [body, code] of [["<h1>404</h1>", 404], [{ error: "없음" }, 404], ["<!doctype html>", 200]]) {
    const result = loadSymbols(signal);
    await requests.at(-1).respond(body, code);
    assert.deepEqual(await result, { state: "absent" });
  }
  t.mock.timers.tick(3600000);
  assert.deepEqual(requests.map(({ url }) => url), Array(3).fill("/api/stock/config"));
  assert.equal(sockets.length, 0);
});

test("종목 목록을 받고, 서버가 멈췄거나 오류를 보내면 서버가 없는 것과 구분한다", async (t) => {
  const { requests, signal } = fakeServer(t);
  const symbols = [{ symbol: "US.AAPL", name: "Apple" }];
  let result = loadSymbols(signal);
  await requests[0].respond({ symbols });
  assert.deepEqual(await result, { state: "ready", symbols });
  result = loadSymbols(signal);
  requests[1].fail();
  assert.equal((await result).state, "error");
  result = loadSymbols(signal);
  await requests[2].respond({ error: "허용하지 않은 주소입니다." }, 403);
  assert.deepEqual(await result, { state: "error", message: "허용하지 않은 주소입니다." });
  result = loadSymbols(signal);
  await requests[3].respond({ symbols: [] });
  assert.equal((await result).state, "error");
});

test("추세선은 한 종목씩 최근 26개 종가로 받고 정규장인 종목만 15분마다 갱신한다", async (t) => {
  const { requests, signal } = fakeServer(t);
  const points = [];
  const symbols = ["US.AAPL", "US.SPY"];
  watchSparks(signal, symbols, (symbol) => symbol === "US.SPY", (symbol, values) => points.push([symbol, values]))
    .reload();
  assert.equal(requests.length, 1);
  await requests[0].respond({ error: "실패" }, 503);
  assert.equal(requests.length, 2);
  await requests[1].respond({ candles: Array.from({ length: 30 }, (_, i) => bar(i, i)) });
  assert.deepEqual(points, [["US.SPY", Array.from({ length: 26 }, (_, i) => i + 4)]]);
  t.mock.timers.tick(899999);
  assert.equal(requests.length, 2);
  t.mock.timers.tick(1);
  assert.equal(requests.length, 3);
  assert.match(requests[2].url, /symbol=US\.SPY&interval=15m$/);
});

test("세션마다 지금 거래되는 가격과 등락률의 기준을 보여 준다", () => {
  const regular = { price: 230, changePercent: 1.5, high: 232, low: 228, volume: 100 };
  for (const [session, label] of [["pre", "장전"], ["after", "장후"], ["overnight", "야간"], ["closed", "장 마감"]]) {
    assert.deepEqual(quoteView({ session, price: 231, changePercent: 0.43, regular }), {
      session: label, price: 231, changePercent: 0.43, basis: "정규장 종가 대비", close: regular,
    });
  }
  assert.deepEqual(quoteView({ session: "regular", price: 230, changePercent: 1.5, regular }), {
    session: "정규장", price: 230, changePercent: 1.5, basis: "전일 종가 대비", close: null,
  });
  // 시간 외 가격 없이 정규장 종가가 대표 가격으로 오면 같은 값을 두 번 보이지 않는다.
  const closed = quoteView({ session: "closed", price: 230, changePercent: 1.5, regular });
  assert.equal(closed.basis, "전일 종가 대비");
  assert.equal(closed.close, null);
  const empty = quoteView({ session: "pre", price: null, changePercent: null, regular: null });
  assert.equal(empty.price, null);
  assert.equal(empty.close, null);
});

test("정규장이 아닐 때만 차트가 움직이지 않는 이유를 알린다", () => {
  assert.equal(chartNote("regular"), "");
  assert.equal(chartNote(undefined), "");
  assert.match(chartNote("after"), /정규장 봉만.*장후 거래 중/);
  assert.match(chartNote("closed"), /장이 닫혀/);
});

test("1달러 미만은 소수 넷째 자리, 그 이상은 둘째 자리로 표시한다", () => {
  assert.equal(formatPrice(1234.5), "1,234.50");
  assert.equal(formatPrice(1), "1.00");
  assert.equal(formatPrice(0.98765), "0.9877");
  assert.equal(formatPrice(null), "—");
  // 차트 라이브러리는 배열의 map으로 불러 순번을 함께 넘긴다.
  assert.deepEqual([230, 231, 232].map(formatPrice), ["230.00", "231.00", "232.00"]);
  assert.equal(ticker("US.BRK.B"), "BRK.B");
});

test("호가를 누적하고 표시할 단계와 잔량 비율을 계산한다", () => {
  const level = (i) => [100 + i, 10];
  const asks = Array.from({ length: 25 }, (_, i) => level(i + 1));
  const bids = Array.from({ length: 25 }, (_, i) => level(-i));
  const both = bookView({ asks, bids }, "both");
  assert.equal(both.asks.length, 10);
  assert.deepEqual([both.rows, both.max, both.spread, both.buyShare], [10, 100, "1.00", 50]);
  const single = bookView({ asks, bids }, "bids");
  assert.deepEqual([single.asks.length, single.bids.length, single.rows, single.max], [0, 20, 20, 200]);
  assert.equal(bookView({ asks: [[230.11, 1]], bids: [[230.1, 1]] }, "both").spread, "0.01");
});

test("호가가 1단계뿐이거나 한쪽 또는 양쪽이 비어도 계산할 수 있다", () => {
  const one = [[100, 5]];
  for (const side of ["both", "asks", "bids"]) {
    for (const [asks, bids, buyShare] of [[one, one, 50], [one, [], 0], [[], one, 100], [[], [], null], [null, null, null]]) {
      const view = bookView({ asks, bids }, side);
      assert.equal(view.rows, 10);
      assert.ok(view.max > 0);
      assert.equal(view.buyShare, buyShare);
      assert.equal(view.spread, asks?.length && bids?.length ? "0.00" : "—");
    }
  }
  assert.equal(bookView({ asks: [[100, 0]], bids: [] }, "both").max, 1);
});

test("세 페이지의 탭이 같은 순서로 서로 이어진다", () => {
  const names = ["실시간 시세", "주식 실시간 시세", "진행 현황", "배포 과정"];
  for (const [path, hrefs] of [
    ["index.html", ["market/", "stock/", "#status", "#deploy"]],
    ["market/index.html", ["./", "../stock/", "../#status", "../#deploy"]],
    ["stock/index.html", ["../market/", "./", "../#status", "../#deploy"]],
  ]) {
    const nav = page(path).match(/<nav[\s\S]*?<\/nav>/)[0];
    const links = [...nav.matchAll(/<a href="([^"]+)"[^>]*>([^<]+)<\/a>/g)];
    assert.deepEqual(links.map((link) => link[1]), hrefs);
    assert.deepEqual(links.map((link) => link[2]), names);
  }
});

test("주식 화면은 기존 차트와 스타일을 함께 쓰고 봉 주기도 같다", () => {
  const options = (html) => html.match(/<select id="intervals"[\s\S]*?<\/select>/)[0];
  const html = page("stock/index.html");
  assert.equal(options(html), options(page("market/index.html")));
  assert.equal(options(html).match(/<option/g).length, 8);
  assert.match(html, /href="\.\.\/market\/market\.css"/);
  assert.match(page("stock/stock.js"), /from "\.\.\/market\/chart\.js"/);
});

test("서버가 없을 때의 안내에 명령과 주소가 있고 코드는 다른 주소로 접속하지 않는다", () => {
  const html = page("stock/index.html");
  const guide = html.match(/<section id="guide"[\s\S]*?<\/section>/)[0];
  assert.match(guide, /uv run python -m tradingbot\.usstock serve/);
  assert.match(guide, /http:\/\/127\.0\.0\.1:8766\/stock\//);
  assert.doesNotMatch(guide, /href|src/);
  for (const path of ["stock/stock.js", "stock/feed.js"]) {
    assert.doesNotMatch(page(path), /127\.0\.0\.1|localhost|(https?|wss?):\/\/|innerHTML/);
  }
});
