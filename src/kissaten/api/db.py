import csv
import glob
import hashlib
import json
import logging
import os
import re
import unicodedata
import urllib.parse
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import duckdb
from rich.console import Console

from kissaten.ai.tasting_note_normalization import load_tasting_note_aliases, normalize_tasting_note
from kissaten.scrapers import get_registry

# Initialize Rich console for formatted output
console = Console(force_terminal=True)  # force_terminal ensures progress bars work in subprocess

logger = logging.getLogger(__name__)


# Project root (parent of src/) and the canonical protected databases.
# ``kissaten.duckdb`` is the production read-only API database.
# ``rw_kissaten.duckdb`` is the developer's working database written by
# ``kissaten refresh`` and read by ad-hoc analysis scripts.
# Both are protected from accidental overwrite by tests (see guard below).
_PROJECT_ROOT = Path(__file__).parent.parent.parent.parent
_PROTECTED_DB_NAMES = frozenset({"kissaten.duckdb", "rw_kissaten.duckdb"})

# Opt-in env var to bypass the production-DB safety guard. The CLI refresh
# command sets this automatically because writing to rw_kissaten.duckdb is
# its entire purpose. One-off scripts that need to point kissaten.api.db at
# a real DB must set it themselves.
_ALLOW_PRODUCTION_DB_ENV = "KISSATEN_ALLOW_PRODUCTION_DB"


def _project_data_dir() -> Path:
    """Absolute path to the project ``data/`` directory."""
    return _PROJECT_ROOT / "data"


def _is_writable_config(config: dict) -> bool:
    """Return True if a DuckDB config permits writes to the local filesystem.

    A config is "writable" in the safety-guard sense when it does not disable
    external access. The API server uses ``{"enable_external_access": False}``
    so that DuckDB refuses ``read_csv``/``COPY TO`` against the filesystem;
    the refresh CLI and the test suite use the permissive default ``{}``.
    """
    return config.get("enable_external_access", True) is not False


def _protected_db_paths() -> set[Path]:
    """Return the absolute paths of the databases protected by the safety guard."""
    return {_project_data_dir() / name for name in _PROTECTED_DB_NAMES}


def _check_production_db_guard(db_path: Path | str, config: dict) -> None:
    """Refuse to open a protected production DB unless the caller opts in.

    The guard fires only when:
      * the resolved path is one of the protected production DBs, AND
      * the connection config is the writable form (i.e. external access is
        not disabled), AND
      * ``KISSATEN_ALLOW_PRODUCTION_DB`` is not set to ``"1"``.

    The API server is unaffected: it opens ``kissaten.duckdb`` with the
    restrictive config, so the writable-config condition is false.
    """
    if os.environ.get(_ALLOW_PRODUCTION_DB_ENV) == "1":
        return
    if not _is_writable_config(config):
        return
    resolved = Path(db_path).resolve()
    protected = {p.resolve() for p in _protected_db_paths()}
    if resolved in protected:
        raise RuntimeError(
            f"Refusing to open protected database {resolved} with a writable "
            f"connection config. This usually means a test or script is "
            f"about to truncate or overwrite a real database. To opt in "
            f"explicitly, set the env var {_ALLOW_PRODUCTION_DB_ENV}=1. "
            f"See docs/TESTING.md for details."
        )


def _get_database_path():
    """Get the database path based on environment variable."""
    # Allow explicit database path override
    env_path = os.environ.get("KISSATEN_DATABASE_PATH")
    if env_path:
        return env_path

    # Select database based on environment variable
    # Use rw_kissaten.duckdb for refresh operations, kissaten.duckdb for API queries
    if os.environ.get("KISSATEN_USE_RW_DB") == "1":
        return _project_data_dir() / "rw_kissaten.duckdb"
    else:
        return _project_data_dir() / "kissaten.duckdb"


# Database connection - initialized at module load time.
#
# Two distinct modes, selected by KISSATEN_USE_RW_DB:
#
#   * rw mode (CLI refresh, tests): read-write connection with permissive
#     config so ``load_coffee_data`` can use DuckDB's read_json/glob. Runs
#     all ``ensure_*`` migrations.
#
#   * API mode (``kissaten serve``): read-only connection (``read_only=True``)
#     with the same permissive config (needed to LOAD the FTS extension into
#     the process — that is a process-local op, not a DB write), then
#     immediately hardened with ``enable_external_access = false``. Runs no
#     migrations: the production DB is produced by ``kissaten refresh``, which
#     already runs ``init_database()`` with the full migration set. Opening
#     read-only here is a defense-in-depth measure against the
#     ``cp rw_kissaten.duckdb kissaten.duckdb`` swap-while-running workflow:
#     a read-only process never creates a WAL, never dirties the buffer
#     pool, and therefore cannot corrupt the file when it shuts down. See
#     ``scripts/repro_duckdb_swap.py`` for the reproduction.
#
# Changing the formula below will break test_security_hardening.py's
# test_db_module_config_matches_use_rw_formula assertion, which deliberately
# pins this behaviour.
#
# The production DB safety guard (``_check_production_db_guard``) is satisfied
# by the API config (enable_external_access=False), so it remains the sole
# opt-in mechanism for tests / scripts targeting kissaten.duckdb.
_use_rw_db = os.environ.get("KISSATEN_USE_RW_DB") == "1"
_use_read_only = not _use_rw_db
_db_config = {} if _use_rw_db else {}
_guard_config = {} if _use_rw_db else {"enable_external_access": False}
_check_production_db_guard(_get_database_path(), _guard_config)


def _open_connection(config: dict) -> duckdb.DuckDBPyConnection:
    """Open the module-level DuckDB connection honouring the rw/API mode.

    DuckDB refuses to open a *missing* file with ``read_only=True``, so in
    API mode we first create an empty database via a short-lived read-write
    connection. This preserves the pre-read-only behaviour where
    ``kissaten serve`` on a fresh machine started against an empty DB.
    """
    db_path = Path(_get_database_path())
    if _use_read_only and not db_path.exists():
        logger.info(f"Database {db_path} does not exist; creating an empty one before opening read-only")
        duckdb.connect(str(db_path)).close()
    return duckdb.connect(str(db_path), read_only=_use_read_only, config=config)


conn = _open_connection(_db_config)

# For writable / CLI connection, apply memory optimizations to prevent Out of Memory errors on low-memory systems
if _use_rw_db:
    try:
        conn.execute("SET preserve_insertion_order = false;")
    except Exception as e:
        logger.warning(f"Failed to set preserve_insertion_order: {e}")
    _mem_limit = os.environ.get("KISSATEN_DUCKDB_MEMORY_LIMIT", "8GB")
    try:
        conn.execute(f"SET memory_limit = '{_mem_limit}';")
    except Exception as e:
        logger.warning(f"Failed to set memory_limit: {e}")

# For read-only API mode, cap DuckDB's buffer pool so it does not claim 80% of
# host RAM and push the process into swap, load the FTS extension, and then
# completely lock down external access.
# LOAD is process-local and works in read-only mode; INSTALL writes to
# ~/.duckdb/extensions (outside the DB) so it also works, but we swallow
# failures gracefully since the extension is usually pre-installed.
if not _use_rw_db:
    _api_mem_limit = os.environ.get("KISSATEN_API_DUCKDB_MEMORY_LIMIT", "512MB")
    try:
        conn.execute(f"SET memory_limit = '{_api_mem_limit}';")
    except duckdb.Error as e:
        logger.warning(f"Failed to set API memory_limit: {e}")
    _api_threads = os.environ.get("KISSATEN_API_DUCKDB_THREADS", "2")
    try:
        conn.execute(f"SET threads = {int(_api_threads)};")
    except (duckdb.Error, ValueError) as e:
        logger.warning(f"Failed to set API threads: {e}")
    try:
        conn.execute("LOAD fts;")
    except duckdb.Error:
        try:
            conn.execute("INSTALL fts; LOAD fts;")
        except duckdb.Error as e:
            logger.warning(f"Could not install/load FTS extension: {e}")
    try:
        conn.execute("SET enable_external_access = false;")
    except duckdb.Error as e:
        logger.warning(f"Could not lock down external access: {e}")

# Global region mappings cache
_region_mappings: dict[str, dict[str, Any]] = {}

# Structure: country_code -> region_slug -> normalized_farm_name -> canonical_farm_name
_farm_mappings: dict[str, dict[str, dict[str, str]]] = {}


def load_region_mappings():
    """Load region name mappings from JSON files."""
    global _region_mappings

    mapping_dir = Path(__file__).parent.parent / "database" / "region_mappings"
    if not mapping_dir.exists():
        logger.warning(f"Region mappings directory not found: {mapping_dir}")
        return

    # Load all country mapping files
    for mapping_file in mapping_dir.glob("*.json"):
        country_code = mapping_file.stem.upper()
        try:
            with open(mapping_file, encoding="utf-8") as f:
                country_mappings = json.load(f)
                _region_mappings[country_code] = country_mappings
                logger.info(f"Loaded {len(country_mappings)} region mappings for {country_code}")
        except Exception as e:
            logger.error(f"Error loading region mappings for {country_code}: {e}")


def load_farm_mappings():
    """Load farm name mappings from JSON file."""
    global _farm_mappings

    mapping_file = Path(__file__).parent.parent / "database" / "farm_mappings.json"
    if not mapping_file.exists():
        # It's okay if it doesn't exist yet, deduplication might not have run
        return

    try:
        with open(mapping_file, encoding="utf-8") as f:
            mappings_list = json.load(f)

        # Transform list to nested dict for fast lookup
        # country -> region -> normalized -> canonical
        count = 0
        for entry in mappings_list:
            country = entry["country"]
            region = entry["region"]
            canonical = entry["canonical_farm_name"]

            if country not in _farm_mappings:
                _farm_mappings[country] = {}
            if region not in _farm_mappings[country]:
                _farm_mappings[country][region] = {}

            # Note: We do NOT need to map canonical to itself for normalized lookup,
            # because the function returns the input if no match.
            # But we might want to map normalize_farm_name(canonical) -> canonical?

            # Support both normalized and original farm names in the mapping file
            # If original farm names are provided, normalize them on the fly
            names_to_map = []
            if "normalized_farm_names" in entry:
                names_to_map = entry["normalized_farm_names"]
            elif "original_farm_names" in entry:
                names_to_map = [normalize_farm_name(name) for name in entry["original_farm_names"]]

            # Map all variations to canonical
            for normalized in names_to_map:
                _farm_mappings[country][region][normalized] = canonical
                count += 1

        logger.info(f"Loaded {count} farm mappings from {mapping_file.name}")

    except Exception as e:
        logger.error(f"Error loading farm mappings: {e}")


def normalize_region_name(region: str) -> str:
    """Normalize region name for URL-friendly slugs."""
    if not region:
        return ""
    # Normalize unicode to decompose accents, then filter to ASCII
    nfkd_form = unicodedata.normalize("NFKD", region)
    ascii_only = nfkd_form.encode("ASCII", "ignore").decode("ASCII")
    # Convert to lowercase, replace spaces and special chars with hyphens (allowing hyphens)
    normalized = re.sub(r"[^a-zA-Z0-9\s-]", "", ascii_only.lower())
    normalized = re.sub(r"[\s-]+", "-", normalized.strip())
    return normalized


def normalize_farm_name(farm: str) -> str:
    """Normalize farm name for URL-friendly slugs."""
    if not farm:
        return ""
    # Normalize unicode to decompose accents, then filter to ASCII
    nfkd_form = unicodedata.normalize("NFKD", farm)
    ascii_only = nfkd_form.encode("ASCII", "ignore").decode("ASCII")
    # Convert to lowercase, replace spaces and special chars with hyphens (allowing hyphens)
    normalized = re.sub(r"[^a-zA-Z0-9\s-]", "", ascii_only.lower())
    normalized = re.sub(r"[\s-]+", "-", normalized.strip())
    return normalized


def normalize_process_name(process: str) -> str:
    """Normalize process name for URL-friendly slugs."""
    if not process:
        return ""
    # Normalize unicode to decompose accents, then filter to ASCII
    nfkd_form = unicodedata.normalize("NFKD", process)
    ascii_only = nfkd_form.encode("ASCII", "ignore").decode("ASCII")
    # Convert to lowercase, replace spaces and special chars with hyphens (allowing hyphens)
    normalized = re.sub(r"[^a-zA-Z0-9\s-]", "", ascii_only.lower())
    normalized = re.sub(r"[\s-]+", "-", normalized.strip())
    return normalized


def normalize_varietal_name(varietal: str) -> str:
    """Normalize varietal name for URL-friendly slugs."""
    if not varietal:
        return ""
    # Normalize unicode to decompose accents, then filter to ASCII
    nfkd_form = unicodedata.normalize("NFKD", varietal)
    ascii_only = nfkd_form.encode("ASCII", "ignore").decode("ASCII")
    # Convert to lowercase, replace spaces and special chars with hyphens (allowing hyphens)
    normalized = re.sub(r"[^a-zA-Z0-9\s-]", "", ascii_only.lower())
    normalized = re.sub(r"[\s-]+", "-", normalized.strip())
    return normalized


def get_canonical_state(country_code: str, region_name: str) -> str | None:
    """
    Get canonical state name for a region.

    Args:
        country_code: Two-letter ISO country code
        region_name: Original region name from data

    Returns:
        Canonical state name if mapping exists, otherwise original region name.
        Returns None for invalid/failed regions (preserves NULL in database).
    """
    # Handle None inputs
    if country_code is None or region_name is None:
        return None

    country_code = country_code.upper()

    if country_code not in _region_mappings:
        return region_name

    country_map = _region_mappings[country_code]

    if region_name in country_map:
        canonical = country_map[region_name].get("canonical_state")
        # If canonical_state is None (invalid/failed regions), return None
        # This allows filtering these regions in queries
        if canonical is None:
            return None
        return canonical

    return region_name


def get_canonical_farm(country_code: str, region_slug: str, farm_normalized: str) -> str:
    """
    Get canonical name for a farm based on deduplication mappings.

    Args:
        country_code: Two-letter ISO country code
        region_slug: Normalized region slug
        farm_normalized: Normalized farm name slug from database

    Returns:
        Canonical farm name (Display Name) if mapping exists, otherwise returns None (let caller handle fallback).
        Actually, for UDF usage it's better to return something consistently.
        BUT if we return original normalized slug, it looks ugly.
        If we return NULL, we can coalese in SQL.
        Let's return the input normalized name if no match found?
        No, user wants "Canonical Name". If no match, the canonical name IS the original name (from the row).
        But we don't have the original display name here, we only have farm_normalized.

        So:
        If match: return Canonical Display Name (e.g. "Quebraditas")
        If no match: return farm_normalized (e.g. "quebraditas")

        Ideally this function should be used as:
        COALESCE(get_canonical_farm(...), o.farm) -> Wait, o.farm is unnormalized.

        If I use this in GROUP BY, I want to group different physical rows together.
        GROUP BY get_canonical_farm(..., o.farm_normalized)

        If "quebraditas" and "finca-quebraditas" both map to "Quebraditas", then they group together.
        If "unknown-farm" doesn't map to anything, it returns "unknown-farm".
        Then in SELECT, I can select get_canonical_farm(...) as display_name.
        "unknown-farm" is ugly.

        Alternatively, passing the original name `o.farm` allows returning it as fallback.
        BUT `o.farm` has variations.
        So we definitely want to map based on `farm_normalized`.

        If we return None on no match, then:
        SELECT COALESCE(get_canonical_farm(..., o.farm_normalized), o.farm)
        This works perfectly! It preserves the original display name if no mapping exists.
    """
    if not farm_normalized:
        return None

    if not country_code or not region_slug:
        return None

    country_code = country_code.upper()

    if country_code in _farm_mappings:
        country_farms = _farm_mappings[country_code]
        if region_slug in country_farms:
            # Check for exact match on normalized key
            if farm_normalized in country_farms[region_slug]:
                return country_farms[region_slug][farm_normalized]

    return None


def _ensure_connection():
    """Ensure database connection is initialized (mainly for testing/explicit reconnection)."""
    global conn
    if conn is None:
        _ensure_config = {"enable_external_access": False}
        _check_production_db_guard(_get_database_path(), _ensure_config)
        conn = _open_connection(_ensure_config)


def _register_udfs() -> None:
    """Register all Python UDFs on the current module-level conn.

    Safe to call multiple times: each function is removed first so that a
    freshly-swapped connection (e.g. in tests) gets a clean registration.
    If remove_function doesn't work (e.g. for UDFs with special null_handling
    in DuckDB 1.3.x), we fall back to ignoring the 'already exists' error.
    """
    _udfs = [
        ("get_canonical_state", get_canonical_state, [str, str], str, {"null_handling": "special"}),
        ("get_canonical_farm", get_canonical_farm, [str, str, str], str, {"null_handling": "special"}),
        ("normalize_farm_name", normalize_farm_name, [str], str, {}),
        ("normalize_region_name", normalize_region_name, [str], str, {}),
        ("normalize_process_name", normalize_process_name, [str], str, {}),
        ("normalize_varietal_name", normalize_varietal_name, [str], str, {}),
        ("normalize_tasting_note", normalize_tasting_note, [str], str, {}),
    ]
    for name, func, params, ret, kwargs in _udfs:
        try:
            conn.remove_function(name)
        except Exception:
            pass
        try:
            conn.create_function(name, func, params, ret, **kwargs)
        except Exception as e:
            # DuckDB 1.3.x: remove_function silently fails for UDFs registered
            # with null_handling="special", so create_function may still see
            # "already exists".  That's fine — the function is already correct.
            if "already exists" not in str(e).lower():
                raise


# Register UDFs on the initial module-level connection.
_register_udfs()


def _api_mode_schema_warnings() -> None:
    """Read-only schema checks for API mode.

    The API process opens the production DB read-only, so it cannot run the
    ``ensure_*`` migrations itself. Instead it performs read-only assertions
    and logs a warning if the DB is behind the expected schema — typically a
    signal that someone deployed the API before running ``kissaten refresh``.

    Best-effort: any failure here is logged and swallowed; we never crash the
    API process on a schema drift.
    """
    try:
        # The expected schema is what init_database() produces. The refresh
        # CLI is responsible for keeping it current; if anything is missing we
        # warn the operator but keep serving.
        expected = {
            "tables": {
                "coffee_beans",
                "origins",
                "price_options",
                "roasters",
                "country_codes",
                "roaster_location_codes",
                "tasting_notes_categories",
                "processed_files",
                "currency_rates",
                "varietal_mappings",
                "coffee_varietals",
            },
            "roasters_columns": {"description"},
            "origins_columns": {
                "process_slug",
                "process_common_slug",
                "variety_canonical_slugs",
                "state_canonical_slug",
                "region_normalized",
                "farm_normalized",
                "state_canonical",
                "state_canonical_slug",
                "farm_canonical",
                "process_slug",
                "process_common_slug",
            },
        }
        rows = conn.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'main'").fetchall()
        existing = {r[0] for r in rows}
        missing_tables = expected["tables"] - existing
        if missing_tables:
            logger.warning(
                "Production DB is missing expected tables %s. Run `kissaten refresh` to bring the schema up to date.",
                sorted(missing_tables),
            )

        if "roasters" in existing:
            cols = {r[0] for r in conn.execute("DESCRIBE roasters").fetchall()}
            missing_cols = expected["roasters_columns"] - cols
            if missing_cols:
                logger.warning(
                    "Production DB roasters table is missing expected columns %s. Run `kissaten refresh` to backfill.",
                    sorted(missing_cols),
                )

        if "origins" in existing:
            cols = {r[0] for r in conn.execute("DESCRIBE origins").fetchall()}
            missing_cols = expected["origins_columns"] - cols
            if missing_cols:
                logger.warning(
                    "Production DB origins table is missing expected columns %s. Run `kissaten refresh` to migrate.",
                    sorted(missing_cols),
                )

        # The FTS source table is recreated by ensure_fts_index() in refresh;
        # in API mode we just confirm it exists so BM25 queries don't 404.
        if "coffee_beans_fts_source" not in existing:
            logger.warning(
                "Production DB is missing coffee_beans_fts_source; "
                "FTS-backed search will be unavailable. Run `kissaten refresh`."
            )
    except Exception as e:
        logger.warning(f"Schema verification (API mode) failed: {e}")


def ensure_views():
    """Recreate views that depend on the roasters table to avoid column-mismatch errors.

    Views like `roasters_with_location` capture the underlying column set at
    creation time. When columns are added to `roasters` (e.g. `description`),
    DuckDB throws a `Binder Error: Contents of view were altered` until the
    view is recreated.

    In API mode (read-only connection), the view definition was set by the
    refresh CLI and is already correct; we skip the DDL entirely to avoid a
    ``read-only`` write error.
    """
    if not _use_rw_db:
        return
    try:
        # Skip silently when the roasters table hasn't been created yet
        # (e.g. fresh DuckDB file at module-import time). The view will be
        # created by init_database() once the schema exists.
        exists = conn.execute("SELECT 1 FROM information_schema.tables WHERE table_name = 'roasters'").fetchone()
        if not exists:
            return
        conn.execute("DROP VIEW IF EXISTS roasters_with_location")
        conn.execute("""
            CREATE OR REPLACE VIEW roasters_with_location AS
            SELECT
                r.*,
                rlc.code as roaster_country_code
            FROM roasters r
            LEFT JOIN roaster_location_codes rlc ON r.location = rlc.location
        """)
    except Exception as e:
        logger.error(f"Error refreshing roasters_with_location view: {e}")


def ensure_roasters_description_column():
    """Ensure the roasters.description column exists and backfill from the registry.

    Runs at module load so existing databases pick up the new column without
    requiring a full `init_database` rebuild.

    In API mode (read-only) the column already exists (refresh creates it),
    so we skip the ALTER + UPDATE and just verify the column is present.
    """
    if not _use_rw_db:
        try:
            cols = {
                r[0]
                for r in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'roasters' AND table_schema = 'main'"
                ).fetchall()
            }
            if "description" not in cols:
                logger.warning(
                    "Production DB roasters.description column is missing; run `kissaten refresh` to add it."
                )
        except Exception as e:
            logger.warning(f"API-mode roasters.description check failed: {e}")
        return
    try:
        table_check = conn.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_name = 'roasters'"
        ).fetchone()
        if not table_check:
            return

        columns = [row[0] for row in conn.execute("DESCRIBE roasters").fetchall()]

        if "description" not in columns:
            try:
                conn.execute("ALTER TABLE roasters ADD COLUMN description TEXT")
                print("Added description column to existing roasters table")
            except Exception as e:
                logger.error(f"Error adding roasters.description column: {e}")
                return

        # Backfill descriptions from the scraper registry for any rows missing one.
        # We avoid doing this inside an active transaction / FTS rebuild cycle.
        try:
            registry = get_registry()
            for scraper_info in registry.list_scrapers():
                if scraper_info.description:
                    conn.execute(
                        "UPDATE roasters SET description = ? WHERE name = ? AND (description IS NULL OR description = '')",
                        [scraper_info.description, scraper_info.roaster_name],
                    )
        except Exception as e:
            logger.error(f"Error backfilling roaster descriptions: {e}")

    except Exception as e:
        logger.error(f"Error ensuring roasters description column: {e}")


def ensure_indexing_columns():
    """Ensure indexing columns (slugs) exist in the origins table."""
    if not _use_rw_db:
        # Refresh has already created / migrated these columns; just verify.
        try:
            cols = {
                r[0]
                for r in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'origins' AND table_schema = 'main'"
                ).fetchall()
            }
            missing = {"process_slug", "process_common_slug", "variety_canonical_slugs", "state_canonical_slug"} - cols
            if missing:
                logger.warning(
                    "Production DB origins is missing indexing columns %s; run `kissaten refresh` to migrate.",
                    sorted(missing),
                )
        except Exception as e:
            logger.warning(f"API-mode origins indexing check failed: {e}")
        return
    try:
        # Check if origins table exists
        table_check = conn.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_name = 'origins'"
        ).fetchone()
        if not table_check:
            return

        # Check existing columns
        columns = [row[0] for row in conn.execute("DESCRIBE origins").fetchall()]

        if "process_slug" not in columns:
            print("Adding process_slug column to origins table...")
            conn.execute("ALTER TABLE origins ADD COLUMN process_slug VARCHAR")
            conn.execute("UPDATE origins SET process_slug = normalize_process_name(process) WHERE process_slug IS NULL")

        if "process_common_slug" not in columns:
            print("Adding process_common_slug column to origins table...")
            conn.execute("ALTER TABLE origins ADD COLUMN process_common_slug VARCHAR")
            conn.execute(
                "UPDATE origins SET process_common_slug = normalize_process_name(process_common_name) WHERE process_common_slug IS NULL"
            )

        if "variety_canonical_slugs" not in columns:
            print("Adding variety_canonical_slugs column to origins table...")
            conn.execute("ALTER TABLE origins ADD COLUMN variety_canonical_slugs VARCHAR[]")
            conn.execute("""
                UPDATE origins
                SET variety_canonical_slugs = list_transform(variety_canonical, x -> normalize_varietal_name(x))
                WHERE variety_canonical_slugs IS NULL
            """)

        if "state_canonical_slug" not in columns:
            print("Adding state_canonical_slug column to origins table...")
            conn.execute("ALTER TABLE origins ADD COLUMN state_canonical_slug VARCHAR")
            conn.execute(
                "UPDATE origins SET state_canonical_slug = normalize_region_name(state_canonical)"
                " WHERE state_canonical IS NOT NULL AND state_canonical_slug IS NULL"
            )

        # Ensure indexes exist
        conn.execute("CREATE INDEX IF NOT EXISTS idx_origins_state_canonical_slug ON origins(state_canonical_slug)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_origins_process_slug ON origins(process_slug)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_origins_process_common_slug ON origins(process_common_slug)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_origins_process_common_name ON origins(process_common_name)")

    except Exception as e:
        logger.error(f"Error ensuring process slug columns: {e}")


# Run schema maintenance on load.
# In rw mode, ``ensure_*`` apply any pending migrations.
# In API mode (read-only), they are no-ops and a single read-only verifier
# emits warnings if the schema is behind.
if _use_rw_db:
    ensure_indexing_columns()
    ensure_roasters_description_column()
    ensure_views()
else:
    _api_mode_schema_warnings()

# Load region mappings on module initialization
load_region_mappings()
load_farm_mappings()


def calculate_file_checksum(file_path: Path) -> str:
    """Calculate SHA256 checksum of a file."""
    sha256_hash = hashlib.sha256()
    with open(file_path, "rb") as f:
        # Read in chunks to handle large files efficiently
        for byte_block in iter(lambda: f.read(4096), b""):
            sha256_hash.update(byte_block)
    return sha256_hash.hexdigest()


def is_file_processed(file_path: Path, data_dir: Path, check_checksum: bool = False) -> bool:
    """Check if a file has already been processed.

    Args:
        file_path: Path to the file to check
        data_dir: Data directory for relative path calculation
        check_checksum: If True, verify checksum matches. If False, only check if path exists.

    Returns:
        True if file has been processed (and checksum matches if check_checksum=True)
    """
    try:
        # Get relative path from data_dir for consistent tracking
        relative_path = str(file_path.relative_to(data_dir))

        if check_checksum:
            # Check both path and checksum
            checksum = calculate_file_checksum(file_path)
            result = conn.execute(
                """
                SELECT checksum FROM processed_files
                WHERE file_path = ? AND checksum = ?
            """,
                [relative_path, checksum],
            ).fetchone()
        else:
            # Only check if path exists (assume files don't change)
            result = conn.execute(
                """
                SELECT file_path FROM processed_files
                WHERE file_path = ?
            """,
                [relative_path],
            ).fetchone()

        return result is not None
    except Exception:
        return False


def filter_unprocessed_files(
    file_paths: Sequence[str | Path],
    data_dir: Path,
    check_checksum: bool = False,
    file_type: str | None = None,
) -> list[Path]:
    """Batch check which files have not been processed yet.

    Args:
        file_paths: Paths to check (``str`` or ``Path``; strings avoid building
            ~1.6M ``Path`` objects for the diffjson corpus).
        data_dir: Data directory for relative path calculation
        check_checksum: If True, verify checksums match. If False, only check if paths exist.
        file_type: Optional ``processed_files.file_type`` to restrict the DB
            scan (``"json"`` / ``"diffjson"``). Narrowing the scan keeps the
            fetched set roughly the size of the input instead of loading every
            tracked file.

    Returns:
        List of file paths that have not been processed (or have changed if check_checksum=True)
    """
    if not file_paths:
        return []

    try:
        # Derive paths relative to data_dir with plain string slicing.
        # Path.relative_to for ~1.6M files costs tens of seconds and, together
        # with a path->path mapping dict, roughly 2 GB of resident memory; the
        # string form is ~50x faster and holds only the relative strings.
        prefix = str(data_dir)
        if not prefix.endswith(os.sep):
            prefix += os.sep

        relative_paths: list[str] = []
        checksum_mapping: dict[str, str] = {}

        for file_path in file_paths:
            abs_path = os.fspath(file_path)
            if not abs_path.startswith(prefix):
                continue
            relative_path = abs_path[len(prefix) :]
            relative_paths.append(relative_path)
            if check_checksum:
                checksum_mapping[relative_path] = calculate_file_checksum(Path(abs_path))

        if not relative_paths:
            return []

        # Fetch the processed set in one scan and diff in Python. Querying with
        # ``WHERE file_path IN (?, ?, …)`` is a trap at this scale: even batched
        # at 10k values per query, ~160 such queries over the ~1.6M-row table
        # take many minutes, whereas a single ``WHERE file_type = ?`` scan
        # returns in ~2s. The table is keyed by file_path, so a path that is not
        # in the fetched set is unprocessed.
        columns = "file_path, checksum" if check_checksum else "file_path"
        if file_type is not None:
            rows = conn.execute(f"SELECT {columns} FROM processed_files WHERE file_type = ?", [file_type]).fetchall()
        else:
            rows = conn.execute(f"SELECT {columns} FROM processed_files").fetchall()

        if check_checksum:
            processed_set = {
                row[0] for row in rows if row[0] in checksum_mapping and row[1] == checksum_mapping[row[0]]
            }
        else:
            processed_set = {row[0] for row in rows}

        # Return files that are not in the processed set
        return [data_dir / rel_path for rel_path in relative_paths if rel_path not in processed_set]

    except Exception as e:
        # On error, assume all files are unprocessed to be safe
        console.print(f"[yellow]Warning: Error checking processed files: {e}[/yellow]")
        return [Path(p) for p in file_paths]


def mark_files_processed_batch(
    file_paths: Sequence[str | Path],
    data_dir: Path,
    file_type: str,
    precomputed_checksums: dict[str, str] | None = None,
):
    """Mark multiple files as processed in bounded batch inserts.

    Computes checksums and inserts into processed_files using a numpy dict
    replacement scan, replacing thousands of per-file INSERT + commit calls.
    """
    if not file_paths:
        return

    import numpy as np

    prefix = str(data_dir)
    if not prefix.endswith(os.sep):
        prefix += os.sep

    chunk_size = 25_000
    for chunk_start in range(0, len(file_paths), chunk_size):
        chunk = file_paths[chunk_start : chunk_start + chunk_size]
        rel_paths: list[str] = []
        checksums: list[str] = []

        for fp in chunk:
            abs_str = os.fspath(fp)
            rel = abs_str[len(prefix) :] if abs_str.startswith(prefix) else str(Path(fp).relative_to(data_dir))
            rel_paths.append(rel)

            if precomputed_checksums and abs_str in precomputed_checksums:
                checksums.append(precomputed_checksums[abs_str])
            else:
                try:
                    checksums.append(calculate_file_checksum(Path(abs_str)))
                except Exception:
                    checksums.append("")

        if not rel_paths:
            continue

        staging_data = {  # noqa: F841 - DuckDB replacement scan reads this local
            "file_path": np.array(rel_paths),
            "checksum": np.array(checksums),
            "file_type": np.array([file_type] * len(rel_paths)),
        }
        conn.execute("""
            INSERT OR REPLACE INTO processed_files (file_path, checksum, file_type, processed_at)
            SELECT file_path, checksum, file_type, CURRENT_TIMESTAMP
            FROM staging_data
        """)
        conn.commit()


def mark_file_processed(file_path: Path, data_dir: Path, file_type: str):
    """Mark a file as processed by storing its checksum."""
    try:
        relative_path = str(file_path.relative_to(data_dir))
        checksum = calculate_file_checksum(file_path)

        # Use INSERT OR REPLACE to update if file path already exists
        conn.execute(
            """
            INSERT OR REPLACE INTO processed_files (file_path, checksum, file_type, processed_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
        """,
            [relative_path, checksum, file_type],
        )
        conn.commit()
    except Exception as e:
        print(f"Error marking file as processed: {e}")


async def init_database(incremental: bool = False, check_for_changes: bool = False):
    """Initialize the DuckDB database with required tables.

    Args:
        incremental: If True, preserve existing data and only add new/changed files.
                    If False, drop all tables and recreate from scratch (default).
        check_for_changes: If True (with incremental), verify file checksums to detect changes.
                          If False (default), only check if files exist in tracking table.
    """
    # Ensure database connection is initialized
    _ensure_connection()
    # Re-register UDFs in case conn was swapped (e.g. in isolated test fixtures)
    _register_udfs()

    # Load FTS extension
    conn.execute("INSTALL fts; LOAD fts;")

    if not incremental:
        # Clear existing data - only in full refresh mode
        # Drop FTS as it depends on the table
        conn.execute("DROP TABLE IF EXISTS coffee_beans_fts_source")
        # Drop views first, as they depend on tables
        conn.execute("DROP VIEW IF EXISTS coffee_beans_with_categorized_notes")
        conn.execute("DROP VIEW IF EXISTS coffee_beans_with_origin")
        conn.execute("DROP VIEW IF EXISTS roasters_with_location")

        # Now drop tables. Order matters for foreign keys for DROPPING too!
        # Drop child tables before parent tables.
        conn.execute("DROP TABLE IF EXISTS price_options")
        conn.execute("DROP TABLE IF EXISTS origins")
        conn.execute("DROP TABLE IF EXISTS coffee_beans")
        conn.execute("DROP TABLE IF EXISTS roasters")
        conn.execute("DROP TABLE IF EXISTS country_codes")
        conn.execute("DROP TABLE IF EXISTS roaster_location_codes")
        conn.execute("DROP TABLE IF EXISTS tasting_notes_categories")

    # Create coffee beans table
    conn.execute("""
        CREATE TABLE IF NOT EXISTS coffee_beans (
            id INTEGER PRIMARY KEY,
            name VARCHAR,
            roaster VARCHAR,
            url VARCHAR,
            is_single_origin BOOLEAN,
            price_paid_for_green_coffee DOUBLE,
            currency_of_price_paid_for_green_coffee VARCHAR,
            roast_level VARCHAR,
            roast_profile VARCHAR,
            weight INTEGER,
            price DOUBLE,
            currency VARCHAR,
            price_usd DOUBLE,  -- Normalized price in USD for sorting/filtering
            is_decaf BOOLEAN,
            cupping_score DOUBLE,
            is_tasting_kit BOOLEAN DEFAULT FALSE,
            requires_review BOOLEAN DEFAULT FALSE,
            tasting_notes VARCHAR[], -- Array of strings
            description TEXT,
            in_stock BOOLEAN,
            scraped_at TIMESTAMP,
            scraper_version VARCHAR,
            filename VARCHAR,  -- Store the original JSON filename
            image_url VARCHAR,  -- Store the image URL
            clean_url_slug VARCHAR,  -- Store clean URL without timestamp
            bean_url_path VARCHAR,  -- Store the full bean URL path from directory structure
            date_added TIMESTAMP,  -- Date when this coffee was first scraped/added
            name_unaccented VARCHAR
        )
    """)

    # Add price_usd column if it doesn't exist (migration for existing databases)
    try:
        conn.execute("ALTER TABLE coffee_beans ADD COLUMN price_usd DOUBLE")
        print("Added price_usd column to existing coffee_beans table")
    except Exception:
        # Column already exists, which is fine
        pass

    # Add date_added column if it doesn't exist (migration for existing databases)
    try:
        conn.execute("ALTER TABLE coffee_beans ADD COLUMN date_added TIMESTAMP")
        print("Added date_added column to existing coffee_beans table")
    except Exception:
        # Column already exists, which is fine
        pass

    # Add is_tasting_kit column if it doesn't exist (migration for existing databases).
    # NOTE: check existence via DESCRIBE first — a failing ALTER ... ADD COLUMN with
    # a DEFAULT clause aborts the DuckDB transaction (unlike plain ADD COLUMN), which
    # would poison every subsequent statement in init_database.
    coffee_bean_columns = [row[0] for row in conn.execute("DESCRIBE coffee_beans").fetchall()]
    if "is_tasting_kit" not in coffee_bean_columns:
        conn.execute("ALTER TABLE coffee_beans ADD COLUMN is_tasting_kit BOOLEAN DEFAULT FALSE")
        print("Added is_tasting_kit column to existing coffee_beans table")
    if "requires_review" not in coffee_bean_columns:
        conn.execute("ALTER TABLE coffee_beans ADD COLUMN requires_review BOOLEAN DEFAULT FALSE")
        print("Added requires_review column to existing coffee_beans table")

    # Create origins table to handle multiple origins per bean
    conn.execute("""
        CREATE TABLE IF NOT EXISTS origins (
            id INTEGER PRIMARY KEY,
            bean_id INTEGER,
            country VARCHAR,
            region VARCHAR,
            region_normalized VARCHAR,
            producer VARCHAR,
            farm VARCHAR,
            farm_normalized VARCHAR,
            elevation_min INTEGER DEFAULT 0,
            elevation_max INTEGER DEFAULT 0,
            latitude DOUBLE,
            longitude DOUBLE,
            process VARCHAR,
            process_common_name VARCHAR,
            variety VARCHAR,
            variety_canonical VARCHAR[],
            harvest_date TIMESTAMP,
            state_canonical VARCHAR,
            farm_canonical VARCHAR,
            process_slug VARCHAR,
            process_common_slug VARCHAR,
            variety_canonical_slugs VARCHAR[],
            region_unaccented VARCHAR,
            producer_unaccented VARCHAR,
            farm_unaccented VARCHAR,
            state_canonical_unaccented VARCHAR,
            state_canonical_slug VARCHAR,
            FOREIGN KEY (bean_id) REFERENCES coffee_beans (id)
        )
    """)

    try:
        conn.execute("ALTER TABLE origins ADD COLUMN region_normalized VARCHAR")
        print("Added region_normalized column to existing origins table")
    except Exception:
        pass

    try:
        conn.execute("ALTER TABLE origins ADD COLUMN farm_normalized VARCHAR")
        print("Added farm_normalized column to existing origins table")
    except Exception:
        pass

    try:
        conn.execute("ALTER TABLE origins ADD COLUMN state_canonical VARCHAR")
        print("Added state_canonical column to existing origins table")
        # Populate for existing rows
        conn.execute(
            "UPDATE origins SET state_canonical = get_canonical_state(country, region) WHERE state_canonical IS NULL"
        )
    except Exception:
        pass

    try:
        conn.execute("ALTER TABLE origins ADD COLUMN state_canonical_slug VARCHAR")
        print("Added state_canonical_slug column to existing origins table")
        conn.execute(
            "UPDATE origins SET state_canonical_slug = normalize_region_name(state_canonical)"
            " WHERE state_canonical IS NOT NULL AND state_canonical_slug IS NULL"
        )
    except Exception:
        pass

    try:
        conn.execute("ALTER TABLE origins ADD COLUMN farm_canonical VARCHAR")
        print("Added farm_canonical column to existing origins table")
        # Populate for existing rows - depends on state_canonical_slug being populated
        conn.execute("""
            UPDATE origins
            SET farm_canonical = get_canonical_farm(
                country,
                COALESCE(state_canonical_slug,
                    normalize_region_name(COALESCE(region, 'unknown-region'))),
                farm_normalized
            )
            WHERE farm_canonical IS NULL
        """)
    except Exception:
        pass

    try:
        conn.execute("ALTER TABLE origins ADD COLUMN process_slug VARCHAR")
        print("Added process_slug column to existing origins table")
        conn.execute("UPDATE origins SET process_slug = normalize_process_name(process) WHERE process_slug IS NULL")
    except Exception:
        pass

    try:
        conn.execute("ALTER TABLE origins ADD COLUMN process_common_slug VARCHAR")
        print("Added process_common_slug column to existing origins table")
        conn.execute(
            "UPDATE origins SET process_common_slug = normalize_process_name(process_common_name) WHERE process_common_slug IS NULL"
        )
    except Exception:
        pass

    # Add indexes for speed
    try:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_origins_process_slug ON origins(process_slug)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_origins_process_common_slug ON origins(process_common_slug)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_origins_process_common_name ON origins(process_common_name)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_beans_name_unaccented ON coffee_beans(name_unaccented)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_origins_farm_unaccented ON origins(farm_unaccented)")
    except Exception:
        pass

    # Create price options table
    conn.execute("""
        CREATE TABLE IF NOT EXISTS price_options (
            id INTEGER PRIMARY KEY,
            bean_id INTEGER NOT NULL,
            weight INTEGER NOT NULL,
            price DOUBLE NOT NULL,
            currency VARCHAR(3) NOT NULL,
            price_per_kg DOUBLE,
            price_per_kg_usd DOUBLE,
            FOREIGN KEY (bean_id) REFERENCES coffee_beans (id)
        )
    """)

    try:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_price_options_bean_id ON price_options(bean_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_price_options_price_per_kg_usd ON price_options(price_per_kg_usd)")
    except Exception:
        pass

    # Create roasters table
    conn.execute("""
        CREATE TABLE IF NOT EXISTS roasters (
            id INTEGER PRIMARY KEY,
            name VARCHAR UNIQUE,
            slug VARCHAR UNIQUE,
            website VARCHAR,
            location VARCHAR,
            email VARCHAR,
            active BOOLEAN,
            last_scraped TIMESTAMP,
            total_beans_scraped INTEGER,
            description TEXT
        )
    """)

    # Add description column if it doesn't exist (migration for existing databases)
    try:
        conn.execute("ALTER TABLE roasters ADD COLUMN description TEXT")
        print("Added description column to existing roasters table")
    except Exception:
        # Column already exists, which is fine
        pass

    # Create country codes table
    conn.execute("""
        CREATE TABLE IF NOT EXISTS country_codes (
            name VARCHAR,
            alpha_2 VARCHAR PRIMARY KEY,
            alpha_3 VARCHAR,
            country_code VARCHAR,
            iso_3166_2 VARCHAR,
            region VARCHAR,
            sub_region VARCHAR,
            intermediate_region VARCHAR,
            region_code VARCHAR,
            sub_region_code VARCHAR,
            intermediate_region_code VARCHAR
        )
    """)

    # Create roaster location codes table
    conn.execute("""
        CREATE TABLE IF NOT EXISTS roaster_location_codes (
            location VARCHAR,
            code VARCHAR PRIMARY KEY,
            region VARCHAR
        )
    """)

    # Create tasting notes categories table
    conn.execute("""
        CREATE TABLE IF NOT EXISTS tasting_notes_categories (
            tasting_note VARCHAR PRIMARY KEY,
            primary_category VARCHAR,
            secondary_category VARCHAR,
            tertiary_category VARCHAR,
            confidence DOUBLE
        )
    """)

    # Create processed files table for incremental updates
    conn.execute("""
        CREATE TABLE IF NOT EXISTS processed_files (
            file_path VARCHAR PRIMARY KEY,
            checksum VARCHAR NOT NULL,
            file_type VARCHAR NOT NULL,
            processed_at TIMESTAMP NOT NULL
        )
    """)

    # Create currency exchange rates table for conversion
    conn.execute("""
        CREATE TABLE IF NOT EXISTS currency_rates (
            base_currency VARCHAR NOT NULL,
            target_currency VARCHAR NOT NULL,
            rate DOUBLE NOT NULL,
            fetched_at TIMESTAMP NOT NULL,
            data_timestamp INTEGER  -- Unix timestamp from API
        )
    """)

    # Create varietal mappings table to store canonical varietal information
    conn.execute("""
        CREATE TABLE IF NOT EXISTS varietal_mappings (
            original_name VARCHAR PRIMARY KEY,
            canonical_names VARCHAR[],
            confidence DOUBLE,
            is_compound BOOLEAN,
            separator VARCHAR
        )
    """)

    # Create coffee varietals table to store World Coffee Research varietal information
    conn.execute("""
        CREATE TABLE IF NOT EXISTS coffee_varietals (
            name VARCHAR PRIMARY KEY,
            description TEXT,
            link VARCHAR,
            species VARCHAR
        )
    """)

    # Create a view to simplify queries by joining coffee beans with their primary origin
    conn.execute("""
        CREATE OR REPLACE VIEW coffee_beans_with_origin AS
        SELECT
            cb.*,
            o.country,
            o.region,
            o.region_normalized,
            o.producer,
            o.farm,
            o.farm_normalized,
            o.elevation_min,
            o.elevation_max,
            o.latitude,
            o.longitude,
            o.process,
            o.process_common_name,
            o.variety,
            o.harvest_date,
            o.state_canonical,
            o.farm_canonical,
            cc.name as country_full_name
        FROM coffee_beans cb
        LEFT JOIN (
            -- Get the first origin for each bean (primary origin)
            SELECT DISTINCT ON (bean_id) *
            FROM origins
            ORDER BY bean_id, id
        ) o ON cb.id = o.bean_id
        LEFT JOIN country_codes cc ON o.country = cc.alpha_2
    """)

    # Create a view for roasters with location codes
    conn.execute("""
        CREATE OR REPLACE VIEW roasters_with_location AS
        SELECT
            r.*,
            rlc.code as roaster_country_code
        FROM roasters r
        LEFT JOIN roaster_location_codes rlc ON r.location = rlc.location
    """)

    # Ensure FTS index is updated
    ensure_fts_index()


def ensure_fts_index():
    """Ensure the FTS index exists and is up to date."""
    # Create the FTS source table joining beans with all their origins and roaster info
    conn.execute("DROP TABLE IF EXISTS coffee_beans_fts_source")
    conn.execute("""
        CREATE TABLE coffee_beans_fts_source AS
        SELECT
            cb.id,
            cb.name,
            cb.roaster,
            rlc.location as roaster_country,
            array_to_string(cb.tasting_notes, ' ') as tasting_notes,
            o.countries,
            o.regions,
            o.producers,
            o.farms,
            o.processes,
            o.varieties
        FROM coffee_beans cb
        LEFT JOIN (
            -- Aggregate all origins for each bean
            SELECT
                bean_id,
                string_agg(DISTINCT cc.name, ' ') as countries,
                string_agg(DISTINCT o.region, ' ') as regions,
                string_agg(DISTINCT producer, ' ') as producers,
                string_agg(DISTINCT farm, ' ') as farms,
                string_agg(DISTINCT process, ' ') as processes,
                string_agg(DISTINCT variety, ' ') as varieties
            FROM origins o
            LEFT JOIN country_codes cc ON o.country = cc.alpha_2
            GROUP BY bean_id
        ) o ON cb.id = o.bean_id
        LEFT JOIN roasters r ON cb.roaster = r.name
        LEFT JOIN roaster_location_codes rlc ON r.location = rlc.location
    """)

    # Create/Update the FTS index
    conn.execute(
        "PRAGMA create_fts_index('coffee_beans_fts_source', 'id', 'name', 'roaster', 'roaster_country', 'tasting_notes', 'countries', 'regions', 'producers', 'farms', 'processes', 'varieties', overwrite=1)"
    )


async def calculate_usd_prices():
    """Calculate USD prices for all coffee beans using current exchange rates."""
    try:
        # Update all beans with USD prices using DuckDB's CASE statement for efficient batch processing
        conn.execute("""
            UPDATE coffee_beans
            SET price_usd =
                CASE
                    WHEN currency = 'USD' OR currency IS NULL THEN price
                    WHEN price IS NULL OR price = 0 THEN NULL
                    ELSE
                        CASE
                            WHEN currency = 'USD' THEN price
                            ELSE
                                price / COALESCE((
                                    SELECT rate
                                    FROM currency_rates cr
                                    WHERE cr.base_currency = 'USD'
                                    AND cr.target_currency = coffee_beans.currency
                                    ORDER BY cr.fetched_at DESC
                                    LIMIT 1
                                ), 1.0)
                        END
                END
            WHERE price IS NOT NULL
        """)

        # Get statistics about the conversion
        stats_result = conn.execute("""
            SELECT
                COUNT(*) as total_beans,
                COUNT(price_usd) as beans_with_usd_price,
                COUNT(DISTINCT currency) as unique_currencies
            FROM coffee_beans
            WHERE price IS NOT NULL
        """).fetchone()

        if stats_result:
            total, with_usd, currencies = stats_result
            print(f"USD price calculation complete: {with_usd}/{total} beans processed across {currencies} currencies")

    except Exception as e:
        print(f"Error calculating USD prices: {e}")


async def apply_diffjson_updates(
    data_dir: Path,
    incremental: bool = False,
    check_for_changes: bool = False,
):
    """Apply partial updates from diffjson files to existing coffee beans, ordered by scraped_at timestamp.

    Args:
        data_dir: Directory containing roaster data
        incremental: If True, skip files that have already been processed (assumes files don't change)
        check_for_changes: If True (with incremental), verify file checksums to detect changes
    """
    import json
    from datetime import datetime

    from kissaten.schemas.coffee_bean import CoffeeBeanDiffUpdate

    # Find all diffjson files
    diffjson_pattern = str(data_dir / "**" / "*.diffjson")
    diffjson_files = glob.glob(diffjson_pattern, recursive=True)

    if not diffjson_files:
        console.print("[yellow]No diffjson files found - skipping partial updates[/yellow]")
        return

    # Filter out already processed files if in incremental mode
    if incremental:
        console.print(f"[cyan]Filtering {len(diffjson_files)} diffjson files...[/cyan]")

        # Pass the glob's strings straight through and narrow the processed-file
        # scan to diffjson: building ~1.6M Path objects here costs tens of
        # seconds and ~1 GB, and a full-table scan would fetch json rows too.
        unprocessed_files = filter_unprocessed_files(
            diffjson_files, data_dir, check_checksum=check_for_changes, file_type="diffjson"
        )

        if not unprocessed_files:
            console.print("[yellow]All diffjson files already processed - skipping[/yellow]")
            return

        skipped_count = len(diffjson_files) - len(unprocessed_files)
        console.print(
            f"[cyan]📝 Processing {len(unprocessed_files)} new/changed diffjson files "
            f"(skipping {skipped_count} already processed)[/cyan]"
        )
        diffjson_files = [str(f) for f in unprocessed_files]
    else:
        console.print(f"Processing {len(diffjson_files)} diffjson update files...")

    # Parse all diffjson files and sort them by scraped_at timestamp.
    # Reading file bytes once allows computing the sha256 checksum in memory
    # with zero additional disk I/O, ready for batch marking at the end.
    diffjson_updates = []
    precomputed_checksums: dict[str, str] = {}
    all_diffjson_files: list[str] = []

    for diffjson_file in diffjson_files:
        all_diffjson_files.append(diffjson_file)
        try:
            with open(diffjson_file, "rb") as f:
                content = f.read()

            precomputed_checksums[diffjson_file] = hashlib.sha256(content).hexdigest()
            raw_update_data = json.loads(content)

            # Validate the diffjson data using Pydantic schema
            try:
                diff_update = CoffeeBeanDiffUpdate.model_validate(raw_update_data)
            except Exception as validation_error:
                logger.debug(f"Skipping {diffjson_file}: validation failed - {validation_error}")
                continue

            # Parse scraped_at timestamp for sorting
            scraped_at = None
            if hasattr(diff_update, "scraped_at") and diff_update.scraped_at:
                scraped_at = diff_update.scraped_at

            diffjson_updates.append({"file": diffjson_file, "update": diff_update, "scraped_at": scraped_at})
        except Exception as e:
            logger.debug(f"Error parsing {diffjson_file}: {e}")
            continue

    # Sort by scraped_at timestamp (earliest first) to apply updates chronologically
    # Normalize all timestamps to timezone-naive for consistent comparison
    def get_sort_key(update_dict):
        ts = update_dict["scraped_at"]
        if ts is None:
            return datetime.min
        # Remove timezone information for consistent comparison
        if ts.tzinfo is not None:
            return ts.replace(tzinfo=None)
        return ts

    diffjson_updates.sort(key=get_sort_key)

    updates_applied = 0

    # Resolve bean URLs in one scan rather than one ``SELECT ... WHERE url = ?``
    # per diffjson file. ``coffee_beans.url`` is not indexed, so each per-file
    # lookup scanned the whole coffee_beans table; with tens of thousands of
    # unapplied diffjson this made the apply phase take many minutes. A
    # URL->id map over the ~20k beans is small and turns each lookup into an
    # O(1) dict access. setdefault preserves ``fetchone()`` semantics (first
    # row wins) when several beans share a URL. Unquoted URLs are also mapped
    # so percent-encoding case variations (e.g. %e2 vs %E2) match reliably.
    url_to_bean_id: dict[str, int] = {}
    for bean_id, bean_url in conn.execute(
        "SELECT id, url FROM coffee_beans WHERE url IS NOT NULL ORDER BY id"
    ).fetchall():
        url_to_bean_id.setdefault(bean_url, bean_id)
        url_to_bean_id.setdefault(urllib.parse.unquote(bean_url), bean_id)

    # Coalesce updates per bean in chronological order. Because diffjson files
    # are sorted earliest-first, subsequent updates for the same bean overwrite
    # earlier values; collapsing them first reduces ~100k SQL UPDATE statements
    # to ~15k, producing the identical final row state in a fraction of the time.
    bean_updates: dict[int, dict[str, Any]] = {}
    for update_info in diffjson_updates:
        diffjson_file = update_info["file"]
        diff_update = update_info["update"]
        try:
            url = str(diff_update.url)
            bean_id = url_to_bean_id.get(url) or url_to_bean_id.get(urllib.parse.unquote(url))
            if bean_id is None:
                continue

            update_data = diff_update.model_dump(exclude_none=True, exclude={"url", "scraped_at", "scraper_version"})
            if not update_data:
                continue

            if bean_id not in bean_updates:
                bean_updates[bean_id] = {}
            bean_updates[bean_id].update(update_data)

        except Exception as e:
            logger.debug(f"Error processing {diffjson_file}: {e}")
            continue

    # Apply the coalesced updates in a single transaction
    for bean_id, data in bean_updates.items():
        update_fields = []
        update_params = []

        if "tasting_notes" in data:
            update_fields.append("tasting_notes = ?")
            update_params.append(data["tasting_notes"])
            data = {k: v for k, v in data.items() if k != "tasting_notes"}

        for field, value in data.items():
            update_fields.append(f"{field} = ?")
            update_params.append(value)

        if update_fields:
            update_query = f"""
                UPDATE coffee_beans
                SET {", ".join(update_fields)}
                WHERE id = ?
            """
            update_params.append(bean_id)
            conn.execute(update_query, update_params)
            updates_applied += 1

    conn.commit()

    # Mark all examined diffjson files as processed in batch so they are not
    # re-filtered, re-read and re-skipped on subsequent incremental refreshes.
    if all_diffjson_files:
        mark_files_processed_batch(
            all_diffjson_files, data_dir, "diffjson", precomputed_checksums=precomputed_checksums
        )

    if updates_applied > 0:
        # Recalculate USD prices for updated beans
        await calculate_usd_prices()
        print(f"Applied {updates_applied} diffjson updates")
    else:
        print("No diffjson updates were applied")


def normalize_country_code(country_value: str, country_mapping: dict) -> str:
    """
    Normalize country codes from various formats to ISO alpha-2 codes.

    Args:
        country_value: The country value from scraped data (could be name, code, etc.)
        country_mapping: Dictionary mapping various formats to alpha-2 codes

    Returns:
        Normalized ISO alpha-2 country code or original value if no match found
    """
    if not country_value or not isinstance(country_value, str):
        return ""

    # Clean the input - remove extra whitespace and convert to uppercase for comparison
    cleaned_value = country_value.strip().upper()

    # Return the mapping if found, otherwise return original value
    return country_mapping.get(cleaned_value, country_value)


def _build_processing_mapping(file_path: Path) -> dict[str, str]:
    """Load ``processing_methods_mappings.json`` into a case-insensitive dict.

    The dict is keyed by ``lower(original_name)`` and the value is the
    ``common_name``. This mirrors the varietal SQL ``LOWER()`` join (see
    ``load_coffee_data``'s varietal join on
    ``LOWER(t.origin.variety) = LOWER(vm.original_name)``), so a scraped
    ``process`` value with arbitrary casing resolves to the same canonical.

    On the file's two case-variants of the same word (e.g. ``"Washed"`` and
    ``"WASHED"``), last-writer-wins on the lowercased key. The validator at
    :mod:`kissaten.ai.validation_gate` rejects files where that would mask a
    real conflict (different ``common_name`` for the same key), so by the
    time this function is called the file is known to be safe.

    Returns an empty dict if the file is missing or unparseable. The caller
    logs the result count separately.
    """
    if not file_path.exists():
        return {}
    try:
        import json

        with open(file_path, encoding="utf-8") as f:
            mapping_data = json.load(f)
    except Exception as e:
        print(f"Error loading processing methods mapping: {e}")
        return {}

    processing_mapping: dict[str, str] = {}
    for mapping in mapping_data:
        original_name = mapping.get("original_name", "")
        common_name = mapping.get("common_name", "")
        if original_name and common_name:
            processing_mapping[original_name.lower()] = common_name
    return processing_mapping


def _insert_roasters_from_registry(scraper_infos, conn, incremental=False):
    """Helper function to insert roasters from the scraper registry.

    Args:
        scraper_infos: List of ScraperInfo objects from the registry
        conn: DuckDB connection
        incremental: If True, check existing roasters and only insert new ones
    """
    if incremental:
        # In incremental mode, only insert roasters that don't exist yet (by name/slug)
        # Get existing roaster names
        existing_roasters = conn.execute("SELECT slug FROM roasters").fetchall()
        existing_slugs = {row[0] for row in existing_roasters}

        # Get max ID to continue from there
        max_id_result = conn.execute("SELECT MAX(id) FROM roasters").fetchone()
        next_id = (max_id_result[0] if max_id_result and max_id_result[0] else 0) + 1

        # Filter to only new roasters
        new_roasters = [s for s in scraper_infos if s.directory_name not in existing_slugs]

        if not new_roasters:
            # Backfill any missing descriptions for existing roasters from the registry
            for scraper_info in scraper_infos:
                if scraper_info.description:
                    conn.execute(
                        "UPDATE roasters SET description = ? WHERE name = ? AND (description IS NULL OR description = '')",
                        [scraper_info.description, scraper_info.roaster_name],
                    )
            result = conn.execute("SELECT COUNT(*) FROM roasters").fetchone()
            roaster_count = result[0] if result else 0
            print(f"All {roaster_count} roasters already exist (no new roasters to add)")
            return

        # Insert only new roasters
        roaster_values = []
        for i, scraper_info in enumerate(new_roasters, start=next_id):
            roaster_values.append(
                (
                    i,
                    scraper_info.roaster_name,
                    scraper_info.directory_name,
                    scraper_info.website,
                    f"{scraper_info.country}",
                    "",  # email
                    True,  # active
                    None,  # last_scraped
                    0,  # total_beans_scraped
                    scraper_info.description or "",
                )
            )

        for values in roaster_values:
            conn.execute(
                """
                INSERT INTO roasters (
                    id, name, slug, website, location, email, active,
                    last_scraped, total_beans_scraped, description
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
                values,
            )

        # Backfill descriptions for any pre-existing roasters that may be missing them
        for scraper_info in scraper_infos:
            if scraper_info.description:
                conn.execute(
                    "UPDATE roasters SET description = ? WHERE name = ? AND (description IS NULL OR description = '')",
                    [scraper_info.description, scraper_info.roaster_name],
                )

        result = conn.execute("SELECT COUNT(*) FROM roasters").fetchone()
        roaster_count = result[0] if result else 0
        print(f"Added {len(new_roasters)} new roasters (total: {roaster_count})")
    else:
        # Full refresh mode - insert all roasters with sequential IDs
        roaster_values = []
        for i, scraper_info in enumerate(scraper_infos, 1):
            roaster_values.append(
                (
                    i,
                    scraper_info.roaster_name,
                    scraper_info.directory_name,
                    scraper_info.website,
                    f"{scraper_info.country}",
                    "",  # email
                    True,  # active
                    None,  # last_scraped
                    0,  # total_beans_scraped
                    scraper_info.description or "",
                )
            )

        for values in roaster_values:
            conn.execute(
                """
                INSERT INTO roasters (
                    id, name, slug, website, location, email, active,
                    last_scraped, total_beans_scraped, description
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
                values,
            )

        result = conn.execute("SELECT COUNT(*) FROM roasters").fetchone()
        roaster_count = result[0] if result else 0
        print(f"Loaded {roaster_count} roasters from registry")


# Selects the coffee_beans rows loaded from one JSON file, given its path relative
# to the data directory. ``filename`` is the absolute path on whichever machine
# loaded the file, so comparing it in full misses rows loaded elsewhere.
_BEAN_FILE_MATCH = "ends_with(filename, '/' || ?)"


async def load_coffee_data(data_dir: Path, incremental: bool = False, check_for_changes: bool = False):
    """Load coffee bean data from JSON files into DuckDB using DuckDB's native glob functionality.

    Args:
        data_dir: Directory containing roaster data
        incremental: If True, skip files that have already been processed (assumes files don't change)
        check_for_changes: If True (with incremental), verify file checksums to detect changes
    """
    countrycodes_path = Path(__file__).parent.parent / "database" / "countrycodes.csv"
    processing_methods_mapping_path = Path(__file__).parent.parent / "database/processing_methods_mappings.json"
    varietal_mappings_path = Path(__file__).parent.parent / "database" / "varietal_mappings.json"

    if not data_dir.exists():
        print(f"Data directory not found: {data_dir}")
        return

    # Validate the mappings files before doing any DB work. A duplicate
    # original_name in either file would be silently collapsed by the
    # dict-keyed loaders below (and by the INSERT OR REPLACE into the
    # varietal_mappings table), so we surface the issue loudly up front.
    # Skippable for local dev / emergency recovery via SKIP_MAPPINGS_VALIDATION=1.
    from kissaten.ai.validation_gate import (
        MappingValidationError,
        validate_processing_mappings_file,
        validate_varietal_mappings_file,
    )

    if os.environ.get("SKIP_MAPPINGS_VALIDATION") != "1":
        try:
            # allow_redundant=True: a redundant case-insensitive duplicate
            # in the file is dead weight (last-writer-wins on the lowercased
            # dict key, with both writers having the same canonical), not a
            # bug. We only block on real conflicts. Cleanup is the user's
            # responsibility -- the CLI ``kissaten validate-mappings`` keeps
            # the strict default so they see the dirty state in CI.
            validate_processing_mappings_file(processing_methods_mapping_path, allow_redundant=True)
            validate_varietal_mappings_file(varietal_mappings_path, allow_redundant=True)
        except MappingValidationError:
            raise

    # Load processing methods mapping (case-insensitive dict keyed by
    # lower(original_name); see _build_processing_mapping for the contract).
    processing_mapping = _build_processing_mapping(processing_methods_mapping_path)
    print(f"Loaded {len(processing_mapping)} processing method mappings")
    if not processing_mapping and not processing_methods_mapping_path.exists():
        print(f"Processing methods mapping file not found: {processing_methods_mapping_path}")

    # Load varietal mappings into both memory (for data processing) and database (for API queries)
    varietal_mapping = {}
    if varietal_mappings_path.exists():
        try:
            import json

            with open(varietal_mappings_path, encoding="utf-8") as f:
                mapping_data = json.load(f)

            for mapping in mapping_data:
                original_name = mapping.get("original_name", "")
                canonical_names = mapping.get("canonical_names", [])
                if original_name and canonical_names:
                    # Store the canonical names array for data processing
                    varietal_mapping[original_name] = canonical_names

            # Load into database table for API queries
            # In incremental mode, only insert if table is empty
            should_load_to_db = True
            if incremental:
                existing_count = conn.execute("SELECT COUNT(*) FROM varietal_mappings").fetchone()[0]
                should_load_to_db = existing_count == 0

            if should_load_to_db:
                # Clear table in non-incremental mode
                if not incremental:
                    conn.execute("DELETE FROM varietal_mappings")

                # Insert all mappings in batch
                mapping_rows = [
                    (
                        mapping.get("original_name", ""),
                        mapping.get("canonical_names", []),
                        mapping.get("confidence", 1.0),
                        mapping.get("is_compound", False),
                        mapping.get("separator"),
                    )
                    for mapping in mapping_data
                    if mapping.get("original_name") and mapping.get("canonical_names")
                ]
                if mapping_rows:
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO varietal_mappings
                        (original_name, canonical_names, confidence, is_compound, separator)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        mapping_rows,
                    )

                conn.commit()
                print(f"Loaded {len(varietal_mapping)} varietal mappings into database")
            else:
                print("Varietal mappings already loaded in database (incremental mode)")

        except Exception as e:
            print(f"Error loading varietal mappings: {e}")
    else:
        print(f"Varietal mappings file not found: {varietal_mappings_path}")

    # Get scraper registry to map directory names to roaster info
    registry = get_registry()
    scraper_infos = registry.list_scrapers()

    # Create mapping from directory name to roaster info
    directory_to_roaster = {}
    for scraper_info in scraper_infos:
        directory_to_roaster[scraper_info.directory_name] = scraper_info

    # Load country codes from CSV
    country_mapping = {}
    if countrycodes_path.exists():
        try:
            # In incremental mode, use INSERT OR IGNORE to avoid duplicates
            insert_mode = "INSERT OR IGNORE" if incremental else "INSERT"
            conn.execute(f"""
                {insert_mode} INTO country_codes
                SELECT * FROM read_csv('{countrycodes_path}', header=true, auto_detect=true)
            """)
            result = conn.execute("SELECT COUNT(*) FROM country_codes").fetchone()
            country_count = result[0] if result else 0
            print(f"Loaded {country_count} country codes")

            # Create country mapping for normalization
            # Include various formats: uppercase names, lowercase names, alpha-2, alpha-3
            country_codes_data = conn.execute("""
                SELECT name, alpha_2, alpha_3 FROM country_codes
            """).fetchall()

            for row in country_codes_data:
                country_name, alpha_2, alpha_3 = row
                if country_name and alpha_2:
                    # Map uppercase country name to alpha-2
                    country_mapping[country_name.upper()] = alpha_2
                    # Map lowercase country name to alpha-2
                    country_mapping[country_name.lower()] = alpha_2
                    # Map alpha-2 to itself (in case it's already correct)
                    country_mapping[alpha_2.upper()] = alpha_2
                    # Map alpha-3 to alpha-2
                    if alpha_3:
                        country_mapping[alpha_3.upper()] = alpha_2

            # Add special mappings for common variations
            special_mappings = {
                "BOLIVIA": "BO",
                "bolivia": "BO",
                "UNITED STATES": "US",
                "USA": "US",
                "UNITED KINGDOM": "GB",
                "SOUTH KOREA": "KR",
                "DEMOCRATIC REPUBLIC OF CONGO": "CD",
                "REPUBLIC OF CONGO": "CG",
                "CONGO": "CG",
                "IVORY COAST": "CI",
                "CAPE VERDE": "CV",
                "CZECH REPUBLIC": "CZ",
                "EAST TIMOR": "TL",
                "RUSSIA": "RU",
                "SOUTH AFRICA": "ZA",
                "PALESTINE": "PS",
            }

            country_mapping.update(special_mappings)

            print(f"Created country mapping with {len(country_mapping)} entries")
        except Exception as e:
            print(f"Error loading country codes: {e}")
    else:
        print(f"Country codes file not found: {countrycodes_path}")

    # Load roaster location codes from CSV
    roaster_location_codes_path = Path(__file__).parent.parent / "database" / "roaster_location_codes.csv"
    if roaster_location_codes_path.exists():
        try:
            # In incremental mode, use INSERT OR IGNORE to avoid duplicates
            insert_mode = "INSERT OR IGNORE" if incremental else "INSERT"
            conn.execute(f"""
                {insert_mode} INTO roaster_location_codes
                SELECT * FROM read_csv('{roaster_location_codes_path}', header=true, auto_detect=true)
            """)
            result = conn.execute("SELECT COUNT(*) FROM roaster_location_codes").fetchone()
            location_count = result[0] if result else 0
            print(f"Loaded {location_count} roaster location codes")
        except Exception as e:
            print(f"Error loading roaster location codes: {e}")
    else:
        print(f"Roaster location codes file not found: {roaster_location_codes_path}")

    # Load coffee varietals from JSON
    coffee_varietals_path = Path(__file__).parent.parent / "database" / "coffee_varietals.json"
    if coffee_varietals_path.exists():
        try:
            import json

            # In incremental mode, only load if table is empty
            should_load = True
            if incremental:
                existing_count = conn.execute("SELECT COUNT(*) FROM coffee_varietals").fetchone()[0]
                should_load = existing_count == 0

            if should_load:
                # Clear table in non-incremental mode
                if not incremental:
                    conn.execute("DELETE FROM coffee_varietals")

                # Load JSON data
                with open(coffee_varietals_path, encoding="utf-8") as f:
                    varietals_data = json.load(f)

                # Insert varietals into database
                for varietal in varietals_data:
                    name = varietal.get("name")
                    description = varietal.get("description")
                    link = varietal.get("link")
                    species = varietal.get("species")

                    if name:
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO coffee_varietals (name, description, link, species)
                            VALUES (?, ?, ?, ?)
                            """,
                            [name, description, link, species],
                        )

                conn.commit()
                result = conn.execute("SELECT COUNT(*) FROM coffee_varietals").fetchone()
                varietal_count = result[0] if result else 0
                print(f"Loaded {varietal_count} coffee varietals from World Coffee Research")
            else:
                print("Coffee varietals already loaded in database (incremental mode)")

        except Exception as e:
            print(f"Error loading coffee varietals: {e}")
    else:
        print(f"Coffee varietals file not found: {coffee_varietals_path}")

    # Insert roasters from the registry
    # In incremental mode, INSERT OR IGNORE will skip existing roasters but allow new ones
    try:
        _insert_roasters_from_registry(scraper_infos, conn, incremental=incremental)
    except Exception as e:
        print(f"Error inserting roasters from registry: {e}")

    try:
        # Define a consistent schema for reading raw JSON files to ensure all fields are projected,
        # even if certain fields are missing from some JSON files (e.g. roaster field, which is populated later).
        columns_clause = """columns={
            'name': 'VARCHAR',
            'roaster': 'VARCHAR',
            'url': 'VARCHAR',
            'is_single_origin': 'BOOLEAN',
            'price_paid_for_green_coffee': 'DOUBLE',
            'currency_of_price_paid_for_green_coffee': 'VARCHAR',
            'roast_level': 'VARCHAR',
            'roast_profile': 'VARCHAR',
            'weight': 'VARCHAR',
            'price': 'VARCHAR',
            'currency': 'VARCHAR',
            'is_decaf': 'BOOLEAN',
            'cupping_score': 'DOUBLE',
            'is_tasting_kit': 'BOOLEAN',
            'requires_review': 'BOOLEAN',
            'tasting_notes': 'VARCHAR[]',
            'description': 'VARCHAR',
            'in_stock': 'BOOLEAN',
            'scraped_at': 'VARCHAR',
            'scraper_version': 'VARCHAR',
            'image_url': 'VARCHAR',
            'origins': 'STRUCT(country VARCHAR, region VARCHAR, producer VARCHAR, farm VARCHAR, elevation_min VARCHAR, elevation_max VARCHAR, latitude VARCHAR, longitude VARCHAR, process VARCHAR, variety VARCHAR, harvest_date VARCHAR)[]',
            'price_options': 'STRUCT(weight INTEGER, price DOUBLE)[]'
        }"""

        if incremental:
            from rich.progress import BarColumn, Progress, SpinnerColumn, TaskProgressColumn, TextColumn

            with Progress(
                SpinnerColumn(),
                TextColumn("[progress.description]{task.description}"),
                BarColumn(),
                TaskProgressColumn(),
            ) as progress:
                filter_task = progress.add_task("[cyan]Filtering processed JSON files...", total=None)

                # Step 1: Detect and handle deleted JSON files
                # Get all JSON files that were previously processed
                processed_json_files = conn.execute("""
                    SELECT file_path FROM processed_files WHERE file_type = 'json'
                """).fetchall()

                deleted_files = []
                for (relative_path,) in processed_json_files:
                    if not (data_dir / relative_path).exists():
                        deleted_files.append(relative_path)

                if deleted_files:
                    console.print(
                        f"[yellow]🗑  Detected {len(deleted_files)} deleted JSON files - removing their beans[/yellow]"
                    )

                    for relative_path in deleted_files:
                        # Get bean IDs first
                        bean_ids = conn.execute(
                            f"SELECT id FROM coffee_beans WHERE {_BEAN_FILE_MATCH}", [relative_path]
                        ).fetchall()

                        if bean_ids:
                            # Delete price_options and origins first (foreign key constraint)
                            for (bean_id,) in bean_ids:
                                conn.execute("DELETE FROM price_options WHERE bean_id = ?", [bean_id])
                                conn.execute("DELETE FROM origins WHERE bean_id = ?", [bean_id])

                            # Now delete beans
                            deleted_beans = conn.execute(
                                f"DELETE FROM coffee_beans WHERE {_BEAN_FILE_MATCH} RETURNING id, url",
                                [relative_path],
                            ).fetchall()

                            console.print(
                                f"  Removed {len(deleted_beans)} beans from deleted file {Path(relative_path).name}"
                            )

                        # Remove from processed_files tracking
                        conn.execute("DELETE FROM processed_files WHERE file_path = ?", [relative_path])

                # Scan data_dir for all JSON files using fast Python glob, avoiding DuckDB glob of all files
                all_json_files = [Path(f) for f in glob.glob(str(data_dir / "**" / "*.json"), recursive=True)]

                # Use Python to check which files need processing
                # This properly calculates checksums when check_for_changes=True
                unprocessed_json_files = filter_unprocessed_files(
                    all_json_files, data_dir, check_checksum=check_for_changes, file_type="json"
                )

                # If check_for_changes is True, identify which files have changed (not just new)
                changed_json_files = []
                if check_for_changes:
                    # Files that exist in processed_files but have different checksums
                    for json_file in unprocessed_json_files:
                        relative_path = str(json_file.relative_to(data_dir))
                        existing = conn.execute(
                            "SELECT checksum FROM processed_files WHERE file_path = ?", [relative_path]
                        ).fetchone()
                        if existing:  # File was previously processed but checksum changed
                            changed_json_files.append(relative_path)

                # Delete old beans from changed files before re-inserting
                if changed_json_files:
                    console.print(
                        f"[yellow]⚠️  Detected {len(changed_json_files)} changed JSON files "
                        "- removing old data before re-inserting[/yellow]"
                    )

                    # Step 1: Collect all changed JSON files and their URLs
                    changed_urls = set()
                    changed_roasters = set()

                    for relative_path in changed_json_files:
                        # Get bean IDs and URLs first
                        beans_to_delete = conn.execute(
                            f"SELECT id, url FROM coffee_beans WHERE {_BEAN_FILE_MATCH}", [relative_path]
                        ).fetchall()

                        if beans_to_delete:
                            console.print(
                                f"  Removing {len(beans_to_delete)} old beans from {Path(relative_path).name}"
                            )

                            # Delete price_options and origins first (foreign key constraint)
                            for bean_id, url in beans_to_delete:
                                conn.execute("DELETE FROM price_options WHERE bean_id = ?", [bean_id])
                                conn.execute("DELETE FROM origins WHERE bean_id = ?", [bean_id])

                                # Collect URLs for diffjson cleanup
                                if url:
                                    changed_urls.add(url)

                            # Now delete beans
                            conn.execute(f"DELETE FROM coffee_beans WHERE {_BEAN_FILE_MATCH}", [relative_path])

                            # Extract roaster directory from the path
                            try:
                                file_path = Path(relative_path)
                                roaster_dir = file_path.parts[-3]
                                changed_roasters.add(roaster_dir)
                            except Exception:
                                pass

                    # Step 2: Find diffjson files for changed roasters and check their URLs
                    if changed_urls and changed_roasters:
                        import json

                        diffjson_files_to_reprocess = []

                        for roaster_dir in changed_roasters:
                            # Find all diffjson files for this roaster
                            roaster_diffjson_pattern = str(data_dir / roaster_dir / "**" / "*.diffjson")
                            roaster_diffjson_files = glob.glob(roaster_diffjson_pattern, recursive=True)

                            # Check each diffjson file's URL
                            for diffjson_path in roaster_diffjson_files:
                                try:
                                    with open(diffjson_path) as f:
                                        diffjson_data = json.load(f)
                                        if diffjson_data.get("url") in changed_urls:
                                            diffjson_files_to_reprocess.append(diffjson_path)
                                except Exception:
                                    continue

                        # Step 3: Remove processed_files tracking for matching diffjson files
                        if diffjson_files_to_reprocess:
                            console.print(
                                f"[yellow]  Found {len(diffjson_files_to_reprocess)} diffjson files "
                                "to re-apply for changed beans[/yellow]"
                            )

                            for diffjson_path in diffjson_files_to_reprocess:
                                relative_path = str(Path(diffjson_path).relative_to(data_dir))
                                conn.execute("DELETE FROM processed_files WHERE file_path = ?", [relative_path])

                progress.update(filter_task, completed=True)

            if not unprocessed_json_files:
                console.print("[yellow]All JSON files already processed - skipping[/yellow]")
                # Still need to apply diffjson updates
                await apply_diffjson_updates(data_dir, incremental, check_for_changes)
                return

            unprocessed_count = len(unprocessed_json_files)
            skipped_count = len(all_json_files) - unprocessed_count

            console.print(
                f"[cyan]📁 Processing {unprocessed_count} new/changed JSON files "
                f"(skipping {skipped_count} already processed)[/cyan]"
            )

            # Register raw_coffee_data view pointing only to unprocessed files
            escaped_paths_list = []
            for f in unprocessed_json_files:
                escaped_f = str(f).replace("'", "''")
                escaped_paths_list.append(f"'{escaped_f}'")
            escaped_paths = ", ".join(escaped_paths_list)
            conn.execute(f"""
                CREATE OR REPLACE TEMPORARY VIEW raw_coffee_data AS
                SELECT
                    json_data.*,
                    -- Extract roaster directory name from file path
                    split_part(filename, '/', -3) as roaster_directory,
                    -- Extract scrape date from file path (e.g., 20250911)
                    split_part(filename, '/', -2) as scrape_date,
                    filename
                FROM read_json([{escaped_paths}],
                    {columns_clause},
                    filename=true,
                    auto_detect=true,
                    union_by_name=true,
                    ignore_errors=true
                ) as json_data
            """)

        else:
            # Full refresh mode: read ALL files
            json_pattern = str(data_dir / "**" / "*.json")
            conn.execute(f"""
                CREATE OR REPLACE TEMPORARY VIEW raw_coffee_data AS
                SELECT
                    json_data.*,
                    -- Extract roaster directory name from file path
                    split_part(filename, '/', -3) as roaster_directory,
                    -- Extract scrape date from file path (e.g., 20250911)
                    split_part(filename, '/', -2) as scrape_date,
                    filename
                FROM read_json('{json_pattern}',
                    {columns_clause},
                    filename=true,
                    auto_detect=true,
                    union_by_name=true,
                    ignore_errors=true
                ) as json_data
            """)

        # Collect the scrape dates present in diffjson files so the latest
        # scrape date for a roaster is known even when its newest session
        # produced only diffjson updates (e.g. an out-of-stock-only run).
        #
        # The date is encoded in the file *path* (…/<roaster>/<YYYYMMDD>/…),
        # so only the directory names are needed — never the file contents.
        # The previous implementation fed every diffjson to read_json with
        # auto_detect/union_by_name, which made DuckDB parse and schema-union
        # ~1.6M tiny files at once and allocate >12 GB, getting the refresh
        # OOM-killed. Enumerating paths with iglob and keeping just the distinct
        # (roaster, date) pairs bounds memory to a few MB.
        diffjson_dirs: set[tuple[str, str]] = set()
        for diffjson_path in glob.iglob(str(data_dir / "**" / "*.diffjson"), recursive=True):
            parts = diffjson_path.split(os.sep)
            if len(parts) >= 3:
                diffjson_dirs.add((parts[-3], parts[-2]))

        # Materialize the (roaster, date) pairs as a small temp table instead
        # of a view over read_json; latest_scrapes unions it with the JSON
        # scrape dates. An empty table preserves the old empty-view semantics.
        conn.execute("""
            CREATE OR REPLACE TEMPORARY TABLE diffjson_scrape_dates (
                roaster_directory VARCHAR,
                scrape_date VARCHAR
            )
        """)
        if diffjson_dirs:
            conn.executemany(
                "INSERT INTO diffjson_scrape_dates VALUES (?, ?)",
                sorted(diffjson_dirs),
            )

        # Create a view to identify the latest scrape date for each roaster (considering both JSON and diffjson)
        conn.execute("""
            CREATE OR REPLACE TEMPORARY VIEW latest_scrapes AS
            SELECT
                roaster_directory,
                MAX(scrape_date) as latest_scrape_date
            FROM (
                -- Include scrape dates from JSON files
                SELECT roaster_directory, scrape_date
                FROM raw_coffee_data
                UNION ALL
                -- Include scrape dates from diffjson files
                SELECT roaster_directory, scrape_date
                FROM diffjson_scrape_dates
            ) all_scrape_dates
            GROUP BY roaster_directory
        """)

        # Create a view to identify the earliest scrape date for each unique coffee bean
        conn.execute("""
            CREATE OR REPLACE TEMPORARY VIEW earliest_coffee_dates AS
            SELECT
                roaster_directory,
                url,
                MIN(scraped_at) as date_added
            FROM raw_coffee_data
            WHERE url IS NOT NULL AND url != ''
            GROUP BY roaster_directory, url
        """)

        # Create a view with only the latest scrape data for each roaster, deduplicated by URL
        conn.execute("""
            CREATE OR REPLACE TEMPORARY VIEW latest_coffee_data AS
            SELECT rcd.*
            FROM (
                SELECT *,
                       ROW_NUMBER() OVER (
                           PARTITION BY rcd.roaster_directory, rcd.url
                           ORDER BY rcd.scraped_at DESC
                       ) as rn
                FROM raw_coffee_data rcd
                JOIN latest_scrapes ls ON rcd.roaster_directory = ls.roaster_directory
                    AND rcd.scrape_date = ls.latest_scrape_date
                WHERE rcd.url IS NOT NULL AND rcd.url != ''
            ) rcd
            WHERE rcd.rn = 1
        """)

        # Create a comprehensive view that handles both in-stock and out-of-stock beans
        # with proper stock status based on whether they appear in the latest scrape
        conn.execute("""
            CREATE OR REPLACE TEMPORARY VIEW all_coffee_beans_with_stock_status AS
            SELECT
                rcd.*,
                -- Determine stock status: in-stock if URL exists in latest scrape, out-of-stock otherwise
                CASE
                    WHEN latest_urls.url IS NOT NULL THEN true
                    ELSE false
                END as calculated_in_stock,
                -- Use latest scrape data if available, otherwise use historical data
                COALESCE(latest_data.scraped_at, rcd.scraped_at) as final_scraped_at,
                COALESCE(latest_data.filename, rcd.filename) as final_filename,
                -- Add the date when this coffee was first added/scraped
                ecd.date_added
            FROM (
                -- Get the most recent version of each unique bean (by URL and roaster)
                SELECT *,
                       ROW_NUMBER() OVER (
                           PARTITION BY roaster_directory, url
                           ORDER BY scrape_date DESC, scraped_at DESC
                       ) as rn
                FROM raw_coffee_data
                WHERE url IS NOT NULL AND url != ''
            ) rcd
            LEFT JOIN (
                -- Get URLs that exist in the latest scrape (these are in-stock)
                SELECT DISTINCT roaster_directory, url
                FROM latest_coffee_data
            ) latest_urls ON rcd.roaster_directory = latest_urls.roaster_directory
                         AND rcd.url = latest_urls.url
            LEFT JOIN latest_coffee_data latest_data ON rcd.roaster_directory = latest_data.roaster_directory
                                                    AND rcd.url = latest_data.url
            LEFT JOIN earliest_coffee_dates ecd ON rcd.roaster_directory = ecd.roaster_directory
                                               AND rcd.url = ecd.url
            WHERE rcd.rn = 1
        """)

        # Get the maximum existing ID for incremental mode
        max_id = 0
        if incremental:
            result = conn.execute("SELECT COALESCE(MAX(id), 0) FROM coffee_beans").fetchone()
            max_id = result[0] if result else 0

        # Insert all coffee beans with correct stock status
        conn.execute(f"""
            INSERT INTO coffee_beans (
                id, name, roaster, url, is_single_origin, price_paid_for_green_coffee,
                currency_of_price_paid_for_green_coffee, roast_level, roast_profile, weight, price, currency,
                price_usd, is_decaf, cupping_score, is_tasting_kit, requires_review,
                tasting_notes, description, in_stock, scraped_at, scraper_version,
                filename, image_url, clean_url_slug, bean_url_path, date_added,
                name_unaccented
            )
            SELECT
                ROW_NUMBER() OVER (ORDER BY calculated_in_stock DESC, name) + {max_id} as id,
                COALESCE(name, '') as name,
                COALESCE(roaster, 'Unknown Roaster') as roaster,
                COALESCE(url, '') as url,
                COALESCE(is_single_origin, true) as is_single_origin,
                TRY_CAST(price_paid_for_green_coffee AS DOUBLE) as price_paid_for_green_coffee,
                currency_of_price_paid_for_green_coffee,
                roast_level,
                roast_profile,
                TRY_CAST(weight AS INTEGER) as weight,
                TRY_CAST(price AS DOUBLE) as price,
                COALESCE(currency, 'EUR') as currency,
                -- Initialize price_usd as NULL, will be calculated after currency rates are available
                NULL as price_usd,
                COALESCE(is_decaf, false) as is_decaf,
                cupping_score,
                COALESCE(is_tasting_kit, false) as is_tasting_kit,
                COALESCE(requires_review, false) as requires_review,
                COALESCE(tasting_notes, []) as tasting_notes,
                COALESCE(description, '') as description,
                calculated_in_stock as in_stock,  -- Use calculated stock status
                TRY_CAST(final_scraped_at AS TIMESTAMP) as scraped_at,
                COALESCE(scraper_version, '1.0') as scraper_version,
                final_filename as filename,
                -- Generate static image URL based on filename and roaster path, only if original image_url exists
                CASE
                    WHEN final_filename IS NOT NULL AND image_url IS NOT NULL AND image_url != '' THEN
                        '/static/data/' ||
                        regexp_replace(split_part(final_filename, '/data/', -1), '\\.json$', '.png', 'g')
                    ELSE ''
                END as image_url,
                -- Generate clean URL slug by removing timestamp from filename
                regexp_replace(
                    regexp_replace(split_part(final_filename, '/', -1), '\\.json$', '', 'g'),
                    '_\\d{6}$', '', 'g'
                ) as clean_url_slug,
                -- Generate bean_url_path from actual directory structure
                CASE
                    WHEN final_filename IS NOT NULL THEN
                        '/' || roaster_directory || '/' ||
                        regexp_replace(
                            regexp_replace(split_part(final_filename, '/', -1), '\\.json$', '', 'g'),
                            '_\\d{6}$', '', 'g'
                        )
                    ELSE ''
                END as bean_url_path,
                -- Add the date when this coffee was first scraped/added
                TRY_CAST(date_added AS TIMESTAMP) as date_added,
                strip_accents(COALESCE(name, '')) as name_unaccented
            FROM all_coffee_beans_with_stock_status
            WHERE name IS NOT NULL AND name != ''
        """)

        # Get the maximum existing origin ID for incremental mode
        max_origin_id = 0
        if incremental:
            result = conn.execute("SELECT COALESCE(MAX(id), 0) FROM origins").fetchone()
            max_origin_id = result[0] if result else 0

        # Get the maximum existing price_options ID for incremental mode
        max_price_option_id = 0
        if incremental:
            result = conn.execute("SELECT COALESCE(MAX(id), 0) FROM price_options").fetchone()
            max_price_option_id = result[0] if result else 0

        # Create a temporary table with varietal mappings for SQL lookups
        conn.execute("DROP TABLE IF EXISTS temp_varietal_mappings")
        conn.execute("""
            CREATE TEMPORARY TABLE temp_varietal_mappings (
                original_name VARCHAR,
                canonical_names VARCHAR[]
            )
        """)

        # Insert varietal mappings into the temporary table
        if varietal_mapping:
            mapping_rows = [(original, canonical) for original, canonical in varietal_mapping.items()]
            conn.executemany("INSERT INTO temp_varietal_mappings VALUES (?, ?)", mapping_rows)

        # Insert origins data from all beans (both in-stock and out-of-stock)
        # Use DISTINCT to avoid inserting duplicate origins
        conn.execute(f"""
            INSERT INTO origins (
                id, bean_id, country, region, region_normalized, producer, farm, farm_normalized,
                elevation_min, elevation_max, latitude, longitude, process, process_slug, process_common_name,
                process_common_slug, variety, variety_canonical,
                variety_canonical_slugs, harvest_date, state_canonical,
                farm_canonical, region_unaccented, producer_unaccented,
                farm_unaccented, state_canonical_unaccented,
                state_canonical_slug
            )
            SELECT
                ROW_NUMBER() OVER (ORDER BY bean_id, country, region, farm, process, variety) + {max_origin_id} as id,
                bean_id, country, region, region_normalized, producer, farm, farm_normalized,
                elevation_min, elevation_max, latitude, longitude, process, process_slug,
                process_common_name, process_common_slug, variety, variety_canonical, variety_canonical_slugs,
                harvest_date, state_canonical, farm_canonical,
                strip_accents(region) as region_unaccented,
                strip_accents(producer) as producer_unaccented,
                strip_accents(farm) as farm_unaccented,
                strip_accents(state_canonical) as state_canonical_unaccented,
                normalize_region_name(state_canonical) as state_canonical_slug
            FROM (
                SELECT DISTINCT
                    cb.id as bean_id,
                    COALESCE(t.origin.country, '') as country,
                    COALESCE(t.origin.region, '') as region,
                    normalize_region_name(COALESCE(t.origin.region, '')) as region_normalized,
                    COALESCE(t.origin.producer, '') as producer,
                    COALESCE(t.origin.farm, '') as farm,
                    normalize_farm_name(COALESCE(t.origin.farm, '')) as farm_normalized,
                    COALESCE(TRY_CAST(t.origin.elevation_min AS INTEGER), 0) as elevation_min,
                    COALESCE(TRY_CAST(t.origin.elevation_max AS INTEGER), 0) as elevation_max,
                    TRY_CAST(t.origin.latitude AS DOUBLE) as latitude,
                    TRY_CAST(t.origin.longitude AS DOUBLE) as longitude,
                    COALESCE(t.origin.process, '') as process,
                    normalize_process_name(COALESCE(t.origin.process, '')) as process_slug,
                    '' as process_common_name,  -- Will be populated after origins are inserted
                    '' as process_common_slug,  -- Will be populated after origins are inserted
                    COALESCE(t.origin.variety, '') as variety,
                    COALESCE(
                        vm.canonical_names,
                        CASE
                            WHEN COALESCE(t.origin.variety, '') = '' THEN CAST([] AS VARCHAR[])
                            ELSE CAST([t.origin.variety] AS VARCHAR[])
                        END
                    ) as variety_canonical,
                    list_transform(
                        COALESCE(
                            vm.canonical_names,
                            CASE
                                WHEN COALESCE(t.origin.variety, '') = '' THEN CAST([] AS VARCHAR[])
                                ELSE CAST([t.origin.variety] AS VARCHAR[])
                            END
                        ),
                        x -> normalize_varietal_name(x)
                    ) as variety_canonical_slugs,
                    TRY_CAST(t.origin.harvest_date AS TIMESTAMP) as harvest_date,
                    get_canonical_state(COALESCE(t.origin.country, ''), COALESCE(t.origin.region, '')) as state_canonical,
                    get_canonical_farm(
                        COALESCE(t.origin.country, ''),
                        normalize_region_name(COALESCE(get_canonical_state(COALESCE(t.origin.country, ''), COALESCE(t.origin.region, '')), t.origin.region, 'unknown-region')),
                        normalize_farm_name(COALESCE(t.origin.farm, ''))
                    ) as farm_canonical
                FROM all_coffee_beans_with_stock_status abs
                JOIN coffee_beans cb ON cb.filename = abs.final_filename
                CROSS JOIN UNNEST(abs.origins) AS t(origin)
                LEFT JOIN temp_varietal_mappings vm ON LOWER(COALESCE(t.origin.variety, '')) = LOWER(vm.original_name)
                WHERE abs.origins IS NOT NULL
            ) origins_data
        """)

        # Insert price options from the raw data
        conn.execute(f"""
            INSERT INTO price_options (id, bean_id, weight, price, currency, price_per_kg)
            SELECT
                ROW_NUMBER() OVER (ORDER BY cb.id, po.weight) + {max_price_option_id} as id,
                cb.id as bean_id,
                po.weight,
                po.price,
                cb.currency,
                po.price / (po.weight / 1000.0) as price_per_kg
            FROM all_coffee_beans_with_stock_status abs
            JOIN coffee_beans cb ON cb.filename = abs.final_filename
            CROSS JOIN UNNEST(abs.price_options) AS t(po)
            WHERE abs.price_options IS NOT NULL
              AND array_length(abs.price_options) > 0
              AND po.weight IS NOT NULL
              AND po.price IS NOT NULL
              AND po.weight > 0
        """)

        # Get count of inserted price options
        price_options_count = conn.execute("SELECT COUNT(*) FROM price_options").fetchone()
        price_options_count = price_options_count[0] if price_options_count else 0
        print(f"Loaded {price_options_count} price options")

        # Now update roaster names based on directory mapping using parameterized queries
        for directory_name, scraper_info in directory_to_roaster.items():
            conn.execute(
                """
                UPDATE coffee_beans
                SET roaster = ?
                WHERE filename LIKE ?
            """,
                [scraper_info.roaster_name, f"%/{directory_name}/%"],
            )

        # Apply processing methods mapping to convert process to process_common_name
        if processing_mapping:
            print("Applying processing methods mapping...")

            # Get all unique process values that need mapping
            raw_processes = conn.execute("""
                SELECT DISTINCT process, COUNT(*) as count
                FROM origins
                WHERE process IS NOT NULL AND process != ''
                GROUP BY process
                ORDER BY count DESC
            """).fetchall()

            mapping_stats = {"mapped": 0, "unchanged": 0}

            for process_value, count in raw_processes:
                common_name = processing_mapping.get(process_value.lower())

                if common_name:
                    # Update all origins with this process value
                    conn.execute(
                        """
                        UPDATE origins
                        SET process_common_name = ?,
                            process_common_slug = normalize_process_name(?)
                        WHERE process = ?
                    """,
                        [common_name, common_name, process_value],
                    )

                    mapping_stats["mapped"] += count
                else:
                    # Keep the original process name as the common name if no mapping exists
                    conn.execute(
                        """
                        UPDATE origins
                        SET process_common_name = process,
                            process_common_slug = process_slug
                        WHERE process = ? AND (process_common_name IS NULL OR process_common_name = '')
                    """,
                        [process_value],
                    )
                    mapping_stats["unchanged"] += count

            mapped_count = mapping_stats["mapped"]
            unchanged_count = mapping_stats["unchanged"]
            print(f"Processing methods mapping complete: {mapped_count} mapped, {unchanged_count} unchanged")

        # Normalize country codes using the mapping
        if country_mapping:
            print("Normalizing country codes...")

            # Get all unique country values that need normalization from origins table
            raw_countries = conn.execute("""
                SELECT DISTINCT country, COUNT(*) as count
                FROM origins
                WHERE country IS NOT NULL AND country != ''
                GROUP BY country
                ORDER BY count DESC
            """).fetchall()

            normalization_stats = {"normalized": 0, "unchanged": 0}

            for country_value, count in raw_countries:
                normalized_country = normalize_country_code(country_value, country_mapping)

                if normalized_country != country_value:
                    # Update all origins with this country value
                    conn.execute(
                        """
                        UPDATE origins
                        SET country = ?
                        WHERE country = ?
                    """,
                        [normalized_country, country_value],
                    )

                    normalization_stats["normalized"] += count
                    print(f"  Normalized '{country_value}' -> '{normalized_country}' ({count} origins)")
                else:
                    normalization_stats["unchanged"] += count

            normalized_count = normalization_stats["normalized"]
            unchanged_count = normalization_stats["unchanged"]
            print(f"Country normalization complete: {normalized_count} normalized, {unchanged_count} unchanged")

        # Mark processed JSON files (in both full refresh and incremental mode)
        # This allows subsequent incremental updates to know what's been processed
        processed_files_result = conn.execute("""
            SELECT DISTINCT filename
            FROM raw_coffee_data
        """).fetchall()

        if processed_files_result:
            json_filenames = [f[0] for f in processed_files_result if f[0]]
            console.print(f"[cyan]Marking {len(json_filenames)} JSON files as processed...[/cyan]")
            mark_files_processed_batch(json_filenames, data_dir, "json")

        # Calculate USD prices for all coffee beans after currency rates are available
        print("Calculating USD prices for currency conversion...")
        await calculate_usd_prices()

        # Calculate price_per_kg_usd for all price options
        print("Calculating USD price per kg for price options...")
        conn.execute("""
            UPDATE price_options po
            SET price_per_kg_usd =
                CASE
                    WHEN po.currency = 'USD' THEN po.price_per_kg
                    WHEN po.price_per_kg IS NULL THEN NULL
                    ELSE
                        po.price_per_kg / COALESCE((
                            SELECT rate
                            FROM currency_rates cr
                            WHERE cr.base_currency = 'USD'
                            AND cr.target_currency = po.currency
                            ORDER BY cr.fetched_at DESC
                            LIMIT 1
                        ), 1.0)
                END
            WHERE po.price_per_kg_usd IS NULL
        """)

        # Apply diffjson updates if any exist
        # Note: If any JSON files changed, their related diffjson tracking was removed above,
        # so those updates will be automatically re-applied
        await apply_diffjson_updates(data_dir, incremental, check_for_changes)

        # FINAL: Ensure state_canonical is fully populated (catch-all for any missed or existing rows)
        print("Applying canonical state and farm mappings to origins...")
        conn.execute("""
            UPDATE origins
            SET state_canonical = get_canonical_state(country, region)
            WHERE state_canonical IS NULL
        """)
        conn.execute("""
            UPDATE origins
            SET state_canonical_slug = normalize_region_name(state_canonical)
            WHERE state_canonical IS NOT NULL AND state_canonical_slug IS NULL
        """)
        conn.execute("""
            UPDATE origins
            SET farm_canonical = get_canonical_farm(
                country,
                COALESCE(state_canonical_slug,
                    normalize_region_name(COALESCE(region, 'unknown-region'))),
                farm_normalized
            )
            WHERE farm_canonical IS NULL
        """)

        # Get counts for logging
        result = conn.execute("SELECT COUNT(*) FROM coffee_beans").fetchone()
        bean_count = result[0] if result else 0
        result = conn.execute("SELECT COUNT(*) FROM roasters").fetchone()
        roaster_count = result[0] if result else 0

        print(f"Loaded {bean_count} coffee beans from {roaster_count} roasters using DuckDB glob with registry")

        # Get counts for in-stock vs out-of-stock
        in_stock_result = conn.execute("SELECT COUNT(*) FROM coffee_beans WHERE in_stock = true").fetchone()
        out_of_stock_result = conn.execute("SELECT COUNT(*) FROM coffee_beans WHERE in_stock = false").fetchone()
        in_stock_count = in_stock_result[0] if in_stock_result else 0
        out_of_stock_count = out_of_stock_result[0] if out_of_stock_result else 0

        print(f"  - In stock: {in_stock_count} beans")
        print(f"  - Out of stock: {out_of_stock_count} beans")

        # Commit all changes before cleaning up views
        conn.commit()

        # Clean up temporary views and tables
        conn.execute("DROP VIEW IF EXISTS raw_coffee_data")
        conn.execute("DROP TABLE IF EXISTS diffjson_scrape_dates")
        conn.execute("DROP VIEW IF EXISTS latest_scrapes")
        conn.execute("DROP VIEW IF EXISTS earliest_coffee_dates")
        conn.execute("DROP VIEW IF EXISTS latest_coffee_data")
        conn.execute("DROP VIEW IF EXISTS all_coffee_beans_with_stock_status")
        conn.execute("DROP VIEW IF EXISTS filtered_coffee_data")
        conn.execute("DROP TABLE IF EXISTS raw_coffee_data_temp")

    except Exception as e:
        print(f"Error loading coffee data with DuckDB glob: {e}")
        # Fallback: if glob fails, we could implement a simple directory scan
        # For now, just log the error
        raise


def _clean_category_value(value: Any) -> str | None:
    """Treat the literal string ``null`` (any case) and blanks as ``None``."""
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() == "null":
        return None
    return text


def _parse_confidence(value: Any) -> float | None:
    """Coerce a category confidence to ``float``; blanks/invalid -> ``None``."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def build_tasting_note_rows(csv_path: Path) -> list[tuple[str, str | None, str | None, str | None, float | None]]:
    """Read the categorised tasting-notes CSV into DB row tuples.

    Returns one tuple per CSV row (in file order) shaped for
    ``tasting_notes_categories``: ``(tasting_note, primary, secondary,
    tertiary, confidence)``. Category cells holding the literal string
    ``"null"`` (any case) or blank become ``None``, and any canonical note with
    an entry in the alias asset's ``category_overrides`` takes that override's
    categories and confidence. Raw rows are kept — canonicalisation happens at
    query time via :func:`normalize_tasting_note`.
    """
    overrides = load_tasting_note_aliases()["category_overrides"]
    rows: list[tuple[str, str | None, str | None, str | None, float | None]] = []

    with open(csv_path, encoding="utf-8", newline="") as f:
        for raw in csv.DictReader(f):
            note = (raw.get("tasting_note") or "").strip()
            primary = _clean_category_value(raw.get("primary_category"))
            secondary = _clean_category_value(raw.get("secondary_category"))
            tertiary = _clean_category_value(raw.get("tertiary_category"))
            confidence = _parse_confidence(raw.get("confidence"))

            override = overrides.get(note)
            if override is not None:
                primary = _clean_category_value(override.get("primary_category"))
                secondary = _clean_category_value(override.get("secondary_category"))
                tertiary = _clean_category_value(override.get("tertiary_category"))
                confidence = _parse_confidence(override.get("confidence"))

            rows.append((note, primary, secondary, tertiary, confidence))

    return rows


async def load_tasting_notes_categories():
    """Load tasting notes categorizations from CSV file into database."""
    csv_file_path = Path(__file__).parent.parent / "database" / "tasting_notes_categorized.csv"

    # Check if the CSV file exists
    if not csv_file_path.exists():
        print(f"Tasting notes categories CSV file not found: {csv_file_path}")
        print("Skipping tasting notes categories loading")
        return

    try:
        rows = build_tasting_note_rows(csv_file_path)

        # Clear existing data first
        conn.execute("DELETE FROM tasting_notes_categories")

        # Load data from CSV
        conn.executemany(
            "INSERT INTO tasting_notes_categories VALUES (?, ?, ?, ?, ?)",
            rows,
        )

        # Create the comprehensive view that joins coffee beans with categorized tasting notes
        conn.execute("""
            CREATE OR REPLACE VIEW coffee_beans_with_categorized_notes AS
            SELECT
                cb.*,
                list(DISTINCT tnc.primary_category) as primary_categories,
                list(DISTINCT tnc.secondary_category) as secondary_categories,
                list(DISTINCT tnc.tertiary_category) as tertiary_categories,
                avg(tnc.confidence) as avg_categorization_confidence
            FROM coffee_beans cb
            LEFT JOIN (
                SELECT
                    cb.id as bean_id,
                    tnc.primary_category,
                    tnc.secondary_category,
                    tnc.tertiary_category,
                    tnc.confidence
                FROM coffee_beans cb,
                     unnest(cb.tasting_notes) as note_table(note)
                INNER JOIN tasting_notes_categories tnc ON normalize_tasting_note(note_table.note) = tnc.tasting_note
                WHERE cb.tasting_notes IS NOT NULL
            ) tnc ON cb.id = tnc.bean_id
            GROUP BY cb.id, cb.name, cb.roaster, cb.url, cb.is_single_origin,
                     cb.price_paid_for_green_coffee, cb.currency_of_price_paid_for_green_coffee,
                     cb.roast_level, cb.roast_profile, cb.weight, cb.price, cb.currency, cb.price_usd,
                     cb.is_decaf, cb.cupping_score, cb.is_tasting_kit, cb.requires_review,
                     cb.tasting_notes, cb.description,
                     cb.in_stock, cb.scraped_at, cb.scraper_version, cb.filename,
                     cb.image_url, cb.clean_url_slug, cb.bean_url_path, cb.date_added,
                     cb.name_unaccented
        """)

        # Get count of loaded categorizations
        result = conn.execute("SELECT COUNT(*) FROM tasting_notes_categories").fetchone()
        categorizations_count = result[0] if result else 0
        print(f"Loaded {categorizations_count} tasting note categorizations from {csv_file_path}")
        print("Created coffee_beans_with_categorized_notes view")

    except Exception as e:
        print(f"Error loading tasting notes categories: {e}")
        # Don't raise the error as this is optional data


async def refresh_canonical_data():
    """Refresh all canonical/normalized columns in the database using current mapping files.

    This reloads mapping files from disk and runs UPDATE queries across the entire
    origins and coffee_beans tables to recalculate all derived columns that depend on
    UDFs or mapping files. This is useful after updating mapping files (region_mappings,
    farm_mappings, processing_methods_mappings, varietal_mappings) without needing to
    re-import the raw JSON data.

    Refreshes:
        - state_canonical + state_canonical_slug + state_canonical_unaccented
        - farm_canonical
        - process_common_name + process_common_slug
        - variety_canonical + variety_canonical_slugs
        - region_normalized + region_unaccented
        - farm_normalized + farm_unaccented
        - producer_unaccented
        - process_slug
        - name_unaccented (coffee_beans)
    """
    # Reload mapping files from disk so UDFs pick up any changes
    load_region_mappings()
    load_farm_mappings()

    # Validate the mappings files before recomputing any canonical columns.
    # A duplicate original_name here would cause inconsistent canonical data
    # to be written across the origins table depending on which row "won"
    # the dict-keyed loader. Skippable for emergency recovery via env var.
    from kissaten.ai.validation_gate import (
        MappingValidationError,
        validate_processing_mappings_file,
        validate_varietal_mappings_file,
    )

    if os.environ.get("SKIP_MAPPINGS_VALIDATION") != "1":
        try:
            # See load_coffee_data for why allow_redundant=True: redundant
            # case-insensitive duplicates are dead weight, not a bug.
            processing_methods_path = Path(__file__).parent.parent / "database" / "processing_methods_mappings.json"
            varietal_path = Path(__file__).parent.parent / "database" / "varietal_mappings.json"
            validate_processing_mappings_file(processing_methods_path, allow_redundant=True)
            validate_varietal_mappings_file(varietal_path, allow_redundant=True)
        except MappingValidationError:
            raise

    print("Refreshing canonical data from updated mappings...")

    # --- 1. State canonical (region -> state mappings) ---
    print("  Updating state_canonical from region mappings...")
    conn.execute("""
        UPDATE origins
        SET state_canonical = get_canonical_state(country, region)
    """)
    conn.execute("""
        UPDATE origins
        SET state_canonical_slug = normalize_region_name(state_canonical)
        WHERE state_canonical IS NOT NULL
    """)

    # --- 2. Farm canonical (farm deduplication mappings) ---
    print("  Updating farm_canonical from farm mappings...")
    conn.execute("""
        UPDATE origins
        SET farm_canonical = get_canonical_farm(
            country,
            COALESCE(state_canonical_slug,
                normalize_region_name(COALESCE(region, 'unknown-region'))),
            farm_normalized
        )
    """)

    # --- 3. Processing methods mapping ---
    processing_methods_mapping_path = Path(__file__).parent.parent / "database/processing_methods_mappings.json"
    processing_mapping = _build_processing_mapping(processing_methods_mapping_path)
    if processing_mapping:
        print("  Updating process_common_name from processing methods mappings...")

        # Get all unique process values
        raw_processes = conn.execute("""
            SELECT DISTINCT process
            FROM origins
            WHERE process IS NOT NULL AND process != ''
        """).fetchall()

        for (process_value,) in raw_processes:
            common_name = processing_mapping.get(process_value.lower())
            if common_name:
                conn.execute(
                    """
                    UPDATE origins
                    SET process_common_name = ?,
                        process_common_slug = normalize_process_name(?)
                    WHERE process = ?
                """,
                    [common_name, common_name, process_value],
                )
            else:
                conn.execute(
                    """
                    UPDATE origins
                    SET process_common_name = process,
                        process_common_slug = process_slug
                    WHERE process = ?
                """,
                    [process_value],
                )

        print(f"    Applied {len(processing_mapping)} processing method mappings")

    # --- 4. Varietal mappings ---
    varietal_mappings_path = Path(__file__).parent.parent / "database" / "varietal_mappings.json"
    if varietal_mappings_path.exists():
        print("  Updating variety_canonical from varietal mappings...")
        with open(varietal_mappings_path, encoding="utf-8") as f:
            mapping_data = json.load(f)

        varietal_mapping = {}
        for mapping in mapping_data:
            original_name = mapping.get("original_name", "")
            canonical_names = mapping.get("canonical_names", [])
            if original_name and canonical_names:
                varietal_mapping[original_name] = canonical_names

        # Create temp table for varietal mapping lookups
        conn.execute("DROP TABLE IF EXISTS temp_varietal_mappings_refresh")
        conn.execute("""
            CREATE TEMPORARY TABLE temp_varietal_mappings_refresh (
                original_name VARCHAR,
                canonical_names VARCHAR[]
            )
        """)
        if varietal_mapping:
            mapping_rows = [(original, canonical) for original, canonical in varietal_mapping.items()]
            conn.executemany("INSERT INTO temp_varietal_mappings_refresh VALUES (?, ?)", mapping_rows)

        # Update variety_canonical and variety_canonical_slugs for all origins that have a variety
        conn.execute("""
            UPDATE origins
            SET variety_canonical = COALESCE(
                    (SELECT vm.canonical_names
                     FROM temp_varietal_mappings_refresh vm
                     WHERE LOWER(origins.variety) = LOWER(vm.original_name)
                     LIMIT 1),
                    CASE
                        WHEN variety = '' THEN CAST([] AS VARCHAR[])
                        ELSE CAST([variety] AS VARCHAR[])
                    END
                ),
                variety_canonical_slugs = list_transform(
                    COALESCE(
                        (SELECT vm.canonical_names
                         FROM temp_varietal_mappings_refresh vm
                         WHERE LOWER(origins.variety) = LOWER(vm.original_name)
                         LIMIT 1),
                        CASE
                            WHEN variety = '' THEN CAST([] AS VARCHAR[])
                            ELSE CAST([variety] AS VARCHAR[])
                        END
                    ),
                    x -> normalize_varietal_name(x)
                )
            WHERE variety IS NOT NULL
        """)

        conn.execute("DROP TABLE IF EXISTS temp_varietal_mappings_refresh")
        print(f"    Applied {len(varietal_mapping)} varietal mappings")

    # Also update the varietal_mappings database table for API queries
    if varietal_mappings_path.exists():
        conn.execute("DELETE FROM varietal_mappings")
        for mapping in mapping_data:
            original_name = mapping.get("original_name", "")
            canonical_names = mapping.get("canonical_names", [])
            confidence = mapping.get("confidence", 1.0)
            is_compound = mapping.get("is_compound", False)
            separator = mapping.get("separator")
            if original_name and canonical_names:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO varietal_mappings
                    (original_name, canonical_names, confidence, is_compound, separator)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    [original_name, canonical_names, confidence, is_compound, separator],
                )
        print("    Updated varietal_mappings table")

    # --- 5. Refresh all normalized slug columns ---
    print("  Refreshing normalized slug columns...")
    conn.execute("""
        UPDATE origins
        SET region_normalized = normalize_region_name(region),
            farm_normalized = normalize_farm_name(farm),
            process_slug = normalize_process_name(process)
        WHERE region IS NOT NULL OR farm IS NOT NULL OR process IS NOT NULL
    """)

    # --- 6. Refresh all unaccented columns ---
    print("  Refreshing unaccented columns...")
    conn.execute("""
        UPDATE origins
        SET region_unaccented = strip_accents(region),
            producer_unaccented = strip_accents(producer),
            farm_unaccented = strip_accents(farm),
            state_canonical_unaccented = strip_accents(state_canonical)
    """)
    # Note: coffee_beans.name_unaccented is NOT refreshed here because:
    # 1. It's derived from coffee_beans.name which doesn't change during a mapping refresh.
    # 2. DuckDB has a limitation that prevents UPDATE on parent tables referenced by FK constraints.

    conn.commit()

    # Get counts for logging
    result = conn.execute("SELECT COUNT(*) FROM origins").fetchone()
    origins_count = result[0] if result else 0
    result = conn.execute("SELECT COUNT(*) FROM coffee_beans").fetchone()
    beans_count = result[0] if result else 0
    print(f"Canonical data refresh complete: {origins_count} origins, {beans_count} beans updated")


async def main(incremental: bool = False, check_for_changes: bool = False, refresh_mappings: bool = False):
    """Initialize database and load coffee bean data.

    Args:
        incremental: If True, only process new/changed files. If False, full refresh (default).
        check_for_changes: If True (with incremental), verify file checksums to detect changes.
        refresh_mappings: If True, refresh all canonical/normalized columns from current mapping files.
                         When used alone (without --incremental), skips data ingestion entirely and
                         only refreshes canonical columns on the existing database.
    """
    from kissaten.api.fx import update_currency_rates

    if refresh_mappings and not incremental:
        # Mappings-only mode: refresh canonical columns without any data ingestion.
        # No need to rebuild FTS index or recalculate prices since the underlying
        # search-indexed fields (name, roaster, tasting_notes, etc.) and prices
        # haven't changed — only canonical/normalized columns are updated.
        _ensure_connection()
        _register_udfs()
        await refresh_canonical_data()
        conn.close()
        return

    await init_database(incremental=incremental, check_for_changes=check_for_changes)
    # Load currency rates first, before loading coffee data (which calculates USD prices)
    await update_currency_rates(conn)
    await load_coffee_data(
        data_dir=Path(__file__).parent.parent.parent.parent / "data" / "roasters",
        incremental=incremental,
        check_for_changes=check_for_changes,
    )
    if refresh_mappings:
        await refresh_canonical_data()
    await load_tasting_notes_categories()
    # Rebuild the FTS index after all data is loaded. The mappings-only mode
    # (refresh_mappings without incremental) returns above before any data is
    # ingested, so reaching this point always means load_coffee_data ran and
    # the FTS source must be rebuilt — including `--incremental --refresh-mappings`,
    # which loads new beans in addition to refreshing canonical columns.
    ensure_fts_index()
    conn.close()


if __name__ == "__main__":
    import asyncio

    # Check for incremental mode via environment variable
    incremental_mode = os.environ.get("KISSATEN_INCREMENTAL", "0") == "1"
    check_for_changes_mode = os.environ.get("KISSATEN_CHECK_FOR_CHANGES", "0") == "1"
    refresh_mappings_mode = os.environ.get("KISSATEN_REFRESH_MAPPINGS", "0") == "1"
    asyncio.run(
        main(
            incremental=incremental_mode,
            check_for_changes=check_for_changes_mode,
            refresh_mappings=refresh_mappings_mode,
        )
    )
