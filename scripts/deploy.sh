#!/usr/bin/env bash
#
# Deploy bit-market behind nginx + systemd.
#
# Topology:
#   nginx  : serves frontend/dist (SPA) and reverse-proxies /api/ -> uvicorn
#            (keep-alive both ways; idle timeouts ordered TUI 60s < nginx 120s
#            for clients, nginx 60s < uvicorn 75s upstream -- see the templates)
#   api    : uvicorn on 127.0.0.1:8000 (systemd: bit-market-api)
#   sched  : python -m app.scheduler, single instance (systemd: bit-market-scheduler)
#
# Commands:
#   bootstrap   First-time setup: build + install services + nginx + start.
#               Needs sudo. Run this once on a fresh host.
#   deploy      Routine redeploy: rebuild deps/frontend, restart services. (default)
#   build       Sync Python deps and build the frontend only.
#   services    (Re)install the systemd unit files. Needs sudo.
#   nginx       (Re)install the nginx site and reload. Needs sudo and
#               nginx >= 1.15.3; a site that fails `nginx -t` is rolled back.
#   restart     Restart the api + scheduler services.
#   status      Show service status.
#   logs        Tail the api + scheduler journals.
#
# Options (or env vars):
#   --domain <name>   server_name for nginx        (default: _   ; env DOMAIN)
#   --api-host <ip>   backend bind address         (default: 127.0.0.1; env API_HOST)
#   --api-port <p>    backend bind port            (default: 8000; env API_PORT)
#   --workers <n>     uvicorn worker count         (default: 1;    env WORKERS)
#   --user <name>     user the services run as     (default: current user; env RUN_USER)
#
# Pool sizing (env only): SCREENING_POOL (default: nproc) and SCAN_POOL
# (default: 1) are rendered into the unit files as SCREENING_MAX_WORKERS /
# SCAN_MAX_WORKERS. Memory caps (env only): API_MEM_HIGH/API_MEM_MAX and
# SCHED_MEM_HIGH/SCHED_MEM_MAX default to a fraction of installed RAM and may
# be overridden ("1G" style, or "infinity" to drop one). See the sizing block
# above ``render``.
#
# Examples:
#   scripts/deploy.sh bootstrap --domain market.example.com
#   scripts/deploy.sh deploy
#   scripts/deploy.sh build && sudo scripts/deploy.sh restart
#
# Upgrading (one time, existing deploys): keep-alive between nginx and uvicorn.
#   Both templates changed together: the API unit now runs uvicorn with
#   --timeout-keep-alive 75 and the nginx site pools upstream connections for
#   60s. `deploy` installs neither file, so run these in this order, passing the
#   SAME options/env as the original install (domain, api host/port, workers,
#   user, SCREENING_POOL/SCAN_POOL) -- the <...> below are placeholders:
#     scripts/deploy.sh deploy                        # build code + frontend
#     scripts/deploy.sh services <original options>   # re-render units, daemon-reload
#     scripts/deploy.sh restart                       # uvicorn picks up --timeout-keep-alive 75
#     scripts/deploy.sh nginx <original options>      # version check, nginx -t, reload
#   uvicorn's 75s must be live BEFORE nginx starts pooling for 60s; the other
#   way round, nginx would reuse connections uvicorn still closes after 5s.
#   Verify:
#     systemctl show -p ExecStart bit-market-api      # shows --timeout-keep-alive 75
#     sudo nginx -T | grep -A6 'upstream bit_market_api'

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$ROOT_DIR"

DOMAIN="${DOMAIN:-_}"
API_HOST="${API_HOST:-127.0.0.1}"
API_PORT="${API_PORT:-8000}"
# One API worker by default: each one costs ~275MB plus its own screening pool
# (SCREENING_POOL * ~187MB), and blocking work already runs off the event loop
# in the anyio threadpool / the screening process pool. See the pool sizing
# block below before raising this.
WORKERS="${WORKERS:-1}"
# When invoked via sudo, fall back to the real (pre-sudo) user, not root, so the
# services and the built venv are owned by an unprivileged account.
RUN_USER="${RUN_USER:-${SUDO_USER:-$(id -un)}}"

DEPLOY_DIR="$ROOT_DIR/deploy"
API_UNIT="bit-market-api.service"
SCHED_UNIT="bit-market-scheduler.service"

# Print the comment block at the top of this file (line 2 to the first
# non-comment line).
usage() { awk 'NR == 1 { next } /^#/ { sub(/^# ?/, ""); print; next } { exit }' "${BASH_SOURCE[0]}"; }

COMMAND="${1:-deploy}"
shift || true

while [[ $# -gt 0 ]]; do
  case "$1" in
    --domain) DOMAIN="${2:?--domain needs a value}"; shift ;;
    --domain=*) DOMAIN="${1#*=}" ;;
    --api-host) API_HOST="${2:?--api-host needs a value}"; shift ;;
    --api-host=*) API_HOST="${1#*=}" ;;
    --api-port) API_PORT="${2:?--api-port needs a value}"; shift ;;
    --api-port=*) API_PORT="${1#*=}" ;;
    --workers) WORKERS="${2:?--workers needs a value}"; shift ;;
    --workers=*) WORKERS="${1#*=}" ;;
    --user) RUN_USER="${2:?--user needs a value}"; shift ;;
    --user=*) RUN_USER="${1#*=}" ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 1 ;;
  esac
  shift
done

# Run a command as root when we are not already root.
SUDO=""
[[ "$(id -u)" -ne 0 ]] && SUDO="sudo"

need() { command -v "$1" >/dev/null 2>&1 || { echo "Error: '$1' not found in PATH." >&2; exit 1; }; }

# nginx config root; overridable only so the install step can be rehearsed
# against a scratch directory.
NGINX_DIR="${NGINX_DIR:-/etc/nginx}"
# The site template sets `keepalive_timeout` inside its `upstream` block, which
# nginx accepts from 1.15.3 on.
NGINX_MIN_VERSION="1.15.3"

# Size the CPU-bound process pools to the box they SHARE.
#
# Each uvicorn worker AND the scheduler build their own pool (settings
# ``screening_max_workers`` / ``scan_max_workers``, both "0 = auto"), and auto
# resolves to min(cpu, 8) -- the size of the WHOLE box -- because
# ``app/core/parallel.auto_workers`` cannot know how many sibling processes do
# the same. Measured on this codebase: a warm uvicorn/scheduler process is
# ~275MB and every pool worker ~187MB, so a default 2-core deploy adds up to
# ~1950MB across 9 processes and OOM-kills a 2GB box.
#
# WORKERS is the multiplier to cut, NOT the pool size: the pool is built per
# uvicorn worker, while the pool size is exactly what buys screening latency
# (POST /screening/run-batch). Leaving the whole box to the screening pool
# measures ~920MB across 4 processes WITH screening on every core.
CORES="$(nproc 2>/dev/null || echo 1)"
SCREENING_POOL="${SCREENING_POOL:-$CORES}"
# Background scans must neither duplicate that memory nor steal cores from an
# interactive screen. ``1`` means inline: both call sites skip the pool entirely
# and spawn no worker process at all (still off the event loop, via
# asyncio.to_thread).
SCAN_POOL="${SCAN_POOL:-1}"
if (( SCREENING_POOL < 1 )); then SCREENING_POOL=1; fi
if (( SCAN_POOL < 1 )); then SCAN_POOL=1; fi

# systemd memory caps, rendered as a fraction of INSTALLED RAM so they protect
# a small box without constraining a big one: past MemoryHigh the kernel
# reclaims just that service instead of pushing the box into swap; MemoryMax is
# the runaway backstop (SIGKILL, then Restart=always recovers in ~3s). On a big
# host the fractions land far above real usage, so the caps only ever bind on a
# runaway -- set any of them ("1G" style, or "infinity" to drop) to override.
MEM_TOTAL_MB="$(awk '/^MemTotal/ {print int($2/1024)}' /proc/meminfo)"
API_MEM_HIGH="${API_MEM_HIGH:-$((MEM_TOTAL_MB * 40 / 100))}M"
API_MEM_MAX="${API_MEM_MAX:-$((MEM_TOTAL_MB * 60 / 100))}M"
SCHED_MEM_HIGH="${SCHED_MEM_HIGH:-$((MEM_TOTAL_MB * 25 / 100))}M"
SCHED_MEM_MAX="${SCHED_MEM_MAX:-$((MEM_TOTAL_MB * 45 / 100))}M"

render() {
  # Substitute __PLACEHOLDERS__ in a template read from stdin.
  sed \
    -e "s|__ROOT__|$ROOT_DIR|g" \
    -e "s|__USER__|$RUN_USER|g" \
    -e "s|__DOMAIN__|$DOMAIN|g" \
    -e "s|__API_HOST__|$API_HOST|g" \
    -e "s|__API_PORT__|$API_PORT|g" \
    -e "s|__SCREENING_POOL__|$SCREENING_POOL|g" \
    -e "s|__SCAN_POOL__|$SCAN_POOL|g" \
    -e "s|__WORKERS__|$WORKERS|g" \
    -e "s|__API_MEM_HIGH__|$API_MEM_HIGH|g" \
    -e "s|__API_MEM_MAX__|$API_MEM_MAX|g" \
    -e "s|__SCHED_MEM_HIGH__|$SCHED_MEM_HIGH|g" \
    -e "s|__SCHED_MEM_MAX__|$SCHED_MEM_MAX|g"
}

# --- Steps ---------------------------------------------------------------

# Building as root creates root-owned .venv/node_modules that the unprivileged
# service user cannot use. Refuse and point at the correct invocation.
refuse_root_build() {
  if [[ "$(id -u)" -eq 0 ]]; then
    echo "Error: do not run '$COMMAND' as root/sudo." >&2
    echo "       Run it as your normal user; the script self-escalates with sudo" >&2
    echo "       only for the systemd and nginx steps. Example:" >&2
    echo "           scripts/deploy.sh $COMMAND" >&2
    exit 1
  fi
}

build_backend() {
  refuse_root_build
  need uv
  echo "==> Syncing Python runtime dependencies (uv sync) ..."
  uv sync
}

build_frontend() {
  local pm
  if command -v pnpm >/dev/null 2>&1; then pm="pnpm"
  elif command -v npm >/dev/null 2>&1; then pm="npm"
  else echo "Error: need pnpm or npm to build the frontend." >&2; exit 1; fi

  echo "==> Installing frontend dependencies ($pm) ..."
  if [[ "$pm" == "pnpm" ]]; then
    pnpm --dir "$ROOT_DIR/frontend" install --frozen-lockfile
    echo "==> Building frontend (vite build) ..."
    pnpm --dir "$ROOT_DIR/frontend" run build
  else
    npm --prefix "$ROOT_DIR/frontend" ci
    echo "==> Building frontend (vite build) ..."
    npm --prefix "$ROOT_DIR/frontend" run build
  fi
  echo "    Built -> $ROOT_DIR/frontend/dist"
}

install_services() {
  echo "==> Installing systemd units ..."
  render < "$DEPLOY_DIR/systemd/bit-market-api.service.template" \
    | $SUDO tee "/etc/systemd/system/$API_UNIT" >/dev/null
  render < "$DEPLOY_DIR/systemd/bit-market-scheduler.service.template" \
    | $SUDO tee "/etc/systemd/system/$SCHED_UNIT" >/dev/null
  $SUDO systemctl daemon-reload
  $SUDO systemctl enable "$API_UNIT" "$SCHED_UNIT"
  echo "    Installed $API_UNIT and $SCHED_UNIT (user=$RUN_USER)."
}

check_nginx_version() {
  local version
  version="$(nginx -v 2>&1 | sed -n 's|.*nginx/\([0-9][0-9.]*\).*|\1|p')"
  if [[ -z "$version" ]]; then
    echo "Error: could not read the nginx version from 'nginx -v'." >&2
    exit 1
  fi
  if [[ "$(printf '%s\n%s\n' "$NGINX_MIN_VERSION" "$version" | sort -V | head -n1)" != "$NGINX_MIN_VERSION" ]]; then
    echo "Error: nginx $version is too old; the bit-market site needs >= $NGINX_MIN_VERSION" >&2
    echo "       for 'keepalive_timeout' inside its 'upstream' block (see the comment" >&2
    echo "       there). Nothing was installed. Upgrade nginx first." >&2
    exit 1
  fi
}

install_nginx() {
  need nginx
  check_nginx_version
  echo "==> Installing nginx site (server_name=$DOMAIN) ..."
  local conf link="" backup="" had_link=0
  if [[ -d "$NGINX_DIR/sites-available" ]]; then
    conf="$NGINX_DIR/sites-available/bit-market.conf"
    link="$NGINX_DIR/sites-enabled/bit-market.conf"
    if [[ -L "$link" || -e "$link" ]]; then had_link=1; fi
  else
    conf="$NGINX_DIR/conf.d/bit-market.conf"
  fi
  # Keep the current site so a new one that fails `nginx -t` can be rolled
  # back instead of being left in the live config directory.
  if [[ -e "$conf" ]]; then
    backup="$(mktemp)"
    $SUDO cat "$conf" > "$backup"
  fi
  render < "$DEPLOY_DIR/nginx/bit-market.conf.template" | $SUDO tee "$conf" >/dev/null
  if [[ -n "$link" ]]; then
    $SUDO ln -sf "$conf" "$link"
  fi
  echo "    Wrote $conf"
  if ! $SUDO nginx -t; then
    if [[ -n "$backup" ]]; then
      $SUDO cp "$backup" "$conf"
      echo "Error: nginx -t failed; restored the previous $conf." >&2
    else
      $SUDO rm -f "$conf"
      if [[ -n "$link" && "$had_link" -eq 0 ]]; then
        $SUDO rm -f "$link"
      fi
      echo "Error: nginx -t failed; removed the new $conf." >&2
    fi
    rm -f "$backup"
    echo "       nginx was not reloaded." >&2
    exit 1
  fi
  rm -f "$backup"
  $SUDO systemctl reload nginx
  echo "    nginx reloaded."
  echo "    NOTE: nginx (www-data) must be able to read $ROOT_DIR/frontend/dist."
  echo "          If the repo lives under /home, grant traversal, e.g.:"
  echo "            chmod o+x $(dirname "$ROOT_DIR") $ROOT_DIR"
}

restart_services() {
  echo "==> Restarting services ..."
  $SUDO systemctl restart "$API_UNIT" "$SCHED_UNIT"
  sleep 1
  $SUDO systemctl --no-pager --lines=0 status "$API_UNIT" "$SCHED_UNIT" || true
}

show_status() {
  $SUDO systemctl --no-pager status "$API_UNIT" "$SCHED_UNIT" || true
}

show_logs() {
  $SUDO journalctl -u "$API_UNIT" -u "$SCHED_UNIT" -f -n 50
}

# --- Dispatch ------------------------------------------------------------

case "$COMMAND" in
  bootstrap)
    build_backend
    build_frontend
    install_services
    # Restart before nginx so uvicorn's keep-alive timeout is live before nginx
    # starts pooling upstream connections (see "Upgrading" above).
    restart_services
    install_nginx
    ;;
  deploy)
    build_backend
    build_frontend
    restart_services
    ;;
  build)    build_backend; build_frontend ;;
  services) install_services ;;
  nginx)    install_nginx ;;
  restart)  restart_services ;;
  status)   show_status ;;
  logs)     show_logs ;;
  -h|--help) usage ;;
  *) echo "Unknown command: $COMMAND" >&2; usage; exit 1 ;;
esac
