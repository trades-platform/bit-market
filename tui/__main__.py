"""Entry point: ``python -m tui``.

Loads configuration, wires market data (local-first with cloud fallback), opens
the cloud client and launches the Textual UI. On a configuration or credential
error it prints a clear message and exits non-zero without prompting.

``--state PATH`` (or the ``BITMARKET_TUI_STATE`` env var) points this instance at
its own UI-state file, so multiple TUI processes don't clobber one global
``tui_state.json``.
"""

from __future__ import annotations

import argparse
import sys

from tui.client import BitMarketClient
from tui.config import ConfigError, load_config, resolve_state_path
from tui.market import configure_client_market_data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tui", add_help=True)
    parser.add_argument(
        "--state",
        metavar="PATH",
        default=None,
        help="UI-state file to load at startup and save to during the session "
        "(overrides BITMARKET_TUI_STATE and the default tui_state.json).",
    )
    args = parser.parse_args(argv)

    try:
        config = load_config()
    except ConfigError as exc:
        print(f"配置错误: {exc}", file=sys.stderr)
        return 2

    configure_client_market_data(config)

    state_path = resolve_state_path(args.state)

    # Imported lazily so the heavy Textual dependency is only required to run the
    # UI, not to import the testable client core.
    from tui.app import run

    client = BitMarketClient(config.api_url, config.token)
    try:
        run(client, config, state_path)
    except KeyboardInterrupt:  # pragma: no cover
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
