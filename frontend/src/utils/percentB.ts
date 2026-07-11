// Bollinger %B display coloring for screening tables.
//
// %B locates the close within its bands: <0 pierces the lower band, ~0.5 sits
// on the mid, >1 pierces the upper band. Rather than a red/green gradient, the
// screening cells use four discrete bands so the reading is legible at a glance:
//   %B < 0        broke the lower band   -> green
//   0   <= %B <0.5 lower half            -> blue
//   0.5 <= %B <0.8 upper half            -> orange
//   %B >= 0.8     near / over upper band -> red
export function percentBColorClass(v: number): string {
  if (v < 0) return "text-green-600"
  if (v < 0.5) return "text-blue-600"
  if (v < 0.8) return "text-orange-500"
  return "text-red-600"
}
