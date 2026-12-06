---
type: "Reference"
title: "Operations"
description: "CLI commands, scheduled scraping, testing, database validation, proxy config, deployment, CI/CD, and maintenance scripts for Kissaten."
---

# Operations

## CLI Commands

The CLI is built with Typer + Rich and lives in `src/kissaten/cli/main.py`. Invoke via `uv run python -m kissaten.cli.main <command>` or `kissaten <command>` (if installed).

### Scraping
| Command | Description |
|---|---|
| `scrape <scraper>` | Scrape a single roaster |
| `run-all-scrapers` | Scrape all available roasters (supports batch mode) |
| `list-scrapers` | List all registered scrapers with status |
| `test-scraper <scraper>` | Test a scraper without saving data |
| `test-scraper <scraper> --extract <index>` | Discover every product URL for the scraper, run full AI extraction on the 0-based product index, and save the result to a temp folder for inspection (requires `--api-key` or `GOOGLE_API_KEY` for AI-powered scrapers) |

### Database
| Command | Description |
|---|---|
| `serve` | Start the API server (add `--reload` for dev) |
| `dev` | Start API with auto-reload (add `--frontend` to also start frontend) |
| `refresh` | Load scraped JSON into DuckDB (`--incremental` for diff-based loading) |
| `validate-db` | Validate DuckDB integrity (volume drift, nulls, referential integrity, normalization, freshness, FTS divergence) |
| `stats` | Show database statistics |
| `cache-sync [--roaster <name>] [--verify]` | Mirror the local raw-page cache (`data/cache/roasters/`) to Cloudflare R2 with `rclone copy --immutable`; never `sync`/`--delete` (see [Page Cache Archive & Admin Viewer](page-cache-archive.md)) |
| `apply-review-decisions --from-db <path> [--data-dir data] [--dry-run] [--update-db]` | Apply admin product-review decisions from the frontend SQLite DB to the data layer (see [Tasting Kit Review Pipeline](tasting-kit-review-pipeline.md)) |
| `deduplicate-mappings [--dry-run]` | Collapse redundant case-variant duplicate entries in `varietal_mappings.json` and `processing_methods_mappings.json`; exits 1 when genuine conflicts (different canonicals) remain so CI cannot hide them (see [Name Mappings & Validation](../data/name-mappings.md)) |
| `deduplicate-tasting-notes [--dry-run\|--report <path>\|--apply]` | Regenerate `tasting_note_aliases.json` from `tasting_notes_categorized.csv` (read-time canonicalisation; raw rows kept — see [Name Mappings & Validation](../data/name-mappings.md)) |

### Batch Scraping Flags
```
kissaten run-all-scrapers --num-batches 16 --batch-index 0 --date 2024-01-15
```
- `--num-batches N` — Split scrapers into N chunks
- `--batch-index I` — Run chunk I (0-indexed)
- `--date YYYY-MM-DD` — Seed for deterministic shuffle (defaults to today UTC)
- `--no-refresh` — Skip auto `refresh --incremental` after batch
- `--no-validate` — Skip auto `validate-db` after batch

## Scheduled Scraping

See `docs/SCHEDULING.md` for full details.

### Default Schedule
16 hourly batches, 04:00–19:00 UTC. Each cron tick:
1. Filter scrapers by `--status available`
2. Shuffle with `random.Random(f"kissaten-{date}")` — deterministic per day, fresh each day
3. Pick the chunk for the batch index
4. Run scrapers sequentially (`--max-concurrent 1`)
5. Log per-scraper and run-level stats to Logfire
6. Run `kissaten refresh --incremental` as subprocess
7. Run `kissaten validate-db` as subprocess

Each tick's full trace (scrape → refresh → validate) shows as one timeline in Logfire.

### Cron Example (Compact)
```cron
0 4-19 * * * cd /srv/kissaten && /usr/local/bin/uv run kissaten run-all-scrapers --num-batches 16 --batch-index $((10#$(date +\%H) - 4)) >> /var/log/kissaten/scrape.log 2>&1
```

## Testing

See `docs/TESTING.md` for full reference.

### Test Database Isolation
- `tests/conftest.py` redirects `kissaten.api.db.conn` to a per-session temp DuckDB file via `KISSATEN_DATABASE_PATH` and `KISSATEN_USE_RW_DB=1`
- Safety guard in `src/kissaten/api/db.py` refuses to open production DBs without `KISSATEN_ALLOW_PRODUCTION_DB=1`
- The `kissaten refresh` CLI auto-sets the override

### Running Tests
```bash
uv run pytest -v                           # All tests
uv run pytest --cov=src/kissaten            # With coverage
uv run pytest tests/test_search_coffee_beans.py -v  # Specific file
uv run pytest -k "test_scraper" -v          # Pattern match
```

### Test Structure
```
tests/
├── conftest.py                      # Fixtures, DB isolation, test setup
├── test_search_coffee_beans.py      # Search functionality
├── test_security_hardening.py       # DuckDB security guard
├── test_safety_guard.py             # Production DB safety
├── test_beanconqueror_share.py      # BeanConqueror protobuf share
├── test_api_brew_assistant.py       # Brew assistant API
├── test_api_roasters.py             # Roasters API
├── test_incremental_updates.py      # Incremental DB loading
├── test_fts_feature.py              # Full-text search
├── test_stock_functionality.py      # Stock tracking
├── test_region_*.py                 # Region mapping consistency
├── test_varietal_mappings.py         # Varietal mapping validation
├── test_slugify_sync.py             # Slugify function consistency
├── test_origin_*.py                 # Origin hierarchy & search
├── test_tasting_note_*.py           # Tasting note categorization
├── test_proxy_configuration.py      # Proxy settings
└── unit/
    ├── test_shopify_scraper.py      # Shopify scraper unit tests
    ├── test_validation_gate.py     # AI validation gate
    ├── test_processing_method_mappings_validator.py
    ├── test_varietal_mappings_validator.py
    └── test_db_processing_mapping_case_insensitive.py
```

## Database Validation (`kissaten validate-db`)

Six check categories against `data/rw_kissaten.duckdb`:
1. **Volume drift** — Bean count vs last-known-good snapshot
2. **Required-field nulls** — Critical fields must not be null
3. **Referential integrity** — Foreign key consistency (origins ↔ beans ↔ roasters)
4. **Normalization invariants** — Price → price_usd conversion, currency_rates consistency
5. **24h freshness** — Data must be no more than 24 hours stale
6. **FTS index divergence** — FTS index must match base table row counts

Exits 1 on any failure, preventing promotion of rw DB to production.

## Scraping env-var gotcha

`src/kissaten/cli/main.py:31` calls `dotenv.load_dotenv()` with `override=False`. If a parent shell exports any `.env` key to an empty string — e.g. `export LOGFIRE_TOKEN="${LOGFIRE_TOKEN:-}"` in a wrapper script — the CLI fails at import time with `LogfireConfigError: Hey, looks like you don't have Pydantic Logfire configured yet`, even though `.env` has the token. The error message points at `.env`, but `.env` is fine; the empty shell value is shadowing it.

**Rule for any wrapper script that spawns `kissaten`**: `unset` the `.env` keys first, rather than exporting a default:

```bash
unset LOGFIRE_TOKEN GOOGLE_API_KEY
uv run kissaten scrape <slug>
```

Never write `export VAR="${VAR:-}"` — the empty default is exported and wins over `.env`. The same trap applies to `OPENEXCHANGERATES_APP_ID`, `OPENCAGE_API_KEY`, `HF_TOKEN`, `JINA_API_KEY`, and any other key in `.env`. The fix is identical for all of them.

## Proxy Configuration

See `docs/PROXY_CONFIGURATION.md`. Set in `.env`:
```bash
HTTP_PROXY=http://proxy.example.com:8080
HTTPS_PROXY=https://proxy.example.com:8443
```
Both the curl_cffi-backed scraper shim (`src/kissaten/scrapers/_curl_http.py`) and Playwright (JS-heavy sites) use configured proxies. HTTPS_PROXY is preferred when both are set. Bare `httpx` is still used by the API/services layer (`api/podcast_db.py`, `api/fx.py`, `services/geocoding.py`) — only the scrapers were swapped to curl_cffi, see [curl_cffi Swap — 2026-08](curl-cffi-swap-2026-08.md).

## Deployment

### Backend
- Production: `uv run python -m kissaten.cli.main serve --workers 4`
- systemd service behind nginx reverse proxy
- DuckDB files: `data/kissaten.duckdb` (read-only, served) and `data/rw_kissaten.duckdb` (read-write, refreshed by cron)
- **Low-memory VPS**: The read-write DuckDB connection sets `preserve_insertion_order = false` to reduce memory pressure during `refresh` on low-memory systems. The `load_coffee_data` function also uses an explicit `columns=` schema when reading JSON files, ensuring all fields are projected even when some JSON files are missing optional fields.

### Frontend
- `cd frontend && bun run build` for production build
- Served via SvelteKit adapter

### Nginx
- Config in `nginx.kissaten.conf`
- Reverse proxies API (`/api/`) to FastAPI and serves static frontend

### Monitoring
- **Sentry**: Error tracking (frontend + backend, `SENTRY_DSN`)
- **Logfire**: Trace-level scraper observability with structured spans

## CI/CD

Two GitHub Actions workflows exist under `.github/workflows/`:
- `tests.yml` — Runs pytest with coverage on push/PR to `main`.
- `openwiki-update.yml` — Scheduled daily at 08:00 UTC (also `workflow_dispatch`); runs `openwiki code --update --print` and opens a PR with documentation changes.

## Maintenance Scripts (`scripts/`)

| Script | Purpose |
|---|---|
| `analyze_scraping_issues.py` | Diagnose scraping failures |
| `count_beans_from_json.py` | Count beans across all roaster data |
| `deduplicate_farms.py` | Farm name deduplication |
| `deduplicate_regions.py` | Region name deduplication |
| `fix_roaster_names.py` | Fix roaster name mismatches |
| `fix_tasting_notes.py` | Fix tasting note data |
| `get_blog_posts.py` | Scrape blog posts |
| `get_podcast_episodes.py` | Scrape podcast episodes |
| `get_wikidata_ids.py` | Fetch Wikidata IDs for entities |
| `scrape_coffee_varietals.py` | Scrape varietal reference data |
| `migrate_schema.py` | DuckDB schema migration |
| `migrate_elevation.py` | Elevation data migration |
| `ingest_podcasts.py` | Ingest podcast data |
| `capture_flavour_images.py` | Capture flavour images for UI |


## Data Hygiene: Tasting Notes Non-Flavour Audit

An audit of `tasting_notes_categorized.csv` and the bean JSON `tasting_notes` arrays found 76 non-flavour metadata tokens (numbers, times, places, varieties, processes, field labels) mis-tagged as flavour notes, affecting 50 bean files. See [Tasting Notes Non-Flavour Audit — 2026-08](tasting-notes-non-flavour-audit-2026-08.md) for the flagged-token list, DB findings, the dry-run strip plan, and recommended CSV follow-ups.

### Tasting Note Canonicalisation — 2026-10 (implemented 2026-12)

`tasting_notes_categorized.csv` had no canonicalisation layer, so plural and near-identical spellings of the same flavour each became their own primary key with their own bean count — `Raisin` vs `Raisins`, `Date` vs `Dates`, `Wine Gum` / `Winegum` / `Wine Gums`, `Blackcurrant` / `Black Currant` / `Black Currants`. Measured pre-fix: 301 plural groups (26 with conflicting categories) and 110 non-plural spelling groups across 5,377 CSV rows, plus ~4,333 live bean notes with no category row at all.

**The fix shipped in 2026-12**, and it is read-time only: a `normalize_tasting_note(VARCHAR) -> VARCHAR` DuckDB UDF (registered in `api/db.py`) backed by the checked-in `src/kissaten/database/tasting_note_aliases.json` asset. There is **no canonical-note column, no migration, and no bean-JSON rewrite**; `coffee_beans.tasting_notes` stays raw. The alias asset holds 479 aliases / 433 canonical groups / 99 category overrides / 0 kept-distinct groups, and `kissaten deduplicate-tasting-notes` regenerates it from the CSV. The 2026-12 categorisation run grew the CSV to 9,511 rows, which cut unmapped live notes from ~4,333 to **272**. See [Tasting Note Canonicalisation — 2026-10 (implemented 2026-12)](../data/tasting-note-dedup-plan-2026-10.md).

### Orphaned diffjson Cleanup — 2026-08

`logs/refresh.log` accumulates *"no matching bean found for URL"* skips whenever a `.diffjson` update references a product with no backing `*.json` bean (non-bean products, delisted items, or products that never produced a base json). 413 such orphaned `.diffjson` files across `data/roasters` were removed. See [Orphaned diffjson Cleanup — 2026-08](diffjson-orphan-cleanup-2026-08.md) for the selection criteria (scoped to paths the refresh log reported, not a broad filesystem sweep) and follow-up suggestions.
