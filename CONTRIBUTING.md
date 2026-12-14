# Contributing

Thanks for helping. Reach is small on purpose: one dependency (aiohttp), files under 500 lines, and plain words in everything a person reads.

## Set up

```bash
git clone https://github.com/haykdevx/Reach && cd Reach
uv venv && uv pip install -e ".[dev]"     # or: python -m venv .venv && pip install -e ".[dev]"
pytest
```

Try it end to end with `reach up`, then `reach connect test` and point an MCP app at it.

## Where things live

| Path | What |
|---|---|
| `src/reach/hub/` | the hub: API, approvals, the record (SQLite) |
| `src/reach/agent/` | the agent on each PC: tools (`actions.py`) and undo (`snapshots.py`) |
| `src/reach/connector.py` | `reach mcp`, the MCP server AI apps launch (standard library only) |
| `src/reach/web/` | the owner's page, no build step, no framework |
| `src/reach/cli.py`, `service.py` | the `reach` command |

## Rules for changes

- **Every change the AI can make must be undoable, or say clearly that it isn't.** A new tool that changes things needs an undo step in `snapshots.py` and a test that undoes it.
- **Undo never destroys.** Anything moved out of the way goes to undo-trash.
- **Apps can ask; only the owner decides.** New endpoints say who may call them, and there's a test that an app token is refused where it should be.
- **Text from the hub goes on the page with `textContent`**, never `innerHTML`.
- **Tests never touch the real machine:** use `tmp_path`; `conftest.py` blocks starting real services.
- Words a person reads (errors, the page, the CLI) are short, plain and say what to do next.

## Pull requests

Keep them focused, add tests, and run `pytest` before you open one. CI runs on Linux, macOS and Windows.
