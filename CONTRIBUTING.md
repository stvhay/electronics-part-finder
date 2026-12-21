# Contributing to `electronics-part-finder`

Thank you for helping improve `electronics-part-finder` (`epf` / `epf-mcp`).

## Development Setup

Requires Python 3.12+ and [`uv`](https://docs.astral.sh/uv/):

```bash
git clone https://github.com/stvhay/electronics-part-finder.git
cd electronics-part-finder
uv sync --dev
```

## Verification Checks

Run the full offline verification suite before opening a pull request:

```bash
uv run --python 3.12 ruff check src tests spikes/s1_digikey/leak_scan.py
uv run --python 3.12 ruff format --check src tests spikes/s1_digikey/leak_scan.py
uv run --python 3.12 mypy src tests
uv run --python 3.12 pytest -o addopts=""
uv run --python 3.12 python spikes/s1_digikey/leak_scan.py --ci
uv build
```

Live distributor smoke tests (`@pytest.mark.live`) are skipped by default and require explicit opt-in (`EPF_RUN_LIVE_TESTS=1` and your own API keys).

## Repository Conventions

- **Shared service layer:** Keep business logic, SQL, and HTTP calls in `src/epf/{core,sourcing,silicon_truth,openness,bom}/`; keep `cli/` and `mcp/` thin and parity-tested.
- **Provider-neutral naming:** Do not leak distributor names into core schemas, table names, CLI root groups, or `EPF_*` configuration paths.
- **Type safety:** `mypy` runs in `strict = true` mode with the Pydantic v2 plugin.
- **Commit style:** Use clear conventional commits (e.g., `feat(bom): ...`, `fix(mcp): ...`, `docs: ...`). Signed commits are encouraged.

## Fixture, Secret & NDA Hygiene

- **Never** commit API keys, bearer tokens, `.env` files, UUIDs from live accounts, emails, or user-specific absolute home directory paths (macOS/Linux/Windows).
- Sanitize all HTTP, PDF, BSDL, IBIS, and pinmux fixtures and verify with `spikes/s1_digikey/leak_scan.py` (CI runs `--ci`; contributors with a local `dev-pass` store can run without `--ci` for exact-value checks).
- Never commit NDA datasheets or `.epf/` project overlays.

## Licensing

By contributing to this repository, you agree that your contributions will be licensed under the **GNU Affero General Public License v3.0 or later (`AGPL-3.0-or-later`)** — see [LICENSE](LICENSE).
