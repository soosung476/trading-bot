import assert from "node:assert/strict";
import { setImmediate } from "node:timers/promises";
import test from "node:test";
import { average, zoomRange } from "../site/market/chart.js";
import { candle, levels, mergeCandle, watchBook, watchCandles, watchMarkets } from "../site/market/feed.js";

function bar(minute, close = 100, trades = 1) {
  const start = minute * 60000;
  return [start, "100", "110", "90", String(close), "3.25", start + 59999, "0", trades];
}

test("최신 봉을 보면서 확대했다가 축소하면 처음 범위로 돌아온다", () => {
  const initial = { from: 305, to: 404 };
  const closer = zoomRange(initial, 400, 0.8);
  assert.deepEqual(closer, { from: 325, to: 404 });
  assert.deepEqual(zoomRange(closer, 400, 1.25), initial);
});

test("과거 구간은 화면 중앙을 기준으로 확대하고 첫 봉까지만 축소한다", () => {
  assert.deepEqual(zoomRange({ from: 100, to: 199 }, 400, 0.8), { from: 110, to: 189 });
  assert.deepEqual(zoomRange({ from: 0, to: 99 }, 400, 1.25), { from: 0, to: 124 });
});

test("빈 차트와 배율 한계에서는 더 조절할 수 없다", () => {
  assert.equal(zoomRange(null, 0, 0.8), null);
  assert.equal(zoomRange({ from: 0, to: 39 }, 35, 1.25), null);
  assert.equal(zoomRange({ from: 5, to: 404 }, 400, 1.25, 400), null);
  const closest = zoomRange({ from: 391, to: 404 }, 400, 0.8);
  assert.ok(closest.from < 399 && closest.to >= 399);
  assert.equal(zoomRange(closest, 400, 0.8), null);
});

test("호가 누적 수량은 매도 최저가와 매수 최고가에서 각각 시작한다", () => {
  const rows = [["101", "1.5"], ["99", "0.25"], ["100", "2"]];
  assert.deepEqual(levels(rows, false).map((x) => [x.price, x.total]), [[99, 0.25], [100, 2.25], [101, 3.75]]);
  assert.deepEqual(levels(rows, true).map((x) => [x.price, x.total]), [[101, 1.5], [100, 3.5], [99, 3.75]]);
});

test("같은 봉은 갱신하고 과거 봉이나 뒤늦게 도착한 체결 수가 적은 응답은 버린다", () => {
  const rows = [candle(bar(0))];
  assert.equal(mergeCandle(rows, candle(bar(0, 105, 5))), "update");
  assert.equal(mergeCandle(rows, candle(bar(0, 97, 3))), "old");
  assert.equal(mergeCandle(rows, candle(bar(1, 98))), "append");
  assert.equal(mergeCandle(rows, candle(bar(0))), "old");
  assert.equal(mergeCandle(rows, candle(bar(3))), "gap");
  assert.deepEqual(rows.map((row) => row.close), [105, 98]);
  assert.equal(rows[0].volume, 3.25);
});

test("새 봉을 추가해도 최대 400개를 유지하고 이동평균은 해당 시점까지만 쓴다", () => {
  const rows = Array.from({ length: 400 }, (_, i) => candle(bar(i, i)));
  mergeCandle(rows, candle(bar(400, 400)));
  assert.equal(rows.length, 400);
  assert.equal(rows[0].timeMs, 60000);
  assert.equal(average(rows, 5, 7), null);
  assert.equal(average(rows, 6, 7), 4);
  assert.equal(average(rows, 399, 25), 388);
});

// 실제 거래소에 접속하지 않고 두 경로에서 도착하는 순서를 직접 정한다.
function fakeExchange(t) {
  const original = globalThis.WebSocket;
  const sockets = [], requests = [];
  const controller = new AbortController();
  globalThis.WebSocket = class {
    constructor(url) {
      this.url = url;
      this.readyState = 1;
      sockets.push(this);
    }
    emit(data) { this.onmessage({ data: JSON.stringify(data) }); }
    close() { this.onclose(); }
  };
  t.mock.method(globalThis, "fetch", (url) => new Promise((resolve) => {
    requests.push({ url, respond: (data) => resolve({ ok: true, json: async () => data }) });
  }));
  t.after(() => {
    controller.abort();
    globalThis.WebSocket = original;
  });
  return { sockets, requests, controller, signal: controller.signal };
}

test("캔들 이력을 받는 도중의 실시간 체결을 반영하고 빈 구간은 다시 조회한다", async (t) => {
  const { sockets, requests, signal } = fakeExchange(t);
  const updates = [];
  watchCandles(signal, "BTCUSDT", "1m", (rows) => updates.push(rows.map((row) => row.close)));
  assert.match(sockets[0].url, /market\/ws\/btcusdt@kline_1m$/);
  function tick(minute, close) {
    const [t, o, h, l, c, v, T, , n] = bar(minute, close, 3);
    sockets[0].emit({ s: "BTCUSDT", k: { t, o, h, l, c, v, T, n, i: "1m" } });
  }
  tick(0, 103);
  requests[0].respond([bar(0)]);
  await setImmediate();
  assert.deepEqual(updates, [[103]]);
  tick(2, 107);
  assert.equal(requests.length, 2);
  assert.equal(updates.length, 1);
  requests[1].respond([bar(0, 104, 4), bar(1, 106), bar(2, 101)]);
  await setImmediate();
  assert.deepEqual(updates.at(-1), [104, 106, 107]);
});

for (const [name, interval, dates] of [
  ["일봉", "1d", ["2024-02-29", "2024-03-01", "2024-03-02"]],
  ["주봉", "1w", ["2024-02-26", "2024-03-04", "2024-03-11"]],
  ["월봉", "1M", ["2024-02-01", "2024-03-01", "2024-04-01"]],
]) {
  test(name + " 이력에 3월의 첫 봉을 이어 붙이고 1분봉 메시지는 무시한다", async (t) => {
    const { sockets, requests, signal } = fakeExchange(t);
    const updates = [];
    watchCandles(signal, "BTCUSDT", interval, (rows) => updates.push(rows.map((row) => row.close)));
    assert.equal(requests[0].url.searchParams.get("interval"), interval);
    assert.ok(sockets[0].url.endsWith("@kline_" + interval));

    const [previous, start, next] = dates.map(Date.parse);
    requests[0].respond([[previous, "90", "110", "80", "100", "4", start - 1, "0", 10]]);
    await setImmediate();
    const k = { t: start, T: next - 1, o: "100", h: "105", l: "95", c: "103", v: "3", n: 2 };
    sockets[0].emit({ s: "BTCUSDT", k: { ...k, i: "1m" } });
    sockets[0].emit({ s: "BTCUSDT", k: { ...k, i: interval } });
    assert.deepEqual(updates, [[100], [100, 103]]);
    assert.equal(requests.length, 1);
  });
}

test("호가 번호가 작거나 종목이 바뀐 뒤 들어온 메시지는 무시한다", async (t) => {
  const { sockets, requests, controller, signal } = fakeExchange(t);
  const updates = [];
  watchBook(signal, "ETHUSDT", (book) => updates.push(book.bids[0].price));
  assert.match(sockets[0].url, /public\/ws\/ethusdt@depth20@100ms$/);
  const data = { s: "ETHUSDT", u: 5, a: [["101", "1"]], b: [["100", "1"]] };
  sockets[0].emit(data);
  sockets[0].emit({ ...data, u: 4 });
  requests[0].respond({ lastUpdateId: 3, asks: data.a, bids: [["99", "1"]] });
  await setImmediate();
  controller.abort();
  sockets[0].emit({ ...data, u: 6 });
  assert.deepEqual(updates, [100]);
});

test("구독을 해제한 뒤 도착한 캔들 응답은 표시하지 않는다", async (t) => {
  const { controller, signal, requests } = fakeExchange(t);
  const updates = [];
  watchCandles(signal, "SOLUSDT", "1m", (rows) => updates.push(rows));
  controller.abort();
  requests[0].respond([bar(0)]);
  await setImmediate();
  assert.equal(updates.length, 0);
});

test("5종목의 등락률과 현재가를 수신하고 늦은 통계로 덮어쓰지 않는다", async (t) => {
  const { sockets, requests, signal } = fakeExchange(t);
  const tickers = [];
  watchMarkets(signal, (symbol, { price, change }) => tickers.push([symbol, price, change]), () => {});
  const streams = new URL(sockets[0].url).searchParams.get("streams").split("/");
  assert.equal(streams.length, 5);
  sockets[0].emit({ data: { s: "XRPUSDT", c: "0.7321", P: "-1.023", C: 200 } });
  const ticker = requests.find(({ url }) => url.pathname.endsWith("24hr") && url.searchParams.get("symbol") === "XRPUSDT");
  ticker.respond({ lastPrice: "0.7323", priceChangePercent: "-1.013", closeTime: 100 });
  await setImmediate();
  assert.deepEqual(tickers, [["XRPUSDT", 0.7321, -1.023]]);
});
