"""bit-market portfolio TUI client.

A thin terminal client that reads the user's holdings and groups from the
bit-market cloud API (authenticated with a personal access token) and renders a
live watch table. Market data is served *local-first*: a locally configured
tickflow backend is tried before falling back to the cloud ``remote`` backend.

Only the :mod:`tui.app` module imports Textual; every other module is pure logic
so the client core can be unit-tested without a TTY or the UI dependency.
"""
