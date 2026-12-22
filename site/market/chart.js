import { createChart, CandlestickSeries, HistogramSeries, AreaSeries, LineSeries }
  from "./vendor/lightweight-charts-5.4.0.js";

// 차트 라이브러리가 UTC 초로 그리는 축에만 한국 시간을 적용한다.
const time = (row) => row.timeMs / 1000 + 9 * 3600;
const color = (name) => getComputedStyle(document.documentElement).getPropertyValue("--" + name).trim();

export function average(rows, index, period) {
  if (index + 1 < period) return null;
  let sum = 0;
  for (let i = index + 1 - period; i <= index; i++) sum += rows[i].close;
  return sum / period;
}

export function createMarketChart() {
  const container = document.getElementById("chart");
  const chart = createChart(container, {
    autoSize: true,
    layout: { attributionLogo: false, fontSize: 11, panes: { enableResize: false } },
    localization: { locale: "ko-KR" },
    rightPriceScale: { borderVisible: false, entireTextOnly: true, scaleMargins: { top: 0.1, bottom: 0.08 } },
    timeScale: { borderVisible: false, timeVisible: true, rightOffset: 5, barSpacing: 9 },
    handleScroll: { vertTouchDrag: false },
    crosshair: { vertLine: { width: 1 }, horzLine: { width: 1 } },
  });
  const candles = chart.addSeries(CandlestickSeries, { borderVisible: false });
  const line = chart.addSeries(AreaSeries, { visible: false, lineWidth: 2 });
  const averages = [...document.querySelectorAll("#averages button")].map((button) => {
    const series = chart.addSeries(LineSeries, {
      lineWidth: 1, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false,
    });
    button.onclick = () => {
      const visible = button.getAttribute("aria-pressed") !== "true";
      button.setAttribute("aria-pressed", visible);
      series.applyOptions({ visible });
    };
    return { button, series, period: +button.dataset.period };
  });
  const volume = chart.addSeries(HistogramSeries, {
    priceFormat: { type: "volume" }, priceLineVisible: false, lastValueVisible: false,
  }, 1);
  volume.priceScale().applyOptions({ scaleMargins: { top: 0.32, bottom: 0.06 }, entireTextOnly: true });
  chart.panes()[0].setStretchFactor(4);
  chart.panes()[1].setStretchFactor(1);

  let rows = [], format, coin, hovered, up, down;
  const ohlc = document.getElementById("ohlc");
  const fields = [...ohlc.querySelectorAll("b")];
  function legend() {
    const index = hovered == null ? rows.length - 1 : rows.findIndex((row) => time(row) === hovered);
    const row = rows[index] ?? rows.at(-1);
    ohlc.className = !row ? "" : row.close >= row.open ? "up" : "down";
    ["open", "high", "low", "close"].forEach((key, i) => {
      fields[i].textContent = row ? format(row[key]) : "—";
    });
    for (const { button, period } of averages) {
      const value = average(rows, index < 0 ? rows.length - 1 : index, period);
      button.querySelector("b").textContent = value == null ? "—" : format(value);
    }
    document.getElementById("bar-volume").textContent = row ?
      row.volume.toLocaleString("en-US", { maximumFractionDigits: 3 }) + " " + coin : "—";
  }
  chart.subscribeCrosshairMove((event) => {
    hovered = event.time;
    legend();
  });

  function reset() {
    candles.priceScale().setAutoScale(true);
    volume.priceScale().setAutoScale(true);
    const scale = chart.timeScale();
    const barSpacing = container.clientWidth < 550 ? 7 : 9;
    scale.applyOptions({ barSpacing, rightOffset: 5 });
    // 상장 이후 월봉이 몇 개 없는 종목도 차트 폭을 채운다.
    if (rows.length && (rows.length + 5) * barSpacing < scale.width()) scale.fitContent();
    else scale.scrollToPosition(5, false);
  }
  function draw(full) {
    function paint(series, point) {
      if (full) series.setData(rows.map(point));
      else series.update(point(rows.at(-1), rows.length - 1));
    }
    paint(candles, (row) => ({ time: time(row), open: row.open, high: row.high, low: row.low, close: row.close }));
    paint(line, (row) => ({ time: time(row), value: row.close }));
    paint(volume, (row) => ({
      time: time(row), value: row.volume, color: (row.close >= row.open ? up : down) + "99",
    }));
    for (const { series, period } of averages) {
      paint(series, (row, i) => {
        const value = average(rows, i, period);
        return value == null ? { time: time(row) } : { time: time(row), value };
      });
    }
    legend();
  }
  function theme() {
    up = color("up");
    down = color("down");
    const grid = { color: color("grid") };
    const accent = color("accent");
    chart.applyOptions({
      layout: {
        background: { color: color("panel") }, textColor: color("muted"),
        panes: { separatorColor: color("stroke") },
      },
      grid: { vertLines: grid, horzLines: grid },
    });
    candles.applyOptions({ upColor: up, wickUpColor: up, downColor: down, wickDownColor: down });
    line.applyOptions({ lineColor: accent, topColor: accent + "4d", bottomColor: accent + "03" });
    averages[0].series.applyOptions({ color: color("short") });
    averages[1].series.applyOptions({ color: color("long") });
    if (rows.length) draw(true);
  }
  theme();
  return {
    theme, reset,
    clear(base, interval, formatter, digits) {
      rows = [];
      hovered = undefined;
      format = formatter;
      coin = base;
      draw(true);
      const priceFormat = { type: "custom", minMove: 10 ** -digits, formatter };
      for (const series of [candles, line, ...averages.map((a) => a.series)]) {
        series.applyOptions({ priceFormat });
      }
      chart.applyOptions({
        localization: { dateFormat: interval === "1M" ? "yyyy-MM" : "yyyy-MM-dd" },
        timeScale: { timeVisible: interval.endsWith("m") || interval.endsWith("h") },
      });
    },
    render(data, full) {
      const initial = !rows.length;
      rows = data;
      draw(full);
      if (initial) reset();
    },
    style(type) {
      candles.applyOptions({ visible: type === "candles" });
      line.applyOptions({ visible: type === "line" });
    },
  };
}
