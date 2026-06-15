"""Entry point: ``python -m tui``.

Loads configuration, wires market data (local-first with cloud fallback), opens
the cloud client and launches the Textual UI. On a configuration or credential
error it prints a clear message and exits non-zero without prompting.
"""

from __future__ import annotations

import sys

from tui.client import BitMarketClient
from tui.config import ConfigError, load_config
from tui.market import configure_client_market_data


def main(argv: list[str] | None = None) -> int:
    try:
        config = load_config()
    except ConfigError as exc:
        print(f"配置错误: {exc}", file=sys.stderr)
        return 2

    configure_client_market_data(config)

    # Imported lazily so the heavy Textual dependency is only required to run the
    # UI, not to import the testable client core.
    from tui.app import run

    client = BitMarketClient(config.api_url, config.token)
    try:
        run(client, config)
    except KeyboardInterrupt:  # pragma: no cover
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
