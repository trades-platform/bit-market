/** Display helpers for fund (ETF / LOF) names. */

/** Trailing fund-type marker carried by nearly every on-exchange fund name. */
const TRAILING_FUND_TYPE = /(ETF|LOF)$/

/**
 * Drop the trailing fund-type marker from a fund name for display.
 *
 * Practically every on-exchange fund name ends in `ETF` or `LOF` (81 of the 83
 * tracked names carry `ETF`), so in a column where every row is a fund the
 * marker carries no information and only widens the column: `法国ETF` and
 * `印度基金LOF` read just as clearly as `法国` and `印度基金`. Only a trailing
 * marker is stripped, and a name consisting of nothing else is left intact.
 * The full name is kept in the cell's tooltip and everywhere off the table.
 */
export function shortFundName(name: string): string {
  return name.replace(TRAILING_FUND_TYPE, "") || name
}
