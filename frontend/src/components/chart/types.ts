// Engine-neutral contracts shared by the chart renderer.
// These mirror the backend `app/services/kline` Pydantic models so that a single
// payload drives the Lightweight Charts implementation.

export interface IndicatorStyle {
  color: string
  width: number
  lineStyle?: "solid" | "dashed"
}

export interface ChartPayload {
  symbol: string
  dates: string[]
  open: number[]
  high: number[]
  low: number[]
  close: number[]
  volume: number[]
  /** Indicator column name -> series values (null where undefined). */
  indicators: Record<string, (number | null)[]>
  /** Logical indicator key (e.g. `ma_20`, `boll`, `macd`) -> backend column names. */
  indicator_map: Record<string, string[]>
  /** Visual styles per indicator key. */
  indicator_styles: Record<string, IndicatorStyle>
  /** Ordered sub-panel ids below the price panel (e.g. `volume`, `macd`, `rs`). */
  sub_panels: string[]
  /** RS series column key (`rs_000300`) -> benchmark display name (沪深300). */
  rs_benchmark_names?: Record<string, string>
  /** Detected trendline metadata (`trend_1` = newest): direction + broken. */
  trend_meta?: Record<string, { dir: "up" | "down"; broken: boolean }>
}

export interface MaConfig {
  period: number
  color?: string
  width?: number
  enabled?: boolean
}

export interface BollConfig {
  enabled: boolean
  period: number
  std: number
  color?: string
  width?: number
}

export interface MacdConfig {
  enabled: boolean
  fast: number
  slow: number
  signal: number
}

export interface RsConfig {
  enabled: boolean
  /** Empty = server default resolution (the stock's persisted default benchmark). */
  benchmarks: string[]
  /** SMA window over the stock/benchmark ratio, in bars of the chart's
   *  interval; 0 = annual-equivalent auto (260 daily / 52 weekly / 12 monthly).
   *  The UI always sends 0 — an explicit window is an API-level capability. */
  window: number
}

export interface TrendConfig {
  enabled: boolean
}

export interface IndicatorConfig {
  ma: MaConfig[]
  boll: BollConfig
  macd: MacdConfig
  rs: RsConfig
  trend: TrendConfig
  volume: boolean
}

export interface RangeStats {
  start: string | null
  end: string | null
  count: number
  change_percent: number
  amplitude_percent: number
  average_price: number
  total_volume: number
  high: number
  low: number
}

/** Visible time window reported by a renderer, as `YYYY-MM-DD` date strings. */
export interface VisibleRange {
  from: string | null
  to: string | null
}

/**
 * The renderer contract implemented by `lightweightRenderer`, consumed by
 * `KLineChart.vue` behind this engine-neutral interface.
 */
export interface ChartRenderer {
  render(payload: ChartPayload): void
  onVisibleRangeChange(cb: (range: VisibleRange) => void): void
  highlightRange(from: string, to: string): void
  resize(): void
  dispose(): void
  /** Feed the RS pane's benchmark picker (options + the stock's persisted
   *  default). Optional and lightweight-only: the catalogue arrives after
   *  the renderer mounts, hence a setter rather than construction options. */
  setRsOptions?(catalogue: {
    options: { code: string; name: string }[]
    persistedDefault: string | null
  }): void
}

/** Normalise an ISO timestamp (or date) to a `YYYY-MM-DD` string. */
export function toDateString(iso: string): string {
  return iso.split("T")[0]
}

export const DEFAULT_MA_COLORS = ["#FF1493", "#228B22", "#FFD700", "#00CED1"]

export function defaultIndicatorConfig(): IndicatorConfig {
  return {
    ma: [
      { period: 20, color: DEFAULT_MA_COLORS[0], width: 1, enabled: true },
      { period: 60, color: DEFAULT_MA_COLORS[1], width: 1, enabled: true },
    ],
    boll: { enabled: false, period: 20, std: 2, color: "#FB8C00", width: 1 },
    macd: { enabled: false, fast: 12, slow: 26, signal: 9 },
    rs: { enabled: false, benchmarks: [], window: 0 },
    trend: { enabled: false },
    volume: true,
  }
}
