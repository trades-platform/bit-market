# Deployment Notes

Templates in this directory (`systemd/` and `nginx/`) are rendered by `scripts/deploy.sh`.

## Analytics Database (`data/analytics.db`)

- **Shared path across both services.** `bit-market-api.service` and `bit-market-scheduler.service`
  MUST resolve `ANALYTICS_DATABASE_URL` to the exact same file (verify that both startup logs print
  identical absolute paths under `analytics_db.init`). The analytics file MUST be distinct (both
  `realpath` and `(st_dev, st_ino)`) from `DATABASE_URL` and `RATE_LIMIT_DB_PATH` — alias errors
  refuse startup.
- **Online backup only.** Back up `data/analytics.db` with SQLite's online backup API so committed
  WAL frames are included:
  ```bash
  sqlite3 data/analytics.db ".backup /path/to/analytics-backup.db"
  ```
  Never copy the `.db` file directly while services are running. Before deleting `data/analytics.db`,
  stop both `bit-market-api` and `bit-market-scheduler`, and delete `-wal` and `-shm` together with
  the main file.
- **Downtime-only schema upgrades.** Only `init_analytics_db()` (holding `analytics.db.migrate.lock`)
  performs DDL, `PRAGMA user_version`, or `PRAGMA journal_mode=WAL`. Before deploying a release that
  bumps `ANALYTICS_SCHEMA_VERSION`, stop **all** old-version API and scheduler processes first, then
  start the new version. Older binaries encountering a newer `user_version` fail closed (`503`)
  without modifying the file.

## SQLite Version & Release Gate

Production hosts MUST provide a SQLite build with the WAL-reset fix (`sqlite.org/wal.html` §11):
`>= 3.51.3`, `3.50.x >= 3.50.7`, or `3.44.x >= 3.44.6`.

Run all release-gate checks on the deploy host using `__ROOT__/.venv/bin/python` (the exact
interpreter executed by the systemd units):

```bash
# 1. SQLite WAL-reset fix check (exit 0 required)
__ROOT__/.venv/bin/python -c "import sqlite3; v=tuple(map(int, sqlite3.sqlite_version.split('.'))); ok = v >= (3,51,3) or (3,50,7) <= v < (3,51,0) or (3,44,6) <= v < (3,45,0); print(sqlite3.sqlite_version, ok); raise SystemExit(0 if ok else 1)"

# 2. Verify SQLite accepts 900 bind parameters in a single INSERT
__ROOT__/.venv/bin/python -c "import sqlite3; c=sqlite3.connect(':memory:'); c.execute('CREATE TABLE t(a INT)'); c.execute('INSERT INTO t VALUES ' + ','.join(['(?)']*900), list(range(900))); print('900 bind params ok')"

# 3. Verify analytics query plans (no full table SCANs)
cd __ROOT__ && .venv/bin/python -m pytest -n0 tests/test_analytics_query_plans.py
```

## Authentication Notice (Post-Deploy Re-Login)

JWT access and refresh tokens bind `sid` to the non-reusable `users.subject_id` column and are
verified on both authenticated requests and `POST /api/v1/auth/refresh`. After upgrading from a
pre-`sid` release, all existing browser JWTs (including refresh tokens) are invalidated and users
must log in once. Personal access tokens (`bmpat_...`) are unaffected.
