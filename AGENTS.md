# Repository Guidelines

## Project Structure & Module Organization
- `src/myshopmadeeasy/` is the main package. Key areas include `ui/` (PyQt6 UI), `shopify/` (Shopify API interactions), `sync/` (sync and background workers), `db/` (database helpers), and `tools/` (utility scripts).
- Entry point: `src/myshopmadeeasy/main.py` initializes the Qt app and main window.
- Data lives under `data/` with environment-specific subfolders like `data/dev/` and `data/prod/`.
- Local/working DB artifacts may appear in the repo root (e.g., `mq.sqlite`); treat these as developer-local.

## Build, Test, and Development Commands
- `python -m venv .venv` and `source .venv/bin/activate` to create/activate a virtual environment.
- `pip install -e .` to install the package in editable mode.
- `pip install -r requirements-dev.txt` to install dev tooling (currently `pytest`).
- `python -m myshopmadeeasy.main` to run the desktop app (requires PyQt6).

## Coding Style & Naming Conventions
- Follow PEP 8 with 4-space indentation and `snake_case` for modules/functions; `CapWords` for classes.
- Keep UI classes in `ui/` and thread/worker logic in `sync/` to preserve separation of concerns.
- No formatter/linter is configured; keep diffs clean and consistent with surrounding code style.

## Testing Guidelines
- Testing uses `pytest` (listed in `requirements-dev.txt`).
- No tests are present yet. If you add tests, place them in `tests/` and name files `test_*.py`.
- Run all tests with `pytest`.

## Commit & Pull Request Guidelines
- Recent commit messages use short, imperative sentences (e.g., “Add .gitignore…”). Follow that pattern.
- PRs should include a clear description, reproducible steps, and screenshots for UI changes.
- Link related issues or tickets when applicable.

## Security & Configuration Tips
- Runtime config is loaded from `.env` via `src/myshopmadeeasy/config.py`.
- Required secrets include `MY_ADMIN_API_ACCESS_TOKEN` and `MY_SHOP_URL`; do not commit them.
- Default DB path is `data/dev/products.sqlite`, overridable with `DB_PATH`.
