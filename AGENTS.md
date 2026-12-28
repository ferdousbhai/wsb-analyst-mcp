# wsb-analyst-mcp

Stdio MCP server for reading WallStreetBets posts, comments, shared external links, and ApeWisdom trending US tickers.

## Commands

- `uv run python -m unittest discover -s tests -v` - run the test suite.
- `uv run python -m py_compile server.py tests/test_server.py` - verify syntax.
- `uvx ruff check server.py tests/test_server.py` - lint with Ruff.
- `uvx ty check --python .venv/bin/python server.py tests/test_server.py` - type-check with ty.

## Rules

- Keep runtime dependencies minimal (`mcp` + Python stdlib HTTP/SSL; no third-party HTTP/Reddit wrappers).
- Never follow redirects on authenticated requests, never log or return Reddit credentials, and keep all HTTP requests bounded by `HTTP_TIMEOUT` and rate-limit clamps.
- Log only to `stderr` so `stdio` MCP JSON-RPC traffic on `stdout` stays intact.
- Keep `README.md` tool parameters and prose clean (`slop-detector . --max-warnings=0`).
- Commit directly to `main`, push, and watch GitHub Actions until green.
