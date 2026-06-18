export interface StockQuote {
  symbol: string
  name: string
  price: number
  change: number
  changePercent: number
}

export const mockTopGainers: readonly StockQuote[] = Object.freeze([
  { symbol: "600519", name: "贵州茅台", price: 1756.0, change: 56.0, changePercent: 3.3 },
  { symbol: "300750", name: "宁德时代", price: 234.5, change: 12.8, changePercent: 5.77 },
  { symbol: "601318", name: "中国平安", price: 52.3, change: 2.1, changePercent: 4.18 },
  { symbol: "000858", name: "五粮液", price: 156.8, change: 5.2, changePercent: 3.43 },
  { symbol: "002594", name: "比亚迪", price: 312.0, change: 14.0, changePercent: 4.7 },
])

export const mockTopLosers: readonly StockQuote[] = Object.freeze([
  { symbol: "601012", name: "隆基绿能", price: 18.5, change: -1.2, changePercent: -6.09 },
  { symbol: "300059", name: "东方财富", price: 16.8, change: -0.9, changePercent: -5.08 },
  { symbol: "600036", name: "招商银行", price: 35.2, change: -1.5, changePercent: -4.09 },
  { symbol: "601166", name: "兴业银行", price: 19.8, change: -0.7, changePercent: -3.41 },
  { symbol: "000001", name: "平安银行", price: 12.5, change: -0.4, changePercent: -3.1 },
])
