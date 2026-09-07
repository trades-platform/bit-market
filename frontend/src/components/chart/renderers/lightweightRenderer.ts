import {
  BaselineSeries,
  createChart,
  CandlestickSeries,
  HistogramSeries,
  LineSeries,
  LineStyle,
  type IChartApi,
  type LineWidth,
  type Logical,
  type Time,
} from "lightweight-charts"
import type { ChartPayload, ChartRenderer, VisibleRange } from "../types"
import { currentTier } from "../../../composables/useViewportTier"

const UP_COLOR = "#ef5350"
const DOWN_COLOR = "#26a69a"
/** RS baseline series: the line is sign-colored above/below zero and each
 *  side carries a subtle gradient fill toward the baseline — native crossing
 *  geometry, no hand-rolled split series (an earlier mask-based split
 *  rendered spikes/gaps where the line oscillates around zero). */
const RS_ABOVE = "#FF1493"
const RS_BELOW = "#228B22"
const RS_ABOVE_FILL = (a: number) => `rgba(255,20,147,${a})`
const RS_BELOW_FILL = (a: number) => `rgba(34,139,34,${a})`

/** Convert a Lightweight Charts `Time` value to a `YYYY-MM-DD` string. */
function timeToDateString(t: Time | null): string | null {
  if (t == null) return null
  if (typeof t === "string") return t
  if (typeof t === "number") return new Date(t * 1000).toISOString().split("T")[0]
  const { year, month, day } = t
  const mm = String(month).padStart(2, "0")
  const dd = String(day).padStart(2, "0")
  return `${year}-${mm}-${dd}`
}

/** Parse a payload date string into a Lightweight Charts `Time`.
 *  Date-only ("YYYY-MM-DD") stays a business-day string; intraday
 *  ("YYYY-MM-DD HH:MM:SS") becomes a UTC unix timestamp so every bar has a
 *  unique, strictly-increasing value and the axis shows the original clock. */
function toTime(d: string): Time {
  const [datePart, timePart] = d.split(/[ T]/)
  if (!timePart) return datePart as Time
  const [y, mo, da] = datePart.split("-").map(Number)
  const [h, mi, s] = timePart.split(":").map(Number)
  return (Date.UTC(y, mo - 1, da, h, mi, s || 0) / 1000) as Time
}

/** Human label for a `Time`: date for daily bars, date + HH:MM for intraday. */
function formatTimeLabel(t: Time | null): string {
  if (t == null) return ""
  if (typeof t === "number") {
    const d = new Date(t * 1000)
    const p = (n: number) => String(n).padStart(2, "0")
    return `${d.getUTCFullYear()}-${p(d.getUTCMonth() + 1)}-${p(d.getUTCDate())} ${p(d.getUTCHours())}:${p(d.getUTCMinutes())}`
  }
  return timeToDateString(t) ?? ""
}

export function createLightweightRenderer(el: HTMLElement): ChartRenderer {
  // Phone-tier viewports get a smaller axis font (C) and a hidden static price
  // axis (D); recomputed if the viewport crosses the phone breakpoint while the
  // chart is mounted.
  let phone = currentTier() === "phone"
  // Render-scoped price precision, derived from the whole series each render so
  // the axis/badge width stays stable while panning (A).
  let pricePrecision = 2

  const chart: IChartApi = createChart(el, {
    width: el.clientWidth || 600,
    height: el.clientHeight || 400,
    // Smaller axis font so the left price column (auto-sized to the widest
    // label via measureText) takes less width, leaving more room for candles;
    // one step smaller again on phones.
    layout: { attributionLogo: false, fontSize: phone ? 9 : 10 },
    // Phone: hide the static price axis to reclaim the whole gutter for candles.
    // The candle last-price line plus a floating badge keep the level visible.
    leftPriceScale: { visible: !phone, borderVisible: false },
    rightPriceScale: { visible: false },
    timeScale: { borderVisible: false, timeVisible: false },
    // Single-finger horizontal drag pans the time axis on touch devices; keep
    // vertical touch drag off so page scrolling still works over the chart.
    handleScroll: { mouseWheel: true, pressedMouseMove: true, horzTouchDrag: true, vertTouchDrag: false },
    handleScale: { mouseWheel: true, pinch: true, axisPressedMouseMove: true, axisDoubleClickReset: true },
    grid: {
      vertLines: { color: "#f0f0f0" },
      horzLines: { color: "#f0f0f0" },
    },
  })

  let rangeCb: ((range: VisibleRange) => void) | null = null
  let brushActive = false
  let candleSeries: ReturnType<typeof chart.addSeries> | null = null
  let maSeriesMap: { label: string; color: string; series: ReturnType<typeof chart.addSeries> }[] = []
  // RS-pane series for the crosshair tooltip, labeled with the index name.
  let rsSeriesMap: { label: string; series: ReturnType<typeof chart.addSeries> }[] = []
  // RS pane corner host: a benchmark picker (select + save) pinned to the
  // pane's top-left — the pane has no title API, so it is an HTML overlay.
  let rsLabel: HTMLDivElement | null = null
  // Late-bound picker data: the catalogue arrives after the renderer mounts,
  // so setRsOptions stores it and the picker builds once both it and an RS
  // payload exist.
  let rsCatalogue: {
    options: { code: string; name: string }[]
    persistedDefault: string | null
  } | null = null
  let lastPayload: ChartPayload | null = null
  // Maps each bar's Time to the prior bar's close (前收盘价), so the crosshair
  // tooltip reports the day's change vs. the previous close rather than the
  // misleading intraday (close-open) body move. Rebuilt each render.
  let prevCloseByTime = new Map<Time, number | null>()

  // (A) Price labels use the magnitude-aware precision computed per render.
  function formatPrice(p: number): string {
    return p.toFixed(pricePrecision)
  }
  // (B) Compact volume labels in Chinese magnitude units so a high-volume
  // instrument does not widen the shared price-axis gutter.
  function formatVolume(v: number): string {
    const a = Math.abs(v)
    if (a >= 1e8) return `${(v / 1e8).toFixed(1)}亿`
    if (a >= 1e4) return `${(v / 1e4).toFixed(1)}万`
    return `${Math.round(v)}`
  }

  // Range stats tooltip (anchored near overlay)
  const rangeTooltip = document.createElement("div")
  rangeTooltip.style.cssText =
    "position:absolute;z-index:22;pointer-events:none;" +
    "font-size:12px;line-height:1.8;color:#333;background:rgba(255,255,255,0.7);" +
    "padding:6px 10px;border-radius:6px;box-shadow:0 2px 8px rgba(0,0,0,0.12);" +
    "display:none;white-space:nowrap;border:1px solid #2962FF;"
  el.appendChild(rangeTooltip)

  function hideRangeStats(): void {
    rangeTooltip.style.display = "none"
  }

  // Tooltip element
  const tooltip = document.createElement("div")
  tooltip.style.cssText =
    "position:absolute;z-index:20;pointer-events:none;" +
    "font-size:12px;line-height:1.8;color:#333;background:rgba(255,255,255,0.7);" +
    "padding:6px 10px;border-radius:6px;box-shadow:0 2px 8px rgba(0,0,0,0.12);" +
    "display:none;white-space:nowrap;border:1px solid #e0e0e0;"
  el.style.position = "relative"
  el.appendChild(tooltip)

  // (D) Last-price badge: when the static axis is hidden on phones, this
  // floating pill marks the latest close at its price level — the axis-off
  // safety net so the current level is never lost.
  const lastPriceBadge = document.createElement("div")
  lastPriceBadge.style.cssText =
    "position:absolute;z-index:21;pointer-events:none;left:4px;" +
    "font-size:11px;font-weight:600;color:#fff;padding:1px 6px;border-radius:4px;" +
    "display:none;white-space:nowrap;transform:translateY(-50%);"
  el.appendChild(lastPriceBadge)

  function updateLastPriceBadge(): void {
    if (!phone || !candleSeries || !lastPayload || lastPayload.close.length === 0) {
      lastPriceBadge.style.display = "none"
      return
    }
    const closes = lastPayload.close
    const last = closes[closes.length - 1]
    const y = candleSeries.priceToCoordinate(last as number)
    if (y == null) {
      lastPriceBadge.style.display = "none"
      return
    }
    const prev = closes.length > 1 ? closes[closes.length - 2] : last
    lastPriceBadge.style.background = last >= prev ? UP_COLOR : DOWN_COLOR
    lastPriceBadge.textContent = formatPrice(last as number)
    lastPriceBadge.style.top = `${y}px`
    lastPriceBadge.style.display = "block"
  }

  chart.subscribeCrosshairMove((param) => {
    if (brushActive) {
      tooltip.style.display = "none"
      return
    }
    if (!param.time || !param.point || !candleSeries) {
      tooltip.style.display = "none"
      return
    }
    const data = param.seriesData.get(candleSeries) as
      | { open: number; high: number; low: number; close: number }
      | undefined
    if (!data) {
      tooltip.style.display = "none"
      return
    }
    const dateStr = formatTimeLabel(param.time as Time)
    // 涨跌幅 is measured against the prior bar's close (前收盘价), not this
    // bar's open. (close-open)/open is just the intraday body move, which
    // misstates the day's real return whenever the open gaps off the prior
    // close (e.g. an ETF that gaps down -1.8% at the open and closes roughly
    // flat intraday would wrongly read near 0%). The first bar of the loaded
    // window has no in-payload prior close → shows no percent.
    const prevCloseRaw = prevCloseByTime.get(param.time as Time)
    const prevClose = typeof prevCloseRaw === "number" ? prevCloseRaw : null
    let chg: number | null
    let chgPct: string | null
    if (prevClose !== null && prevClose !== 0) {
      chg = data.close - prevClose
      chgPct = ((chg / prevClose) * 100).toFixed(2)
    } else {
      chg = null
      chgPct = null
    }
    const up = chg !== null && chg >= 0
    const color = chg === null ? "#666" : up ? UP_COLOR : DOWN_COLOR
    const chgSpan =
      chgPct === null
        ? `<span style="color:#999">—</span>`
        : `<span style="color:${color}">${up ? "+" : ""}${chgPct}%</span>`
    let maHtml = ""
    for (const { label, color: maColor, series } of maSeriesMap) {
      const maData = param.seriesData.get(series) as { value?: number } | undefined
      if (maData?.value != null) {
        maHtml += `<div><span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:${maColor};margin-right:4px;vertical-align:middle;"></span><span style="color:${maColor}">${label}</span> <b>${maData.value.toFixed(3)}</b></div>`
      }
    }
    let rsHtml = ""
    for (const { label, series } of rsSeriesMap) {
      const data = param.seriesData.get(series) as { value?: number } | undefined
      const value = data?.value
      if (value != null) {
        // Row color mirrors the sign colors the line itself wears above /
        // below the zero baseline (red = above its annual norm vs the index).
        const rsColor = value > 0 ? RS_ABOVE : RS_BELOW
        rsHtml += `<div><span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:${rsColor};margin-right:4px;vertical-align:middle;"></span><span style="color:${rsColor}">${label}</span> <b>${value.toFixed(2)}</b></div>`
      }
    }
    tooltip.innerHTML =
      `<div style="margin-bottom:2px;color:#666;font-weight:500">${dateStr}</div>` +
      `<div>开盘 <b>${data.open.toFixed(3)}</b></div>` +
      `<div>最高 <b>${data.high.toFixed(3)}</b></div>` +
      `<div>最低 <b>${data.low.toFixed(3)}</b></div>` +
      `<div>收盘 <b style="color:${color}">${data.close.toFixed(3)}</b> ${chgSpan}</div>` +
      maHtml +
      rsHtml
    // Position near the crosshair point
    const offsetX = 16
    const offsetY = 16
    let left = param.point.x + offsetX
    let top = param.point.y + offsetY
    // Prevent overflow on the right
    const tooltipWidth = tooltip.offsetWidth || 150
    if (left + tooltipWidth > el.clientWidth) {
      left = param.point.x - tooltipWidth - offsetX
    }
    // Prevent overflow at the bottom
    const tooltipHeight = tooltip.offsetHeight || 120
    if (top + tooltipHeight > el.clientHeight) {
      top = param.point.y - tooltipHeight - offsetY
    }
    tooltip.style.left = `${left}px`
    tooltip.style.top = `${top}px`
    tooltip.style.display = "block"
  })

  chart.timeScale().subscribeVisibleTimeRangeChange(() => {
    // Auto-scale shifts the last close's y as the visible range changes (e.g.
    // while panning), so keep the axis-off badge anchored to it.
    updateLastPriceBadge()
    if (!rangeCb || brushActive) return
    // Only emit visible range changes when not doing brush selection
  })

  // (C/D) Re-apply phone-tier options if the viewport crosses the 640px phone
  // breakpoint (e.g. rotating a phone into landscape) while the chart is mounted.
  const phoneMql =
    typeof window !== "undefined" && window.matchMedia
      ? window.matchMedia("(max-width: 639.98px)")
      : null
  function onPhoneChange(): void {
    const next = currentTier() === "phone"
    if (next === phone) return
    phone = next
    chart.applyOptions({
      layout: { fontSize: phone ? 9 : 10 },
      leftPriceScale: { visible: !phone },
    })
    if (lastPayload) render(lastPayload)
    else updateLastPriceBadge()
  }
  phoneMql?.addEventListener("change", onPhoneChange)

  function render(payload: ChartPayload): void {
    lastPayload = payload
    // (A) Magnitude-aware price precision from the WHOLE series, so the gutter
    // width and the last-price badge precision stay stable while panning.
    let maxPrice = 0
    for (const h of payload.high) {
      if (Number.isFinite(h)) {
        const a = Math.abs(h)
        if (a > maxPrice) maxPrice = a
      }
    }
    pricePrecision = maxPrice >= 1000 ? 1 : maxPrice >= 100 ? 2 : 3
    // Lightweight Charts has no `clear all series` call, so rebuild the chart by
    // removing every existing series before re-adding.
    for (const s of chart.panes().flatMap((p) => p.getSeries())) {
      chart.removeSeries(s)
    }

    // Intraday data carries a time-of-day; show it on the axis.
    const isIntraday = payload.dates.some((d) => d.includes(" ") || d.includes("T"))
    chart.applyOptions({ timeScale: { timeVisible: isIntraday, secondsVisible: false } })

    const times: Time[] = payload.dates.map((d) => toTime(d))

    // prevCloseByTime[i] = close[i-1] (前收盘价); the first bar has none.
    prevCloseByTime = new Map()
    for (let i = 0; i < times.length; i++) {
      prevCloseByTime.set(times[i], i > 0 ? payload.close[i - 1] : null)
    }

    const candles = chart.addSeries(CandlestickSeries, {
      upColor: UP_COLOR,
      downColor: DOWN_COLOR,
      borderUpColor: UP_COLOR,
      borderDownColor: DOWN_COLOR,
      wickUpColor: UP_COLOR,
      wickDownColor: DOWN_COLOR,
      priceScaleId: "left",
      // (A) Drives the price-axis tick labels with magnitude-aware precision.
      priceFormat: { type: "custom", formatter: formatPrice, minMove: Math.pow(10, -pricePrecision) },
    })
    candleSeries = candles
    candles.setData(
      payload.dates.map((_, i) => ({
        time: times[i],
        open: payload.open[i],
        high: payload.high[i],
        low: payload.low[i],
        close: payload.close[i],
      })),
    )

    const lineData = (col: string) =>
      (payload.indicators[col] ?? []).map((v, i) =>
        v == null ? { time: times[i] } : { time: times[i], value: v },
      )

    // Moving averages on the price pane.
    maSeriesMap = []
    rsSeriesMap = []
    for (const [key, cols] of Object.entries(payload.indicator_map)) {
      if (!key.startsWith("ma_")) continue
      const style = payload.indicator_styles?.[key]
      const series = chart.addSeries(LineSeries, {
        lineWidth: (style?.width ?? 1) as LineWidth,
        color: style?.color,
        priceLineVisible: false,
        priceScaleId: "left",
      })
      series.setData(lineData(cols[0]))
      const period = key.replace("ma_", "")
      maSeriesMap.push({ label: `MA${period}`, color: style?.color ?? "#999", series })
    }

    // Bollinger Bands on the price pane (dashed via the payload's style
    // contract — no renderer-side constant).
    if (payload.indicator_map.boll) {
      const bollStyle = payload.indicator_styles?.boll
      for (const col of payload.indicator_map.boll) {
        const series = chart.addSeries(LineSeries, {
          lineWidth: (bollStyle?.width ?? 1) as LineWidth,
          color: bollStyle?.color ?? "#FB8C00",
          lineStyle: bollStyle?.lineStyle === "dashed" ? LineStyle.Dashed : LineStyle.Solid,
          priceLineVisible: false,
          priceScaleId: "left",
        })
        series.setData(lineData(col))
      }
    }

    // Automatic trendline: red for rising support, green for falling
    // resistance (the payload style carries it); everything else fixed —
    // a break shows solely as the series stopping at its break bar.
    if (payload.indicator_map.trend_1) {
      const col = payload.indicator_map.trend_1[0]
      const meta = payload.trend_meta?.trend_1
      const style = payload.indicator_styles?.trend_1
      const series = chart.addSeries(LineSeries, {
        lineWidth: (style?.width ?? 2) as LineWidth,
        color: style?.color ?? (meta?.dir === "down" ? DOWN_COLOR : UP_COLOR),
        lineStyle: style?.lineStyle === "dashed" ? LineStyle.Dashed : LineStyle.Solid,
        priceLineVisible: false,
        lastValueVisible: false,
        priceScaleId: "left",
      })
      series.setData(lineData(col))
    }

    // Sub-panels (each in its own pane below the price pane).
    payload.sub_panels.forEach((panel, idx) => {
      const paneIndex = idx + 1
      if (panel === "volume") {
        const vol = chart.addSeries(
          HistogramSeries,
          {
            // (B) Compact 万/亿 volume labels keep the shared gutter narrow.
            priceFormat: { type: "custom", formatter: formatVolume, minMove: 1 },
            priceLineVisible: false,
            priceScaleId: "left",
          },
          paneIndex,
        )
        vol.setData(
          payload.volume.map((v, i) => ({
            time: times[i],
            value: v,
            color: payload.close[i] >= payload.open[i] ? UP_COLOR : DOWN_COLOR,
          })),
        )
      } else if (panel === "macd" && payload.indicator_map.macd) {
        const [line, signal, hist] = payload.indicator_map.macd
        const macdFastColor = payload.indicator_styles?.ma_20?.color ?? "#FF1493"
        const macdSlowColor = payload.indicator_styles?.ma_60?.color ?? "#228B22"
        const histSeries = chart.addSeries(
          HistogramSeries,
          { priceLineVisible: false, priceScaleId: "left" },
          paneIndex,
        )
        histSeries.setData(
          (payload.indicators[hist] ?? []).map((v, i) => ({
            time: times[i],
            value: v ?? 0,
            color: (v ?? 0) >= 0 ? UP_COLOR : DOWN_COLOR,
          })),
        )
        const lineSeries = chart.addSeries(
          LineSeries,
          { lineWidth: 1, color: macdFastColor, priceLineVisible: false, priceScaleId: "left" },
          paneIndex,
        )
        lineSeries.setData(lineData(line))
        const signalSeries = chart.addSeries(
          LineSeries,
          { lineWidth: 1, color: macdSlowColor, priceLineVisible: false, priceScaleId: "left" },
          paneIndex,
        )
        signalSeries.setData(lineData(signal))
      } else if (panel === "rs" && payload.indicator_map.rs) {
        // Relative-strength pane: a BaselineSeries per benchmark — the line
        // is sign-colored above/below the zero base and each side fades a
        // subtle fill toward it, so above/below reads without tracing the
        // axis; the solid zero rule stays the precise reference. The pane's
        // corner label and tooltip rows carry the index name.
        let first = true
        payload.indicator_map.rs.forEach((col) => {
          const code = col.replace(/^rs_/, "")
          const name = payload.rs_benchmark_names?.[col] ?? code
          const series = chart.addSeries(
            BaselineSeries,
            {
              baseValue: { type: "price", price: 0 },
              topLineColor: RS_ABOVE,
              topFillColor1: RS_ABOVE_FILL(0.12),
              topFillColor2: RS_ABOVE_FILL(0.04),
              bottomLineColor: RS_BELOW,
              bottomFillColor1: RS_BELOW_FILL(0.04),
              bottomFillColor2: RS_BELOW_FILL(0.12),
              priceLineVisible: false,
              priceScaleId: "left",
            },
            paneIndex,
          )
          series.setData(lineData(col))
          if (first) {
            series.createPriceLine({
              price: 0,
              color: "#374151",
              lineWidth: 2,
              lineStyle: LineStyle.Solid,
              axisLabelVisible: true,
            })
            first = false
          }
          rsSeriesMap.push({ label: `RS·${name}`, series })
        })
      }
    })

    chart.timeScale().fitContent()

    // Give the price pane more space, sub-panels (volume/macd) less
    const panes = chart.panes()
    if (panes.length > 1) {
      panes[0].setStretchFactor(3)
      for (let i = 1; i < panes.length; i++) {
        panes[i].setStretchFactor(1)
      }
    }

    // RS pane picker host ("[沪深300 ▾] [存]"), pinned to the pane's own
    // top-left. Pane heights are only final after the layout flush, so
    // positioning is deferred a frame (see positionRsLabel) instead of
    // reading possibly-stale getHeight()s. Without a catalogue the host
    // degrades to the plain index-name label.
    if (rsLabel) {
      rsLabel.remove()
      rsLabel = null
    }
    if (payload.indicator_map.rs?.length) {
      const rsKey =
        payload.indicator_map.rs.find((k) => k.startsWith("rs_")) ?? ""
      const current = rsKey.replace(/^rs_/, "")
      rsLabel = document.createElement("div")
      rsLabel.style.cssText =
        "position:absolute;left:46px;font-size:11px;font-weight:500;color:#6B7280;background:rgba(255,255,255,0.8);padding:1px 4px;border-radius:3px;z-index:4;pointer-events:none;"
      if (rsCatalogue?.options.length) {
        const select = document.createElement("select")
        select.style.cssText =
          "font-size:11px;color:#374151;border:1px solid #D1D5DB;border-radius:3px;padding:0 2px;background:transparent;max-width:9em;pointer-events:auto;"
        for (const opt of rsCatalogue.options) {
          const o = document.createElement("option")
          o.value = opt.code
          o.textContent = opt.name
          o.selected = opt.code === current
          select.appendChild(o)
        }
        select.addEventListener("change", () => {
          el.dispatchEvent(
            new CustomEvent("rs-benchmark-change", {
              detail: select.value,
              bubbles: true,
            }),
          )
        })
        rsLabel.appendChild(select)
        const save = document.createElement("button")
        save.type = "button"
        save.textContent = "存"
        save.title = "设为该股票的默认基准"
        save.style.cssText =
          "font-size:11px;color:#fff;background:#2563EB;border:none;border-radius:3px;padding:0 4px;margin-left:3px;cursor:pointer;pointer-events:auto;"
        save.disabled = current === rsCatalogue.persistedDefault
        save.addEventListener("click", () => {
          el.dispatchEvent(
            new CustomEvent("rs-default-set", {
              detail: select.value,
              bubbles: true,
            }),
          )
        })
        rsLabel.appendChild(save)
      } else {
        rsLabel.textContent = payload.rs_benchmark_names?.[rsKey] ?? current
      }
      el.appendChild(rsLabel)
      requestAnimationFrame(positionRsLabel)
    }

    updateLastPriceBadge()
  }

  function onVisibleRangeChange(cb: (range: VisibleRange) => void): void {
    rangeCb = cb
  }

  // --- Range selection with draggable edges ---
  let startX = 0
  let draggingEdge: "left" | "right" | "body" | null = null
  let dragStartMouseX = 0
  let dragStartLeft = 0
  let dragStartWidth = 0

  const overlay = document.createElement("div")
  overlay.style.cssText =
    "position:absolute;top:0;height:100%;background:rgba(41,98,255,0.08);border-left:1px solid #2962FF;border-right:1px solid #2962FF;pointer-events:none;display:none;z-index:10;"
  el.style.position = "relative"
  el.appendChild(overlay)

  // Left/right drag handles
  const handleStyle =
    "position:absolute;top:0;width:6px;height:100%;cursor:ew-resize;pointer-events:auto;z-index:11;"
  const leftHandle = document.createElement("div")
  leftHandle.style.cssText = handleStyle + "left:-3px;"
  overlay.appendChild(leftHandle)
  const rightHandle = document.createElement("div")
  rightHandle.style.cssText = handleStyle + "right:-3px;"
  overlay.appendChild(rightHandle)

  // Body drag handle (move entire range)
  const bodyHandle = document.createElement("div")
  bodyHandle.style.cssText =
    "position:absolute;top:0;left:6px;right:6px;height:100%;cursor:grab;pointer-events:auto;z-index:10;"
  overlay.appendChild(bodyHandle)

  /** Map a container-relative pixel X to a fractional (data) bar index.
   *  lightweight-charts' `coordinateToLogical` CEILs the float index internally,
   *  which biases the result toward higher indices. That off-by-one lands the
   *  selection window on the candles *next to* the visually selected ones —
   *  enough to flip the rise/fall sign near swing points, and enough to push the
   *  index past the last bar (so the tooltip never appears). We bypass it by
   *  interpolating linearly between two integer logical anchors, giving the exact
   *  float index; callers `Math.round` to snap to the nearest bar. */
  function xToFloatIndex(x: number): number | null {
    const ts = chart.timeScale()
    const n = lastPayload?.dates.length ?? 0
    if (n === 0) return null
    const vr = ts.getVisibleLogicalRange()
    if (!vr) return null
    // coordinateToLogical / logicalToCoordinate operate in PANE-relative pixels
    // (origin = right edge of the left price scale), but the overlay is laid out
    // in canvas-relative pixels (origin = outer `el` left edge). Without this
    // shift every computed index is offset right by priceScaleWidth/barSpacing,
    // landing the analyzed window on the bars to the RIGHT of the visual
    // selection — visibly correct box, wrong rise/fall number.
    const paneX = x - chart.priceScale("left").width()
    const i0 = Math.max(0, Math.min(n - 1, Math.floor(vr.from)))
    const i1 = Math.max(0, Math.min(n - 1, Math.ceil(vr.to)))
    const x0 = ts.logicalToCoordinate(i0 as Logical)
    const x1 = i0 < i1 ? ts.logicalToCoordinate(i1 as Logical) : null
    if (x0 == null || x1 == null || x1 === x0) return i0 // single visible bar
    return i0 + ((paneX - x0) / (x1 - x0)) * (i1 - i0)
  }

  /** Resolve the current overlay box to a clamped [start, end] bar span.
   *  A box that reaches into the price-scale gutter or the right whitespace is
   *  clamped to the data edge instead of being dropped, so any selection that
   *  visibly covers candles reports stats. Returns null only when the box sits
   *  entirely outside the data. */
  function currentSelectionIndices(): { start: number; end: number } | null {
    if (!lastPayload || lastPayload.dates.length === 0) return null
    const left = parseFloat(overlay.style.left)
    const width = parseFloat(overlay.style.width)
    if (!isFinite(left) || !isFinite(width) || width <= 0) return null
    const fStart = xToFloatIndex(left)
    const fEnd = xToFloatIndex(left + width)
    if (fStart == null || fEnd == null) return null
    let start = Math.round(fStart)
    let end = Math.round(fEnd)
    if (start > end) [start, end] = [end, start]
    const last = lastPayload.dates.length - 1
    if (end < 0 || start > last) return null // box entirely outside the data
    return { start: Math.max(0, start), end: Math.min(last, end) }
  }

  function showRangeStats(): void {
    const sel = currentSelectionIndices()
    if (!sel || !lastPayload) { rangeTooltip.style.display = "none"; return }
    const startIdx = sel.start
    const endIdx = sel.end
    const fromTime = lastPayload.dates[startIdx]
    const toTime = lastPayload.dates[endIdx]

    const closes = lastPayload.close.slice(startIdx, endIdx + 1)
    const highs = lastPayload.high.slice(startIdx, endIdx + 1)
    const lows = lastPayload.low.slice(startIdx, endIdx + 1)
    const firstClose = closes[0]
    const lastClose = closes[closes.length - 1]
    const high = Math.max(...highs)
    const low = Math.min(...lows)
    const chgPct = firstClose ? ((lastClose - firstClose) / firstClose) * 100 : 0
    const ampPct = low ? ((high - low) / low) * 100 : 0
    const avg = closes.reduce((a, b) => a + b, 0) / closes.length
    const chgColor = chgPct >= 0 ? UP_COLOR : DOWN_COLOR

    // Compact the range: stack start/end on two lines and drop seconds so the
    // full `from ~ to` timestamp pair doesn't make the tooltip span the chart.
    // Keep the date+HH:MM prefix regardless of separator/millisecond variants.
    const fmt = (s: string) =>
      /^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}/.test(s) ? s.slice(0, 16) : s

    rangeTooltip.innerHTML =
      `<div style="margin-bottom:2px;color:#2962FF;font-weight:500">起 ${fmt(fromTime)}</div>` +
      `<div style="margin-bottom:2px;color:#2962FF;font-weight:500">止 ${fmt(toTime)}</div>` +
      `<div>${closes.length} 根</div>` +
      `<div>涨跌 <b style="color:${chgColor}">${chgPct >= 0 ? "+" : ""}${chgPct.toFixed(2)}%</b></div>` +
      `<div>振幅 <b>${ampPct.toFixed(2)}%</b></div>` +
      `<div>最高 <b>${high.toFixed(3)}</b></div>` +
      `<div>最低 <b>${low.toFixed(3)}</b></div>` +
      `<div>均价 <b>${avg.toFixed(3)}</b></div>`

    // The selection overlay spans the full chart height, so the only way to
    // keep the tooltip from intersecting it is to sit beside its horizontal
    // span. Prefer the right side (matches reading direction), fall back to
    // the left, and only overlap when the selection covers (nearly) the whole
    // width — in which case clamp to whichever side has more room.
    const left = parseFloat(overlay.style.left)
    const width = parseFloat(overlay.style.width)
    const right = left + width
    const gap = 8
    const ttWidth = rangeTooltip.offsetWidth || 130
    const ttHeight = rangeTooltip.offsetHeight || 210
    let ttLeft: number
    if (right + gap + ttWidth <= el.clientWidth) {
      ttLeft = right + gap
    } else if (left - gap - ttWidth >= 0) {
      ttLeft = left - gap - ttWidth
    } else if (el.clientWidth - right >= left) {
      ttLeft = Math.min(el.clientWidth - ttWidth - 4, right + gap)
    } else {
      ttLeft = Math.max(4, left - gap - ttWidth)
    }
    let ttTop = (el.clientHeight - ttHeight) / 2
    ttTop = Math.max(4, Math.min(ttTop, el.clientHeight - ttHeight - 4))
    rangeTooltip.style.left = `${ttLeft}px`
    rangeTooltip.style.top = `${ttTop}px`
    rangeTooltip.style.display = "block"
  }

  function emitRange(): void {
    const sel = currentSelectionIndices()
    if (!sel || !lastPayload || !rangeCb) { hideRangeStats(); return }
    brushActive = true
    rangeCb({ from: lastPayload.dates[sel.start], to: lastPayload.dates[sel.end] })
    showRangeStats()
  }

  // Edge / body drag
  function onHandleDown(edge: "left" | "right" | "body") {
    return (e: MouseEvent) => {
      e.stopPropagation()
      e.preventDefault()
      draggingEdge = edge
      dragStartMouseX = e.clientX
      dragStartLeft = parseFloat(overlay.style.left)
      dragStartWidth = parseFloat(overlay.style.width)
      if (edge === "body") bodyHandle.style.cursor = "grabbing"
    }
  }
  leftHandle.addEventListener("mousedown", onHandleDown("left"))
  rightHandle.addEventListener("mousedown", onHandleDown("right"))
  bodyHandle.addEventListener("mousedown", onHandleDown("body"))

  function onDocMouseMove(e: MouseEvent): void {
    if (!draggingEdge) return
    const dx = e.clientX - dragStartMouseX
    if (draggingEdge === "left") {
      const newLeft = Math.max(0, dragStartLeft + dx)
      const newWidth = dragStartWidth - (newLeft - dragStartLeft)
      if (newWidth > 10) {
        overlay.style.left = `${newLeft}px`
        overlay.style.width = `${newWidth}px`
      }
    } else if (draggingEdge === "right") {
      const newWidth = Math.max(10, dragStartWidth + dx)
      overlay.style.width = `${newWidth}px`
    } else if (draggingEdge === "body") {
      const newLeft = Math.max(0, dragStartLeft + dx)
      overlay.style.left = `${newLeft}px`
    }
    showRangeStats() // live update while dragging an edge or the whole band
  }

  function onDocMouseUp(): void {
    if (!draggingEdge) return
    if (draggingEdge === "body") bodyHandle.style.cursor = "grab"
    draggingEdge = null
    emitRange()
  }

  document.addEventListener("mousemove", onDocMouseMove)
  document.addEventListener("mouseup", onDocMouseUp)

  // New selection — only show overlay after dragging > threshold
  const DRAG_THRESHOLD = 6
  let pendingSelect = false // mousedown happened, waiting to see if it's a drag
  let activeSelect = false  // drag exceeded threshold, actively drawing selection

  function elX(e: MouseEvent): number {
    return e.clientX - el.getBoundingClientRect().left
  }

  // Right button drives range selection. The browser context menu AND any
  // right-button mouse-gesture (e.g. "go back") must be suppressed so the
  // gesture only affects the chart. Cancel contextmenu, the non-primary
  // auxclick, and the right mousedown/mouseup default actions.
  function onContextMenu(e: MouseEvent): void {
    e.preventDefault()
  }
  function onAuxClick(e: MouseEvent): void {
    if (e.button === 2) e.preventDefault()
  }
  el.addEventListener("contextmenu", onContextMenu)
  el.addEventListener("auxclick", onAuxClick)

  function onSelectMouseDown(e: MouseEvent): void {
    // Left button is reserved for panning; only the right button selects.
    if (e.button !== 2 || draggingEdge) return
    e.preventDefault()
    pendingSelect = true
    activeSelect = false
    startX = elX(e)
    brushActive = false
  }

  function onSelectMouseMove(e: MouseEvent): void {
    if (!pendingSelect) return
    const currentX = elX(e)
    const dist = Math.abs(currentX - startX)
    if (!activeSelect) {
      if (dist < DRAG_THRESHOLD) return
      // Threshold exceeded — start showing overlay
      activeSelect = true
      brushActive = true
      overlay.style.display = "block"
    }
    const left = Math.min(startX, currentX)
    const width = Math.abs(currentX - startX)
    overlay.style.left = `${left}px`
    overlay.style.width = `${width}px`
    showRangeStats() // live update while drawing the selection
  }

  function onSelectMouseUp(e: MouseEvent): void {
    // Cancel the right-button default action so a mouse-gesture engine cannot
    // commit a "back" navigation; do NOT stopPropagation, the document-level
    // mouseup must still run to reset any handle-drag state.
    if (e.button === 2) e.preventDefault()
    if (!pendingSelect) return
    pendingSelect = false
    if (!activeSelect) {
      // Click without meaningful drag: clear selection
      overlay.style.display = "none"
      brushActive = false
      hideRangeStats()
      if (rangeCb) rangeCb({ from: "", to: "" })
      return
    }
    activeSelect = false
    emitRange()
  }
  el.addEventListener("mousedown", onSelectMouseDown)
  el.addEventListener("mousemove", onSelectMouseMove)
  el.addEventListener("mouseup", onSelectMouseUp)

  // A plain left click on empty space clears an existing selection. Left-drag
  // still pans the chart, so only a click that stays within the drag threshold
  // (i.e. not a pan) clears. Handle/edge clicks set `draggingEdge` and stop
  // propagation, so they never reach this listener and won't clear the band.
  let leftDownX: number | null = null
  let leftMoved = false
  function onClearMouseDown(e: MouseEvent): void {
    if (e.button !== 0 || draggingEdge) return
    leftDownX = elX(e)
    leftMoved = false
  }
  function onClearMouseMove(e: MouseEvent): void {
    if (leftDownX == null) return
    if (Math.abs(elX(e) - leftDownX) > DRAG_THRESHOLD) leftMoved = true
  }
  function onClearMouseUp(e: MouseEvent): void {
    if (e.button !== 0) return
    const wasClick = leftDownX != null && !leftMoved
    leftDownX = null
    leftMoved = false
    if (!wasClick || draggingEdge || overlay.style.display === "none") return
    overlay.style.display = "none"
    brushActive = false
    hideRangeStats()
    if (rangeCb) rangeCb({ from: "", to: "" })
  }
  el.addEventListener("mousedown", onClearMouseDown)
  el.addEventListener("mousemove", onClearMouseMove)
  el.addEventListener("mouseup", onClearMouseUp)

  function highlightRange(from: string, to: string): void {
    chart.timeScale().setVisibleRange({ from: from as Time, to: to as Time })
  }

  function resize(): void {
    chart.resize(el.clientWidth || 600, el.clientHeight || 400)
    updateLastPriceBadge()
    requestAnimationFrame(positionRsLabel)
  }

  function positionRsLabel(): void {
    // Top offset = summed height of every pane above the RS pane (the last
    // one). Called after the layout settles and on resize, when those
    // heights are actually final.
    if (!rsLabel) return
    const panes = chart.panes()
    let paneTop = 0
    for (let i = 0; i < panes.length - 1; i++) paneTop += panes[i].getHeight()
    rsLabel.style.top = `${paneTop + 6}px`
  }

  function dispose(): void {
    phoneMql?.removeEventListener("change", onPhoneChange)
    document.removeEventListener("mousemove", onDocMouseMove)
    document.removeEventListener("mouseup", onDocMouseUp)
    el.removeEventListener("contextmenu", onContextMenu)
    el.removeEventListener("auxclick", onAuxClick)
    el.removeEventListener("mousedown", onSelectMouseDown)
    el.removeEventListener("mousemove", onSelectMouseMove)
    el.removeEventListener("mouseup", onSelectMouseUp)
    el.removeEventListener("mousedown", onClearMouseDown)
    el.removeEventListener("mousemove", onClearMouseMove)
    el.removeEventListener("mouseup", onClearMouseUp)
    // Remove the DOM nodes this renderer appended to the shared container so a
    // re-create (e.g. engine toggle) doesn't leave orphaned overlays/tooltips.
    overlay.remove()
    tooltip.remove()
    rangeTooltip.remove()
    rsLabel?.remove()
    rsLabel = null
    lastPriceBadge.remove()
    chart.remove()
  }

  function setRsOptions(catalogue: {
    options: { code: string; name: string }[]
    persistedDefault: string | null
  }): void {
    rsCatalogue = catalogue
    // The catalogue typically arrives after the first render; rebuild so the
    // plain-name label is replaced by the picker without waiting for the
    // next payload.
    if (lastPayload) render(lastPayload)
  }

  return {
    render,
    onVisibleRangeChange,
    highlightRange,
    resize,
    dispose,
    setRsOptions,
  }
}
