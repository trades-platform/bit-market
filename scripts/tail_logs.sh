#!/usr/bin/env bash
#
# Human-friendly viewer for the JSON logs written to data/app.log.
#
# The app logs structured JSON to a file (machine-parseable). This script turns
# that into readable, colorized one-liners and adds common troubleshooting
# filters, without changing the logging format.
#
# Examples:
#   scripts/tail_logs.sh                      # follow the log, pretty one-liners
#   scripts/tail_logs.sh -a                   # read the whole app.log, then exit
#   scripts/tail_logs.sh -n 200               # show last 200 lines, then exit
#   scripts/tail_logs.sh -l warning           # only WARNING and above
#   scripts/tail_logs.sh -e scheduler.        # only events starting with "scheduler."
#   scripts/tail_logs.sh -r 1a2b3c            # follow one request_id end to end
#   scripts/tail_logs.sh -g prewarm           # raw substring prefilter (fast)
#   scripts/tail_logs.sh --raw                # untouched JSON lines (pipe to your own jq)
#
set -euo pipefail

FILE="data/app.log"
FOLLOW=1
LINES=""
MIN_LEVEL=""
EVENT=""
REQUEST_ID=""
GREP=""
RAW=0

usage() {
  sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'
  exit "${1:-0}"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    -f|--file)    FILE="$2"; shift 2 ;;
    -n|--lines)   LINES="$2"; FOLLOW=0; shift 2 ;;
    -a|--all)     FOLLOW=0; shift ;;
    -l|--level)   MIN_LEVEL="$(echo "$2" | tr '[:upper:]' '[:lower:]')"; shift 2 ;;
    -e|--event)   EVENT="$2"; shift 2 ;;
    -r|--request) REQUEST_ID="$2"; shift 2 ;;
    -g|--grep)    GREP="$2"; shift 2 ;;
    --raw)        RAW=1; shift ;;
    -h|--help)    usage 0 ;;
    *) echo "unknown option: $1" >&2; usage 1 ;;
  esac
done

if [[ ! -f "$FILE" ]]; then
  echo "log file not found: $FILE" >&2
  echo "(set a path with -f, or check settings.log_file)" >&2
  exit 1
fi

if ! command -v jq >/dev/null 2>&1; then
  echo "jq is required. Install it: 'sudo apt install jq' or 'brew install jq'." >&2
  echo "Meanwhile, raw lines:" >&2
  if [[ "$FOLLOW" -eq 1 ]]; then exec tail -f "$FILE"; fi
  if [[ -n "$LINES" ]]; then exec tail -n "$LINES" "$FILE"; fi
  exec cat "$FILE"
fi

# Source stream: follow (default), last N lines, or the whole file.
emit_source() {
  if [[ "$FOLLOW" -eq 1 ]]; then
    tail -n 0 -f "$FILE"
  elif [[ -n "$LINES" ]]; then
    tail -n "$LINES" "$FILE"
  else
    cat "$FILE"
  fi
}

# Optional fast substring prefilter before jq parsing.
prefilter() {
  if [[ -n "$GREP" ]]; then grep --line-buffered -F "$GREP"; else cat; fi
}

if [[ "$RAW" -eq 1 ]]; then
  emit_source | prefilter
  exit 0
fi

# jq program: filter by level/event/request_id, then render a readable line.
# Levels ranked so -l warning shows warning+error+critical.
JQ_PROG='
  ( {trace:0, debug:1, info:2, warning:3, warn:3, error:4, critical:5, fatal:5} ) as $rank
  | ( $min | if . == "" then 0 else ($rank[.] // 0) end ) as $minlvl
  | select( ($rank[(.level // "info")] // 2) >= $minlvl )
  | select( $event == "" or ((.event // "") | startswith($event)) )
  | select( $rid   == "" or ((.request_id // "") == $rid) )
  | ( (.level // "info") | ascii_upcase ) as $lvl
  | ( {"DEBUG":"90","INFO":"36","WARNING":"33","ERROR":"31","CRITICAL":"41;97"}[$lvl] // "0" ) as $color
  | ( del(.timestamp,.level,.logger,.event,.request_id) ) as $extra
  | ( if ($extra | length) > 0 then "  " + ($extra | tojson) else "" end ) as $extrastr
  | ( if (.request_id // "") != "" then " (" + (.request_id|tostring) + ")" else "" end ) as $ridstr
  | ( (.timestamp // "")[0:23] | sub("T"; " ") ) as $ts
  | "\u001b[\($color)m\($ts) \($lvl)\u001b[0m "
    + "\u001b[1m\(.event // "")\u001b[0m"
    + "\u001b[90m\($ridstr)\u001b[0m"
    + "\u001b[2m\($extrastr)\u001b[0m"
'

emit_source \
  | prefilter \
  | jq -r --unbuffered \
      --arg min "$MIN_LEVEL" \
      --arg event "$EVENT" \
      --arg rid "$REQUEST_ID" \
      "$JQ_PROG"
