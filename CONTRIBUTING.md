# Contributing to AI Usage Hub

Thank you for your interest in contributing to **AI Usage Hub**!

## Development Principles

1. **Zero Mandatory Pip Dependencies**: Core parsing (`engine.py`, `discovery.py`, `gemini_usage.py`, `compat.py`) and desktop hosts (`desktop_app.py`, `win_tray.py`) must run on standard Python **3.9+** using only the Python standard library.
2. **Strict Local Privacy**: Never transmit user prompts, file paths, account IDs, or credentials over the network. The only outbound request permitted is fetching the public OpenRouter model catalog (`https://openrouter.ai/api/v1/models`), which must be skipped when `AI_USAGE_HUB_OFFLINE=1`.
3. **Cross-Platform Parity**: File locking, atomic writes, and path discovery should work across **macOS**, **Windows**, and **Linux** via `compat.py` and `discovery.py`.

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

On macOS, also verify the Universal Cocoa menu bar build:

```bash
zsh build.sh
```

## Adding a New AI Tool Parser

1. Add configuration/log root discovery in `discovery.py` (supporting macOS, Windows `%APPDATA%`/`%LOCALAPPDATA%`, and Linux XDG roots).
2. Parse incremental token steps (`in` uncached input, `cr` cache read, `cw` cache write, `out` output/reasoning, `t` epoch timestamp, `m` model slug) and merge into `ledger_convs` inside `sync_ledger()` (`engine.py`) or a dedicated `<provider>_usage.py` module.
3. Register the short key and display label in `APP_LABELS` (`engine.py`) and `SCOPES` / `I18N` (`dashboard.html`).
4. Add regression tests under `tests/` using temporary directories (`tempfile.TemporaryDirectory`) without reading live host data.
