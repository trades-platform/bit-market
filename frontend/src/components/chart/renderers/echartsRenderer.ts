import * as echarts from "echarts"
import type { ECharts } from "echarts"
import type { ChartPayload, ChartRenderer, VisibleRange } from "../types"
import { toDateString } from "../types"

const UP_COLOR = "#ef5350"
const DOWN_COLOR = "#26a69a"
/** RS lines are comparative (not 涨跌), so they use a distinct palette rather
 *  than the red/green convention; enough hues for all nine benchmarks. */
const RS_COLORS = [
  "#7C3AED", "#0EA5E9", "#F59E0B", "#10B981", "#EF4444",
  "#6366F1", "#14B8A6", "#EC4899", "#84CC16",
]

interface PanelLayout {
  /** grid top as a percentage string, e.g. "6%". */
  top: string
  height: string
}

/** Allocate vertical space: the price panel is weighted heavier than sub-panels. */
function layout(subPanelCount: number): PanelLayout[] {
  const usableTop = 6
  const usableBottom = 12
  const gap = 3
  const total = 100 - usableTop - usableBottom
  const weights = [3, ...Array<number>(subPanelCount).fill(1)]
  const weightSum = weights.reduce((a, b) => a + b, 0)
  const gapTotal = gap * subPanelCount
  const unit = (total - gapTotal) / weightSum

  const panels: PanelLayout[] = []
  let cursor = usableTop
  weights.forEach((w) => {
    const h = unit * w
    panels.push({ top: `${cursor.toFixed(2)}%`, height: `${h.toFixed(2)}%` })
    cursor += h + gap
  })
  return panels
}

export function createEchartsRenderer(el: HTMLElement): ChartRenderer {
  const chart: ECharts = echarts.init(el)
  let dates: string[] = []
  let rangeCb: ((range: VisibleRange) => void) | null = null

  function emitRange() {
    if (!rangeCb || dates.length === 0) return
    const option = chart.getOption() as { dataZoom?: { start?: number; end?: number }[] }
    const dz = option.dataZoom?.[0]
    const start = dz?.start ?? 0
    const end = dz?.end ?? 100
    const last = dates.length - 1
    const i0 = Math.round((start / 100) * last)
    const i1 = Math.round((end / 100) * last)
    rangeCb({ from: toDateString(dates[i0]), to: toDateString(dates[i1]) })
  }

  chart.on("datazoom", emitRange)

  // Brush selection: emit the selected date range for analysis and hide tooltip
  chart.on("brushEnd", (params: any) => {
    if (!rangeCb) return
    const areas = params.areas
    if (!areas || areas.length === 0) return
    const area = areas[0]
    if (!area.coordRange) return
    const [startIdx, endIdx] = area.coordRange
    const labels = dates.map(toDateString)
    if (startIdx >= 0 && endIdx < labels.length) {
      rangeCb({ from: labels[startIdx], to: labels[endIdx] })
      chart.setOption({ tooltip: { show: false } })
    }
  })

  // Restore tooltip when brush is cleared
  chart.on("brush", (params: any) => {
    const areas = params.areas
    if (!areas || areas.length === 0) {
      chart.setOption({ tooltip: { show: true } })
    }
  })

  function render(payload: ChartPayload): void {
    dates = payload.dates
    const panels = ["price", ...payload.sub_panels]
    const grids = layout(payload.sub_panels.length)

    const candleData = payload.dates.map((_, i) => [
      payload.open[i],
      payload.close[i],
      payload.low[i],
      payload.high[i],
    ])

    const series: echarts.SeriesOption[] = [
      {
        name: payload.symbol,
        type: "candlestick",
        data: candleData,
        xAxisIndex: 0,
        yAxisIndex: 0,
        itemStyle: {
          color: UP_COLOR,
          color0: DOWN_COLOR,
          borderColor: UP_COLOR,
          borderColor0: DOWN_COLOR,
        },
      },
    ]
    const legend: string[] = []

    // Moving averages (price panel overlays).
    for (const [key, cols] of Object.entries(payload.indicator_map)) {
      if (!key.startsWith("ma_")) continue
      const col = cols[0]
      const name = key.toUpperCase().replace("MA_", "MA")
      const style = payload.indicator_styles?.[key]
      legend.push(name)
      series.push({
        name,
        type: "line",
        data: payload.indicators[col] ?? [],
        xAxisIndex: 0,
        yAxisIndex: 0,
        smooth: true,
        showSymbol: false,
        lineStyle: { width: style?.width ?? 1, color: style?.color },
      })
    }

    // Bollinger Bands (price panel overlays).
    if (payload.indicator_map.boll) {
      const [upper, mid, lower] = payload.indicator_map.boll
      const bollStyle = payload.indicator_styles?.boll
      const bollColor = bollStyle?.color ?? "#FB8C00"
      const bollWidth = bollStyle?.width ?? 1
      const bands: [string, string][] = [
        ["BOLL UP", upper],
        ["BOLL MID", mid],
        ["BOLL LOW", lower],
      ]
      for (const [name, col] of bands) {
        legend.push(name)
        series.push({
          name,
          type: "line",
          data: payload.indicators[col] ?? [],
          xAxisIndex: 0,
          yAxisIndex: 0,
          showSymbol: false,
          lineStyle: { width: bollWidth, type: "dashed", color: bollColor },
        })
      }
    }

    // Sub-panels.
    payload.sub_panels.forEach((panel, idx) => {
      const gridIndex = idx + 1
      if (panel === "volume") {
        series.push({
          name: "Volume",
          type: "bar",
          data: payload.volume.map((v, i) => ({
            value: v,
            itemStyle: {
              color: payload.close[i] >= payload.open[i] ? UP_COLOR : DOWN_COLOR,
            },
          })),
          xAxisIndex: gridIndex,
          yAxisIndex: gridIndex,
        })
      } else if (panel === "macd" && payload.indicator_map.macd) {
        const [line, signal, hist] = payload.indicator_map.macd
        const macdFastColor = payload.indicator_styles?.ma_20?.color ?? "#FF1493"
        const macdSlowColor = payload.indicator_styles?.ma_60?.color ?? "#228B22"
        series.push(
          {
            name: "MACD",
            type: "line",
            data: payload.indicators[line] ?? [],
            xAxisIndex: gridIndex,
            yAxisIndex: gridIndex,
            showSymbol: false,
            lineStyle: { width: 1, color: macdFastColor },
          },
          {
            name: "Signal",
            type: "line",
            data: payload.indicators[signal] ?? [],
            xAxisIndex: gridIndex,
            yAxisIndex: gridIndex,
            showSymbol: false,
            lineStyle: { width: 1, color: macdSlowColor },
          },
          {
            name: "Hist",
            type: "bar",
            data: (payload.indicators[hist] ?? []).map((v) => ({
              value: v,
              itemStyle: { color: (v ?? 0) >= 0 ? UP_COLOR : DOWN_COLOR },
            })),
            xAxisIndex: gridIndex,
            yAxisIndex: gridIndex,
          },
        )
      } else if (panel === "rs" && payload.indicator_map.rs) {
        // Relative-strength pane: one line per benchmark, named after its
        // index ("沪深300·RS") so the legend says which index the RS is
        // based on; zero baseline on the first.
        payload.indicator_map.rs.forEach((col, i) => {
          const name = payload.rs_benchmark_names?.[col] ?? col.replace(/^rs_/, "")
          const legendName = `${name}·RS`
          legend.push(legendName)
          series.push({
            name: legendName,
            type: "line",
            data: payload.indicators[col] ?? [],
            xAxisIndex: gridIndex,
            yAxisIndex: gridIndex,
            showSymbol: false,
            connectNulls: true,
            lineStyle: { width: 1, color: RS_COLORS[i % RS_COLORS.length] },
            markLine:
              i === 0
                ? {
                    silent: true,
                    symbol: "none",
                    label: { formatter: "0" },
                    lineStyle: { type: "dashed", color: "#9CA3AF" },
                    data: [{ yAxis: 0 }],
                  }
                : undefined,
          })
        })
      }
    })

    const lastPanel = panels.length - 1
    const option: echarts.EChartsOption = {
      animation: false,
      legend: { data: legend, top: 0, type: "scroll" },
      tooltip: { trigger: "axis", axisPointer: { type: "cross" } },
      axisPointer: { link: [{ xAxisIndex: "all" }] },
      toolbox: {
        right: 16,
        top: 0,
        feature: {
          brush: { type: ["lineX", "clear"], title: { lineX: "区间选择", clear: "清除" } },
        },
      },
      brush: {
        toolbox: ["lineX", "clear"],
        xAxisIndex: 0,
        brushStyle: { color: "rgba(41, 98, 255, 0.08)", borderColor: "#2962FF", borderWidth: 1 },
      },
      grid: grids.map((g) => ({ left: 56, right: 16, top: g.top, height: g.height })),
      xAxis: panels.map((_, i) => ({
        type: "category" as const,
        gridIndex: i,
        data: payload.dates.map(toDateString),
        boundaryGap: true,
        axisLabel: { show: i === lastPanel },
        axisTick: { show: i === lastPanel },
        splitLine: { show: false },
      })),
      yAxis: panels.map((_, i) => ({
        type: "value" as const,
        gridIndex: i,
        scale: true,
        splitLine: { show: i === 0 },
      })),
      dataZoom: [
        {
          type: "inside",
          xAxisIndex: panels.map((_, i) => i),
          start: 60,
          end: 100,
        },
      ],
      series,
    }

    chart.setOption(option, true)
    emitRange()
  }

  function onVisibleRangeChange(cb: (range: VisibleRange) => void): void {
    rangeCb = cb
  }

  function highlightRange(from: string, to: string): void {
    if (dates.length === 0) return
    const labels = dates.map(toDateString)
    const fromIdx = labels.indexOf(from)
    const toIdx = labels.indexOf(to)
    if (fromIdx < 0 || toIdx < 0) return
    chart.setOption({
      series: [
        {
          markArea: {
            silent: true,
            itemStyle: { color: "rgba(41, 98, 255, 0.08)" },
            data: [[{ xAxis: labels[fromIdx] }, { xAxis: labels[toIdx] }]],
          },
        },
      ],
    })
  }

  function resize(): void {
    chart.resize()
  }

  function dispose(): void {
    chart.off("datazoom", emitRange)
    chart.dispose()
  }

  return { render, onVisibleRangeChange, highlightRange, resize, dispose }
}
