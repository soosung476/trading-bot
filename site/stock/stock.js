import {
  bookView, chartNote, connectionState, formatPrice, loadSymbols, priceDigits, quoteView, ticker,
  watchCandles, watchSparks, watchStream,
} from "./feed.js";
import { createMarketChart } from "../market/chart.js";

const $ = (id) => document.getElementById(id);
const clock = new Intl.DateTimeFormat("en-GB", { timeZone: "Asia/Seoul", timeStyle: "medium" });
const count = (value) => value == null ? "—" : value.toLocaleString("en-US", { maximumFractionDigits: 2 });
const dollars = (value) => value == null ? "—" : "$" + formatPrice(value);
const chart = createMarketChart();
const tiles = new Map();
let symbol, side = "both";
let feeds, history, candles, sparks, link, receivedMs = 0;
let serverMessage = "", chartMessage = "", chartFailed = false;

function select(group, selected) {
  for (const button of $(group).querySelectorAll("button")) {
    button.setAttribute("aria-pressed", button === selected);
  }
}

function changeLabel(node, change) {
  node.classList.toggle("up", change > 0);
  node.classList.toggle("down", change < 0);
  node.textContent = change == null ? "" : (change > 0 ? "+" : "") + change.toFixed(2) + "%";
}

function sparkline(tile) {
  if (!(tile.points?.length > 1)) return;
  const values = tile.points, regular = tile.quote?.regular;
  // 정규장 봉으로 그린 선이므로 시간 외 가격은 넣지 않는다.
  if (regular?.price != null) values[values.length - 1] = regular.price;
  const min = Math.min(...values), range = Math.max(...values) - min || 1;
  const coords = values.map((value, i) => {
    const x = i * 100 / (values.length - 1);
    return x.toFixed(1) + "," + (32 - (value - min) / range * 30).toFixed(1);
  });
  tile.button.querySelector("path").setAttribute("d", "M" + coords.join("L"));
  tile.button.querySelector(".spark").style.color = (regular?.changePercent ?? values.at(-1) - values[0]) >= 0
    ? "var(--up)" : "var(--down)";
}

function showTitle(price) {
  document.title = (price == null ? "" : dollars(price) + " ") + ticker(symbol) + " · 트레이딩 봇";
}

function showQuote() {
  const { quote, direction } = tiles.get(symbol);
  const view = quote && quoteView(quote);
  const regular = quote?.regular;
  $("price").textContent = dollars(view?.price);
  $("last-price").className = direction;
  $("last-price").textContent = formatPrice(view?.price) + ({ up: " ↑", down: " ↓" }[direction] ?? "");
  changeLabel($("change"), view?.changePercent);
  $("change").hidden = view?.changePercent == null;
  $("change").title = view?.basis ?? "";
  $("session").textContent = view?.session ?? "";
  $("session").hidden = !view?.session;
  $("regular").hidden = !view?.close;
  if (view?.close) {
    $("regular").querySelector("b").textContent = dollars(view.close.price);
    changeLabel($("regular").querySelector("span"), view.close.changePercent);
  }
  $("high").textContent = dollars(regular?.high);
  $("low").textContent = dollars(regular?.low);
  $("volume").textContent = count(regular?.volume);
  $("chart-note").textContent = chartNote(quote?.session);
  $("chart-note").hidden = !$("chart-note").textContent;
  $("book-note").hidden = !view || quote.session === "regular";
}

function receiveQuote(quote) {
  const tile = tiles.get(quote.symbol);
  if (!tile) return;
  const view = quoteView(quote), last = tile.quote?.price;
  if (last != null && view.price != null && view.price !== last) tile.direction = view.price > last ? "up" : "down";
  tile.quote = quote;
  tile.button.querySelector("strong").textContent = dollars(view.price);
  changeLabel(tile.button.querySelector(".change"), view.changePercent);
  tile.button.title = tile.name + " · " + [view.session, view.basis].filter(Boolean).join(" · ");
  sparkline(tile);
  if (quote.symbol === symbol) {
    showQuote();
    updateStatus();
  }
}

function clearBook() {
  for (const id of ["buy", "sell", "spread"]) $(id).textContent = "—";
  $("ratio").classList.remove("ready");
  $("asks").replaceChildren();
  $("bids").replaceChildren();
}

/** 끊기기 전의 가격과 호가가 다시 연결된 뒤 지금 값처럼 보이지 않게 지운다. */
function forgetQuotes() {
  for (const tile of tiles.values()) {
    tile.quote = tile.book = undefined;
    tile.direction = "";
    tile.button.querySelector("strong").textContent = "—";
    changeLabel(tile.button.querySelector(".change"), null);
  }
  if (!symbol) return;
  showQuote();
  clearBook();
}

function renderBook() {
  const { book } = tiles.get(symbol) ?? {};
  if (!book) return;
  const view = bookView(book, side);
  for (const id of ["asks", "bids"]) {
    const container = $(id);
    container.hidden = side !== "both" && side !== id;
    const rows = view[id];
    if (id === "asks") rows.reverse();
    container.style.setProperty("--rows", view.rows);
    while (container.childElementCount > rows.length) container.lastChild.remove();
    rows.forEach((level, i) => {
      let row = container.children[i];
      if (!row) {
        row = document.createElement("div");
        row.className = "columns row";
        row.append(document.createElement("span"), document.createElement("span"), document.createElement("span"));
        container.append(row);
      }
      // 매도 단계가 적으면 위쪽을 비우고 가운데 가격에 붙인다.
      if (id === "asks") row.style.gridRowStart = view.rows - rows.length + i + 1;
      row.style.setProperty("--depth", level.total / view.max * 100 + "%");
      const cells = [formatPrice(level.price), count(level.size), count(level.total)];
      cells.forEach((value, column) => {
        if (row.children[column].textContent !== value) row.children[column].textContent = value;
      });
    });
  }
  $("spread").textContent = view.spread;
  const share = view.buyShare;
  $("buy").textContent = share == null ? "—" : share.toFixed(1) + "%";
  $("sell").textContent = share == null ? "—" : (100 - share).toFixed(1) + "%";
  $("ratio").style.setProperty("--share", (share ?? 0) + "%");
  $("ratio").classList.toggle("ready", share != null);
}

function message(id, text) {
  if ($(id).textContent !== text) $(id).textContent = text;
  $(id).hidden = !text;
}

function updateStatus() {
  if (!link) return;
  const state = connectionState(link, Date.now());
  const live = state === "live", failed = state === "delayed";
  const label = { live: "실시간 연결", loading: "연결 중", delayed: "수신 지연" }[state];
  if ($("status").textContent !== label) {
    $("status").dataset.state = state;
    $("status").textContent = label;
  }
  $("reconnect").hidden = !failed && !chartFailed;
  $("received").textContent = (receivedMs ? clock.format(receivedMs) : "--:--:--") + " KST";
  $("received").hidden = failed;
  message("notice", serverMessage);
  // 서버가 원인을 알려 준 때에는 다시 연결하지 않는 거부일 수도 있다.
  const lost = " 데이터를 받지 못했습니다." + (serverMessage ? "" : " 다시 연결하고 있습니다.");
  const tile = tiles.get(symbol);
  message("chart-info", failed ? "차트" + lost : live ? chartMessage : "차트를 불러오는 중입니다.");
  message("book-info", failed ? "호가" + lost
    : live && tile?.book ? "" : live ? "아직 받은 호가가 없습니다." : "호가를 불러오는 중입니다.");
  for (const { button } of tiles.values()) button.classList.toggle("stale", !live);
  document.querySelector(".summary").classList.toggle("stale", !live);
  for (const selector of [".quote", "#session", "#last-price", ".legend", "#chart-note", "#book-note"]) {
    document.querySelector(selector).classList.toggle("unavailable", !live);
  }
  document.querySelector(".balance").classList.toggle("stale", !live);
  if (symbol) showTitle(live ? tile.quote?.price : null);
}

function switchInterval() {
  if (!symbol) return;
  const interval = $("intervals").value;
  history?.abort();
  history = new AbortController();
  chartMessage = "차트를 불러오는 중입니다.";
  chartFailed = false;
  // 가격을 아직 모르면 봉을 처음 받았을 때 축의 자릿수를 다시 정한다.
  let digits = priceDigits(tiles.get(symbol).quote?.price ?? 1), fitted = false;
  chart.clear("주", interval, formatPrice, digits);
  candles = watchCandles(history.signal, symbol, interval, {
    onLoading() {
      chartMessage = "차트를 불러오는 중입니다.";
      chartFailed = false;
      updateStatus();
    },
    onCandles(rows, full) {
      if (!fitted && rows.length) {
        fitted = true;
        if (priceDigits(rows.at(-1).close) !== digits) {
          digits = priceDigits(rows.at(-1).close);
          chart.clear("주", interval, formatPrice, digits);
        }
      }
      chart.render(rows, full);
      chartMessage = rows.length ? "" : "표시할 봉이 없습니다.";
      updateStatus();
    },
    onError(error, retrying) {
      chartMessage = error + (retrying ? " 잠시 뒤 다시 시도합니다." : "");
      chartFailed = !retrying;
      updateStatus();
    },
  });
  // 끊긴 동안에는 조회하지 않는다. 연결이 돌아오면 onConnect가 과거 봉을 받는다.
  if (link.connected !== false) candles.reload();
}

function switchSymbol(next) {
  symbol = next;
  const tile = tiles.get(symbol);
  select("markets", tile.button);
  $("name").textContent = tile.name;
  $("symbol").textContent = ticker(symbol);
  // 서버가 아직 회사 이름을 모르면 이름 자리에 티커가 온다.
  $("symbol").hidden = tile.name === ticker(symbol);
  clearBook();
  showQuote();
  renderBook();
  switchInterval();
  updateStatus();
}

function createTiles(symbols) {
  tiles.clear();
  $("markets").replaceChildren();
  // 5개까지는 기존 탭처럼 한 줄에, 그보다 많으면 두 줄 이상으로 나눈다.
  const columns = symbols.length <= 5 ? symbols.length : Math.min(5, Math.ceil(symbols.length / 2));
  $("markets").style.setProperty("--count", columns);
  for (const { symbol: key, name } of symbols) {
    const button = $("tile").content.firstElementChild.cloneNode(true);
    button.querySelector("i").textContent = ticker(key)[0];
    button.querySelector("b").textContent = ticker(key);
    button.title = name;
    button.onclick = () => {
      if (key !== symbol) switchSymbol(key);
    };
    $("markets").append(button);
    tiles.set(key, { button, name, direction: "" });
  }
}

async function connect() {
  feeds?.abort();
  history?.abort();
  feeds = new AbortController();
  const { signal } = feeds;
  link = { connected: null, receivedMs: 0, startedMs: Date.now() };
  serverMessage = "";
  chartFailed = false;
  updateStatus();
  let config = await loadSymbols(signal);
  while (config.state === "error" && !signal.aborted) {
    link.connected = false;
    serverMessage = config.message;
    updateStatus();
    await new Promise((resolve) => setTimeout(resolve, 5000));
    if (!signal.aborted) config = await loadSymbols(signal);
  }
  if (signal.aborted) return;
  if (config.state === "absent") {
    link = undefined;
    document.body.classList.add("absent");
    $("guide").hidden = false;
    return;
  }
  serverMessage = "";
  createTiles(config.symbols);
  sparks = watchSparks(signal, [...tiles.keys()], (key) => tiles.get(key).quote?.session === "regular", (key, points) => {
    tiles.get(key).points = points;
    sparkline(tiles.get(key));
  });
  link = watchStream(signal, {
    onStatus(text) {
      serverMessage = text ?? "";
      updateStatus();
    },
    onLost: forgetQuotes,
    onConnect(recovered) {
      if (recovered) candles.reload();
      sparks.reload();
    },
    onQuote(quote) {
      receivedMs = Date.now();
      receiveQuote(quote);
    },
    onBook(book) {
      const tile = tiles.get(book.symbol);
      if (!tile) return;
      receivedMs = Date.now();
      tile.book = book;
      if (book.symbol !== symbol) return;
      renderBook();
      if (!$("book-info").hidden) updateStatus();
    },
    onCandle(update) {
      receivedMs = Date.now();
      candles.push(update);
    },
  });
  switchSymbol(tiles.has(symbol) ? symbol : config.symbols[0].symbol);
}

$("intervals").onchange = switchInterval;
for (const [group, action] of Object.entries({
  styles: (data) => chart.style(data.style),
  sides: (data) => {
    side = data.side;
    renderBook();
  },
})) {
  $(group).onclick = (event) => {
    const button = event.target.closest("button");
    if (!button) return;
    select(group, button);
    action(button.dataset);
  };
}

function setTheme(light) {
  document.documentElement.classList.toggle("light", light);
  $("theme").title = $("theme").ariaLabel = light ? "어두운 화면" : "밝은 화면";
  chart.theme();
}
$("theme").onclick = () => {
  const light = !document.documentElement.classList.contains("light");
  setTheme(light);
  try { localStorage.setItem("market-theme", light ? "light" : "dark"); } catch { /* 저장이 차단된 브라우저 */ }
};
$("expand").onclick = () => {
  const expanded = document.body.classList.toggle("expanded");
  $("expand").setAttribute("aria-pressed", expanded);
  $("expand").title = $("expand").ariaLabel = expanded ? "전체 화면 종료" : "차트 전체 화면";
  for (const selector of ["header", "#notice", "#markets", "#book", "footer"]) {
    document.querySelector(selector).inert = expanded;
  }
};
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && document.body.classList.contains("expanded")) $("expand").click();
});
$("reset").onclick = chart.reset;
$("reconnect").onclick = connect;
try {
  if (localStorage.getItem("market-theme") === "light") setTheme(true);
} catch { /* 저장된 설정이 없어도 시세는 연결한다. */ }
connect();
setInterval(updateStatus, 1000);
