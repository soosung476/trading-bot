import { coins, watchBook, watchCandles, watchMarkets } from "./feed.js";
import { createMarketChart } from "./chart.js";

const $ = (id) => document.getElementById(id);
const number = (digits) => new Intl.NumberFormat("en-US", {
  minimumFractionDigits: digits, maximumFractionDigits: digits,
}).format;
const clock = new Intl.DateTimeFormat("en-GB", { timeZone: "Asia/Seoul", timeStyle: "medium" });
const chart = createMarketChart();
const tiles = new Map();
let coin = "BTC", interval = "15m", side = "both";
let markets, book, historyFeed, depth, lastPrice, price, size, direction;
let chartStamp, bookStamp, startedMs;

function select(group, selected) {
  for (const button of $(group).querySelectorAll("button")) {
    button.setAttribute("aria-pressed", button === selected);
  }
}

function changeLabel(node, change) {
  node.classList.toggle("up", change > 0);
  node.classList.toggle("down", change < 0);
  node.textContent = (change > 0 ? "+" : "") + change.toFixed(2) + "%";
}

function sparkline(tile) {
  if (!tile.points) return;
  const values = tile.points;
  if (tile.ticker) values[values.length - 1] = tile.ticker.price;
  const min = Math.min(...values), range = Math.max(...values) - min || 1;
  const coords = values.map((value, i) => {
    const x = i * 100 / (values.length - 1);
    return x.toFixed(1) + "," + (32 - (value - min) / range * 30).toFixed(1);
  });
  tile.button.querySelector("path").setAttribute("d", "M" + coords.join("L"));
  tile.button.querySelector(".spark").style.color = (tile.ticker?.change ?? values.at(-1) - values[0]) >= 0
    ? "var(--up)" : "var(--down)";
}

function showPrice(value) {
  if (lastPrice !== undefined && value !== lastPrice) direction = value > lastPrice ? "up" : "down";
  lastPrice = value;
  const formatted = price(value);
  tiles.get(coin + "USDT").button.querySelector("strong").textContent = formatted;
  $("price").textContent = formatted;
  $("last-price").className = direction;
  $("last-price").textContent = formatted + (direction === "up" ? " ↑" : direction === "down" ? " ↓" : "");
  document.title = formatted + " " + coin + "/USDT · 트레이딩 봇";
}

function showStats(ticker) {
  if (!ticker) {
    for (const id of ["price", "last-price", "high", "low", "volume"]) $(id).textContent = "—";
    $("change").textContent = "";
    return;
  }
  // 체결에 따라 바뀌는 봉의 종가가 24시간 통계보다 자주 온다.
  if (!chartStamp?.live || Date.now() - chartStamp.ms > 4000) showPrice(ticker.price);
  changeLabel($("change"), ticker.change);
  $("high").textContent = price(ticker.high);
  $("low").textContent = price(ticker.low);
  $("volume").textContent = ticker.volume.toLocaleString("en-US", { maximumFractionDigits: 2 });
}

function renderBook() {
  if (!depth) return;
  const { asks, bids } = depth;
  const limit = side === "both" ? 10 : 20;
  const total = (rows) => rows[Math.min(limit, rows.length) - 1].total;
  const max = side === "both" ? Math.max(total(asks), total(bids)) : total(depth[side]);
  function draw(id, rows) {
    const container = $(id);
    container.hidden = side !== "both" && side !== id;
    if (container.hidden) return;
    const visible = rows.slice(0, limit);
    if (id === "asks") visible.reverse();
    while (container.childElementCount > visible.length) container.lastChild.remove();
    visible.forEach((level, i) => {
      let row = container.children[i];
      if (!row) {
        row = document.createElement("div");
        row.className = "columns row";
        row.append(document.createElement("span"), document.createElement("span"), document.createElement("span"));
        container.append(row);
      }
      row.style.setProperty("--depth", level.total / max * 100 + "%");
      const cells = [price(level.price), size(level.size), size(level.total)];
      cells.forEach((value, column) => {
        if (row.children[column].textContent !== value) row.children[column].textContent = value;
      });
    });
  }
  draw("asks", asks);
  draw("bids", bids);
  $("spread").textContent = price(asks[0].price - bids[0].price);
  const buy = bids.at(-1).total, sell = asks.at(-1).total;
  const share = Math.round(buy / (buy + sell) * 1000) / 10;
  $("buy").textContent = share.toFixed(1) + "%";
  $("sell").textContent = (100 - share).toFixed(1) + "%";
  $("ratio").style.setProperty("--share", share + "%");
  $("ratio").classList.add("ready");
}

function updateStatus() {
  const now = Date.now();
  const ticker = tiles.get(coin + "USDT").stamp;
  const feeds = [chartStamp, bookStamp, ticker];
  const fresh = (stamp) => stamp && now - stamp.ms < 12000;
  const ready = feeds.every(fresh);
  const failed = !ready && (now - startedMs > 10000 || !navigator.onLine);
  const live = ready && feeds.every((stamp) => stamp.live);
  const status = live ? "실시간 연결" : ready ? "주기 갱신" : failed ? "수신 지연" : "연결 중";
  if ($("status").textContent !== status) {
    $("status").dataset.state = live ? "live" : ready || failed ? "delayed" : "loading";
    $("status").textContent = status;
  }
  $("reconnect").hidden = !failed;
  const lastMs = Math.max(...feeds.map((feed) => feed?.ms || 0));
  $("received").textContent = (lastMs ? clock.format(lastMs) : "--:--:--") + " KST";
  $("received").hidden = failed;
  for (const [id, stamp, label] of [["chart-info", chartStamp, "차트"], ["book-info", bookStamp, "호가"]]) {
    $(id).hidden = !!fresh(stamp);
    if (!$(id).hidden) $(id).textContent = failed
      ? label + " 데이터를 받지 못했습니다. 다시 연결하고 있습니다."
      : label + "를 불러오는 중입니다.";
  }
  for (const tile of tiles.values()) {
    tile.button.classList.toggle("stale", !!tile.stamp && !fresh(tile.stamp));
  }
  document.querySelector(".summary").classList.toggle("stale", !fresh(ticker));
  const stalePrice = !fresh(ticker) && !fresh(chartStamp);
  document.querySelector(".quote").classList.toggle("unavailable", stalePrice);
  $("last-price").classList.toggle("unavailable", stalePrice);
  document.querySelector(".legend").classList.toggle("unavailable", !fresh(chartStamp));
  document.querySelector(".balance").classList.toggle("stale", !fresh(bookStamp));
  if (stalePrice) document.title = coin + "/USDT · 트레이딩 봇";
}

function switchInterval() {
  historyFeed?.abort();
  historyFeed = new AbortController();
  chartStamp = undefined;
  startedMs = Date.now();
  chart.clear(coin, interval, price, coins[coin].price);
  updateStatus();
  watchCandles(historyFeed.signal, coin + "USDT", interval, (data, full, live) => {
    chartStamp = { ms: Date.now(), live };
    chart.render(data, full);
    const tickerMs = tiles.get(coin + "USDT").stamp?.ms ?? 0;
    if (live || lastPrice == null || chartStamp.ms - tickerMs > 4000) showPrice(data.at(-1).close);
    if (!$("chart-info").hidden) updateStatus();
  });
}

function switchCoin(base) {
  book?.abort();
  book = new AbortController();
  coin = base;
  const symbol = coin + "USDT";
  const tile = tiles.get(symbol);
  select("markets", tile.button);
  price = tile.format;
  size = number(coins[coin].size);
  lastPrice = depth = bookStamp = chartStamp = undefined;
  direction = "";
  $("last-price").className = "";
  $("name").textContent = coins[coin].name;
  $("symbol").textContent = coin + "/USDT";
  document.title = coin + "/USDT · 트레이딩 봇";
  for (const label of document.querySelectorAll(".base")) label.textContent = "(" + coin + ")";
  for (const id of ["buy", "sell", "spread"]) $(id).textContent = "—";
  $("ratio").classList.remove("ready");
  $("asks").replaceChildren();
  $("bids").replaceChildren();
  showStats(tile.ticker);
  switchInterval();
  watchBook(book.signal, symbol, (data, live) => {
    bookStamp = { ms: Date.now(), live };
    depth = data;
    renderBook();
    if (!$("book-info").hidden) updateStatus();
  });
}

for (const [base, config] of Object.entries(coins)) {
  const button = $("tile").content.firstElementChild.cloneNode(true);
  button.querySelector("use").setAttribute("href", "coins.svg#" + base);
  button.querySelector("b").textContent = base;
  button.title = config.name + " · 24시간 등락률";
  button.onclick = () => {
    if (base !== coin) switchCoin(base);
  };
  $("markets").append(button);
  tiles.set(base + "USDT", { button, format: number(config.price) });
}

function connect() {
  markets?.abort();
  markets = new AbortController();
  watchMarkets(markets.signal, (symbol, ticker, live) => {
    const tile = tiles.get(symbol);
    tile.stamp = { ms: Date.now(), live };
    tile.ticker = ticker;
    if (symbol === coin + "USDT") showStats(ticker);
    else tile.button.querySelector("strong").textContent = tile.format(ticker.price);
    changeLabel(tile.button.querySelector(".change"), ticker.change);
    sparkline(tile);
  }, (symbol, points) => {
    const tile = tiles.get(symbol);
    tile.points = points;
    sparkline(tile);
  });
  switchCoin(coin);
}

for (const [group, action] of Object.entries({
  intervals: ({ interval: next }) => {
    if (interval === next) return;
    interval = next;
    switchInterval();
  },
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
  $("expand").title = $("expand").ariaLabel = expanded ? "차트 축소" : "차트 확대";
  for (const selector of ["header", "#markets", "#book", "footer"]) {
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
