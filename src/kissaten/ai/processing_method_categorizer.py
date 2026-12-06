
import asyncio
import json
import logging
import os
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path

import dotenv
import duckdb
import logfire

# Typer CLI
import typer
from pydantic import BaseModel, Field, field_validator
from pydantic_ai import Agent
from rich.console import Console
from rich.progress import BarColumn, Progress, TaskProgressColumn, TextColumn, TimeElapsedColumn, TimeRemainingColumn
from rich.table import Table

app = typer.Typer()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)
console = Console()

# Load environment variables from .env file
dotenv.load_dotenv()

logfire.configure(scrubbing=False)
logfire.instrument_pydantic_ai()


class ProcessingMethodMapping(BaseModel):
    """Model for mapping between original and common processing method names."""

    original_name: str = Field(
        description="The original processing method name from the dataset"
    )
    common_name: str = Field(
        description="The standardized common name for this processing method"
    )
    confidence: float = Field(
        default=1.0,
        description="Confidence score for this mapping (0-1)"
    )

    @field_validator("original_name", "common_name")
    @classmethod
    def clean_names(cls, v):
        """Clean up names by stripping whitespace and fixing common issues."""
        if v:
            v = v.strip()
            # Remove trailing quotes or apostrophes
            while v and v[-1] in ["'", '"']:
                v = v[:-1]
        return v


class ProcessingMethodBatch(BaseModel):
    """Model for a batch of processing method mappings."""

    mappings: list[ProcessingMethodMapping] = Field(
        description="List of processing method mappings"
    )
    batch_index: int = Field(
        default=0,
        description="Index of the current batch (0-based)"
    )
    total_batches: int = Field(
        default=1,
        description="Total number of batches"
    )


class ConflictResolution(BaseModel):
    """Model for resolving conflicts between different mappings."""

    original_names: list[str] = Field(
        description="List of original names that map to the same common name"
    )
    common_name: str = Field(
        description="The common name they all map to"
    )
    should_merge: bool = Field(
        description="Whether these should actually be merged"
    )
    reason: str = Field(
        description="Explanation for the merge decision"
    )


def _pick_representative(
    occurrences: list[tuple[int, dict]],
    *,
    name_field: str,
    canonical_matches: Callable[[dict], bool],
) -> tuple[int, dict]:
    """Pick the "nicest" entry from a redundant case-variant group.

    The choice is deterministic and mirrors the human intuition for which
    case-variant to keep:

    1. Prefer an ``original_name`` that contains at least one lowercase letter
       (i.e. it is NOT all-caps).
    2. Then prefer the highest ``confidence`` (float, default 1.0).
    3. Then prefer an ``original_name`` that equals the canonical value
       (case-insensitive, for single-canonical entries).
    4. Tie-break: the earliest position in the file.

    ``occurrences`` is a list of ``(index, entry)`` pairs in file order.
    """
    import math

    def sort_key(item: tuple[int, dict]) -> tuple:
        index, entry = item
        name = str(entry.get(name_field, "") or "")
        has_lowercase = any(ch.islower() for ch in name)
        confidence = float(entry.get("confidence", 1.0) or 1.0)
        if math.isnan(confidence):
            confidence = 1.0
        matches_canonical = bool(canonical_matches(entry))
        # ``not has_lowercase`` first so lowercase-having entries sort first;
        # ``-confidence`` so higher confidence wins; ``not matches_canonical``
        # so matching entries sort first; ``index`` so the earliest position
        # wins as the final tie-break.
        return (not has_lowercase, -confidence, not matches_canonical, index)

    return min(occurrences, key=sort_key)


def _dedupe_duplicate_groups(
    data: list[dict],
    *,
    name_field: str,
    canonical_signature: Callable[[dict], object],
    canonical_matches: Callable[[dict], bool],
) -> tuple[list[dict], list[dict]]:
    """Collapse redundant case-variant duplicate entries within ``data``.

    Groups entries by ``str(original_name).lower()`` to mirror the database's
    case-insensitive join (``LOWER(...) = LOWER(...)``). For each group with
    more than one entry:

    * If every entry shares the same canonical signature, the group is
      **redundant** (pure case-variants mapping to identical canonicals).
      Keep ONE representative entry (via :func:`_pick_representative`) and
      drop the rest into the returned ``dropped`` list.
    * If the signatures differ, the group is a genuine **conflict** that
      requires human review: every entry is kept unchanged (never auto-resolved).

    The order of all kept entries matches the original file order.

    Parameters
    ----------
    data:
        List of mapping dicts in the same shape as the JSON file.
    name_field:
        The key holding the original name (e.g. ``"original_name"``).
    canonical_signature:
        A function mapping an entry to a hashable signature of its canonical
        value(s). Two entries are "the same canonical" iff their signatures
        compare equal.
    canonical_matches:
        A function returning ``True`` when an entry's ``original_name`` equals
        its canonical value (case-insensitive, single-canonical entries only).

    Returns
    -------
    (deduped_data, dropped_entries)
        ``deduped_data`` has ZERO redundant groups remaining -- any group with
        more than one entry left is a genuine conflict. ``dropped_entries``
        holds the entries removed from redundant groups, in file order.
    """
    from collections import defaultdict

    groups: dict[str, list[tuple[int, dict]]] = defaultdict(list)
    for index, item in enumerate(data):
        key = str(item.get(name_field, "") or "").lower()
        groups[key].append((index, item))

    kept_indexes: list[int] = []
    dropped: list[dict] = []

    for occurrences in groups.values():
        if len(occurrences) <= 1:
            kept_indexes.append(occurrences[0][0])
            continue

        signatures = {canonical_signature(entry) for _, entry in occurrences}
        if len(signatures) > 1:
            # Genuine conflict: keep every entry untouched, do NOT auto-resolve.
            kept_indexes.extend(index for index, _ in occurrences)
            continue

        # Redundant group: keep one representative, drop the rest.
        representative_index, _ = _pick_representative(
            occurrences, name_field=name_field, canonical_matches=canonical_matches
        )
        kept_indexes.append(representative_index)
        for index, entry in occurrences:
            if index != representative_index:
                dropped.append(entry)

    deduped = [data[i] for i in sorted(kept_indexes)]
    return deduped, dropped


class ProcessCategorizer:
    def __init__(self, database_path: Path, mappings_file: Path | None = None):
        self.database_path = database_path
        self.mappings_file = mappings_file or Path(__file__).parent.parent / "database/processing_methods_mappings.json"
        self.agent = self._create_agent()
        self.merge_agent = self._create_merge_agent()
        self.conflict_agent = self._create_conflict_resolution_agent()
        # Merge + conflict dispatch: ``jev`` (default) uses the TypeSafe Jev
        # engine, ``llm`` keeps the legacy Gemini merge/conflict agents.
        # Categorization always uses the LLM.
        self._engine = os.environ.get("KISSATEN_PROCESS_ENGINE", "jev").strip().lower()
        self._jev_engine = None
        self._jev_disabled = False

    def _get_jev_engine(self):
        """Return the Jev engine, or ``None`` to use the LLM merge/conflict agents.

        Lazily constructs the engine and permanently disables it (for this
        instance) on any construction failure, so a missing key or a broken
        install degrades to the LLM agents instead of failing the run.
        """
        if self._engine == "llm" or self._jev_disabled:
            return None
        if self._jev_engine is not None:
            return self._jev_engine
        try:
            from .jev.process_agent import ProcessJevEngine

            self._jev_engine = ProcessJevEngine(self.mappings_file)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Jev process engine unavailable ({type(e).__name__}: {e}); using LLM merge/conflict agents")
            self._jev_disabled = True
        return self._jev_engine

    def _disable_jev_engine(self) -> None:
        """Stop using the Jev engine after a runtime failure (fall back to LLM)."""
        self._jev_engine = None
        self._jev_disabled = True

    def _create_agent(self) -> Agent[None, ProcessingMethodBatch]:
        """Create the main categorization agent."""
        system_prompt = """
        You are an expert in coffee processing methods with deep knowledge of coffee production.
        Your task is to map coffee processing method names to standardized common names.

        CRITICAL RULES:
        1. ONLY merge names that refer to the EXACT SAME process
        2. DO NOT merge different processes even if they're similar
        3. Consider these distinct categories that should NEVER be merged:
           - Natural/Dry vs Washed/Wet vs Honey/Pulped Natural vs Semi-washed
           - Different fermentation methods (aerobic vs anaerobic)
           - Different drying methods (sun-dried vs mechanical)
           - Different decaffeination methods (EA vs Swiss Water vs CO2)

        Examples of CORRECT merges:
        - "Natural" and "Natural Process" → "Natural"
        - "EA Decaf" and "Ethyl Acetate Decaffeinated" → "Ethyl Acetate Decaf"
        - "Honey" and "Pulped Natural" → "Honey"

        Examples of INCORRECT merges (keep separate):
        - "Natural" and "Semi-washed" (different base processes)
        - "Anaerobic Natural" and "Natural" (different fermentation type)
        - "Black Honey" and "Red Honey" (different honey levels)
        - "Swiss Water Decaf" and "EA Decaf" (different decaf methods)

        Things that should NOT prevent merging:
        - Different ordering of the same steps in the name
        - Adverbs like "carefully", "slowly", "gently"
        - Time/duration info (e.g. "48hrs", "72 hour")
        - Punctuation differences (+, comma, "and", "with")
        - Abbreviations (e.g. "Coco" = "Coconut")
        - "Fully Washed" = "Washed" (same process)

        When standardizing names:
        - Use the most descriptive common term
        - Fix capitalization and typos
        - Remove time/duration details
        - Remove redundant words but keep important qualifiers
        - Preserve distinctions between fundamentally different processes
        """
        return Agent(
            "google:gemini-3.5-flash",
            output_type=ProcessingMethodBatch,
            system_prompt=system_prompt,
        )

    def _create_merge_agent(self) -> Agent[None, ProcessingMethodBatch]:
        """Create agent specifically for reviewing and merging common names."""
        system_prompt = """
        You are a coffee processing expert reviewing existing categorizations.
        Your task is to identify common names that should be merged because they refer to the same process.

        Only keep names separate if they represent fundamentally different processes
        (different base method, different fermentation type, different substrates).

        Things that should NOT prevent merging:
        - Different ordering of the same steps
        - Adverbs or adjectives ("carefully", "slowly")
        - Time/duration info ("48hrs", "72 hour")
        - Punctuation (+ vs , vs "and" vs "with")
        - Abbreviations ("Coco" = "Coconut")
        - "Fully Washed" = "Washed"

        Examples of valid merges:
        - "Natural" and "Natural Process" → "Natural"
        - "EA Decaf" and "Ethyl Acetate Decaffeinated" → "Ethyl Acetate Decaf"
        - "Pulped Natural" and "Honey Process" → "Honey"
        - "Fully Washed" and "Washed" → "Washed"
        - "Natural + Coconut" and "Coco Natural" → "Natural, Coconut"

        Examples to keep separate:
        - "Natural Anaerobic" and "Natural" (different fermentation)
        - "Yellow Honey" and "Red Honey" (different removal percentages)
        - "Swiss Water Decaf" and "EA Decaf" (different decaf methods)
        """
        return Agent(
            "google:gemini-3.5-flash",
            output_type=ProcessingMethodBatch,
            system_prompt=system_prompt,
        )

    def _create_conflict_resolution_agent(self) -> Agent[None, ConflictResolution]:
        """Create agent for resolving mapping conflicts."""
        system_prompt = """
        You are a coffee processing expert resolving conflicts in processing method mappings.
        When multiple original names map to the same common name, determine if they truly
        represent the same process or if they should be kept separate.

        MERGE these — they are the same process:
        - Different ordering of the same steps (e.g. "Washed, Yeast Inoculation + Thermal Shock"
          vs "Yeast Inoculated, Thermal Shock, Washed") — listing order is not process order
        - Adverbs or adjectives that don't change the core process (e.g. "carefully", "slowly")
        - With vs without time/duration info (e.g. "Oxydator Natural (48hrs)" vs "Oxydator Natural")
        - Punctuation/formatting differences (+ vs , vs "and")
        - Abbreviations or informal names for the same thing (e.g. "Coco Natural" = "Coconut Natural")
        - Implied vs explicit sub-steps when the overall process is clearly the same
          (e.g. "Natural + Coconut" and "Coco Natural" both mean natural processing with coconut)

        KEEP SEPARATE only when the core processing method is fundamentally different:
        - Natural vs Washed vs Honey (different base methods)
        - Aerobic vs Anaerobic fermentation
        - Different decaffeination methods (EA vs Swiss Water vs CO2)
        - Different honey levels (Black vs Red vs Yellow) if explicitly distinguished
        - Genuinely different fermentation substrates (e.g. lychee vs mango)
        """
        return Agent(
            "google:gemini-3.5-flash",
            output_type=ConflictResolution,
            system_prompt=system_prompt,
        )

    @lru_cache(maxsize=1)
    def load_mappings(self) -> dict[str, ProcessingMethodMapping]:
        """Load existing mappings from JSON file with caching.

        Raises ``ValueError`` if the file contains duplicate ``original_name``
        entries, so callers can fix the file by hand rather than silently losing
        data via dict overwrite.
        """
        if not self.mappings_file.exists():
            logger.info(f"No existing mappings file at {self.mappings_file}")
            return {}

        try:
            with open(self.mappings_file, encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            logger.error(f"Error loading mappings: {e}")
            return {}

        issues = self.validate_mappings(data)
        duplicates = [i for i in issues if i["occurrences"] > 1]
        if duplicates:
            for issue in duplicates:
                logger.error(
                    f"Duplicate original_name '{issue['original_name']}' appears "
                    f"{issue['occurrences']} times in {self.mappings_file}"
                )
                for common in issue["common_names"]:
                    logger.error(f"    common_name={common!r}")
            raise ValueError(
                f"{self.mappings_file} contains {len(duplicates)} duplicate original_name "
                f"entries; resolve them with `uv run kissaten-pm validate-mappings`."
            )

        mappings = {}
        for item in data:
            mapping = ProcessingMethodMapping(**item)
            mappings[mapping.original_name] = mapping

        logger.info(f"Loaded {len(mappings)} existing mappings")
        return mappings

    def validate_mappings(self, data: list[dict] | None = None) -> list[dict]:
        """Validate ``self.mappings_file`` for duplicate ``original_name`` entries.

        Thin wrapper around :meth:`validate_mappings_static` that reads the
        configured mappings file when no ``data`` is provided.
        """
        if data is None:
            if not self.mappings_file.exists():
                return []
            with open(self.mappings_file, encoding="utf-8") as f:
                data = json.load(f)
        return ProcessCategorizer.validate_mappings_static(data)

    @staticmethod
    def validate_mappings_static(data: list[dict]) -> list[dict]:
        """Validate a list of processing method mapping dicts for duplicates.

        The contract for the mappings file is "one canonical mapping per
        original name". A duplicate original_name entry is a bug, because the
        ``dict``-keyed loader silently drops all but the last occurrence, hiding
        data loss and (worse) letting two different ``common_name`` values
        coexist for the same input on different runs of the categorizer.

        Duplicates are detected *case-insensitively* to match the database
        lookup behaviour. The in-memory dict in ``db.load_coffee_data`` is keyed
        by ``lower(original_name)`` and looked up with ``process_value.lower()``,
        mirroring the varietal SQL ``LOWER()`` join. Two entries like
        ``"Washed"`` and ``"WASHED"`` will both write to the same dict slot on
        load (last-writer-wins), and any scraped value that lowercases to
        ``"washed"`` will resolve to that slot. The validator surfaces this as
        a single lookup-key group so the file can be resolved once at mapping
        time, not silently at lookup time.

        Note: multiple *original* names legitimately map to the same
        ``common_name`` -- that is the whole point of the merge step. This
        validator only checks for duplicate ``original_name`` keys.

        Parameters
        ----------
        data:
            List of mapping dicts in the same shape as the JSON file.

        Returns
        -------
        list[dict]
            A list of issues, one per offending group. Each issue contains:

            * ``original_name`` -- the case-folded lookup key (e.g.
              ``"washed"`` for both ``"Washed"`` and ``"WASHED"``)
            * ``original_names`` -- list of the actual ``original_name``
              strings as they appear in the file, preserving case
            * ``occurrences`` -- number of times this lookup key appears
            * ``common_names`` -- list of the ``common_name`` strings for each
              occurrence (in file order)
            * ``is_conflict`` -- ``True`` if any two occurrences disagree on
              ``common_name`` (the dangerous case), ``False`` if they are
              merely redundant
            * ``indexes`` -- list of 0-based line indexes into the source list
              (useful for editing the JSON file)
        """
        by_key: dict[str, list[tuple[int, dict]]] = {}
        for index, item in enumerate(data):
            name = item.get("original_name", "") or ""
            # Case-fold so case-only differences are treated as duplicates,
            # matching the practical reality of how scraped data collides.
            key = name.lower()
            by_key.setdefault(key, []).append((index, item))

        issues: list[dict] = []
        for key, occurrences in by_key.items():
            if len(occurrences) <= 1:
                continue

            common_names = [item.get("common_name", "") for _, item in occurrences]
            unique_common = set(common_names)
            issues.append(
                {
                    "original_name": key,
                    "original_names": [item.get("original_name", "") for _, item in occurrences],
                    "occurrences": len(occurrences),
                    "common_names": common_names,
                    "indexes": [index for index, _ in occurrences],
                    "is_conflict": len(unique_common) > 1,
                }
            )

        return issues

    @staticmethod
    def dedupe_mappings_static(data: list[dict]) -> tuple[list[dict], list[dict]]:
        """Collapse redundant case-variant duplicate mappings in ``data``.

        Because :meth:`validate_mappings_static` groups by ``lower()`` only,
        every entry in a redundant group is a pure case-variant of the same
        string, so collapsing is provably safe. Each redundant group (all
        entries mapping to the IDENTICAL ``common_name``) is reduced to one
        representative entry; genuine conflicts (different ``common_name``)
        are left fully intact for human review.

        Returns ``(deduped_data, dropped_entries)``. ``deduped_data`` has ZERO
        redundant groups remaining -- any group with more than one entry left
        is a real conflict.
        """
        name_field = "original_name"
        canonical_field = "common_name"

        def canonical_signature(item: dict) -> object:
            return item.get(canonical_field, "") or ""

        def canonical_matches(item: dict) -> bool:
            return str(item.get(name_field, "") or "").lower() == str(item.get(canonical_field, "") or "").lower()

        return _dedupe_duplicate_groups(
            data,
            name_field=name_field,
            canonical_signature=canonical_signature,
            canonical_matches=canonical_matches,
        )

    def print_validation_report(self, issues: list[dict]) -> None:
        """Print a validation report for ``self.mappings_file``."""
        ProcessCategorizer.print_validation_report_static(issues, self.mappings_file)

    @staticmethod
    def print_validation_report_static(issues: list[dict], source: Path | str) -> None:
        """Pretty-print a validation report to the console.

        Designed to be useful both interactively (rich colors/tables) and when
        the command is wired into a CI check (clear non-zero exit behaviour is
        handled by the caller, not here).
        """
        if not issues:
            console.print(f"[bold green]OK[/bold green] No duplicate original_name entries in {source}")
            return

        conflicts = [i for i in issues if i["is_conflict"]]
        redundant = [i for i in issues if not i["is_conflict"]]

        summary = Table(title="Processing Method Mapping Validation")
        summary.add_column("Metric", style="cyan")
        summary.add_column("Count", style="magenta")
        summary.add_row("Total duplicate groups", str(len(issues)))
        summary.add_row("Conflicting common_name", str(len(conflicts)))
        summary.add_row("Redundant (same common_name)", str(len(redundant)))
        console.print(summary)

        if conflicts:
            table = Table(title="Conflicting Original Names (must be fixed)")
            table.add_column("Lookup key (lowercased)", style="red")
            table.add_column("Case variants in file", style="cyan")
            table.add_column("Occurrences", style="magenta")
            table.add_column("Conflicting common_name", style="yellow")

            for issue in conflicts:
                variants = ", ".join(f"{n!r}" for n in issue["original_names"])
                rendered = " | ".join(repr(c) for c in issue["common_names"])
                table.add_row(issue["original_name"], variants, str(issue["occurrences"]), rendered)
            console.print(table)

        if redundant:
            console.print("\n[yellow]Redundant duplicates (same common_name, safe to delete):[/yellow]")
            for issue in redundant:
                variants = ", ".join(f"{n!r}" for n in issue["original_names"])
                console.print(
                    f"  • lookup {issue['original_name']!r} x{issue['occurrences']} "
                    f"(variants: {variants}) -> {issue['common_names'][0]!r}"
                )

    def save_mappings(self, mappings: list[ProcessingMethodMapping]) -> None:
        """Save mappings to JSON file."""
        self.mappings_file.parent.mkdir(parents=True, exist_ok=True)

        mappings_dict = [mapping.model_dump() for mapping in mappings]

        with open(self.mappings_file, "w", encoding="utf-8") as f:
            json.dump(mappings_dict, f, indent=2, ensure_ascii=False)

        logger.info(f"Saved {len(mappings)} mappings to {self.mappings_file}")

    def get_unique_process_names(self) -> list[str]:
        """Get unique processing method names from database."""
        conn = duckdb.connect(str(self.database_path))
        query = """
        SELECT DISTINCT process
        FROM origins
        WHERE process IS NOT NULL AND trim(process) != ''
        ORDER BY process
        """
        result = conn.execute(query).fetchall()
        conn.close()
        return [row[0].strip() for row in result if row[0] and row[0].strip()]

    def detect_conflicts(self, mappings: list[ProcessingMethodMapping]) -> dict[str, list[str]]:
        """Detect potential conflicts in mappings."""
        common_to_originals = {}

        for mapping in mappings:
            if mapping.common_name not in common_to_originals:
                common_to_originals[mapping.common_name] = []
            common_to_originals[mapping.common_name].append(mapping.original_name)

        # Find common names with multiple originals (potential over-merging)
        conflicts = {
            common: originals
            for common, originals in common_to_originals.items()
            if len(originals) > 1
        }

        return conflicts

    async def resolve_conflicts(
        self,
        conflicts: dict[str, list[str]],
        protected_common_names: set[str] | None = None,
    ) -> dict[str, list[str]]:
        """Resolve potential conflicts, preferring the Jev engine.

        Dispatches to the TypeSafe Jev conflict engine when available and falls
        back to the legacy LLM conflict agent on any failure (permanently
        disabling the engine for this instance).  Returns the same
        ``{common_name: original_names}`` mapping the LLM path returns.
        """
        engine = self._get_jev_engine()
        if engine is not None:
            try:
                result = await engine.resolve_conflicts(conflicts, protected_common_names=protected_common_names)
                for common, note in (result.get("notes") or {}).items():
                    logger.info(f"Jev conflict '{common}': {note}")
                return result.get("resolved", {})
            except Exception as e:  # noqa: BLE001
                logger.error(
                    f"Jev conflict resolution failed ({type(e).__name__}: {e}); falling back to LLM conflict agent"
                )
                self._disable_jev_engine()
        return await self._resolve_conflicts_llm(conflicts, protected_common_names)

    async def _resolve_conflicts_llm(
        self,
        conflicts: dict[str, list[str]],
        protected_common_names: set[str] | None = None,
    ) -> dict[str, list[str]]:
        """Use AI to resolve potential conflicts.

        ``conflicts`` maps a ``common_name`` to the original names currently
        merged under it. The AI decides whether each merge is valid; rejected
        merges (``should_merge=False``) are returned in the ``resolved`` dict
        so the caller can flag them for manual review.

        Pre-existing (reviewed) ``common_name`` values can be passed via
        ``protected_common_names`` (lowercased). When the AI rejects a merge
        under a protected common name, that common name is NOT added to the
        returned set — a reviewed common name is never demoted by an AI reject
        decision — and an informational log line records that the protected
        name was kept. Behavior is unchanged when ``protected_common_names``
        is None or empty.
        """
        resolved = {}

        for common_name, original_names in conflicts.items():
            if len(original_names) <= 1:
                continue

            prompt = f"""
            The following processing methods are all mapped to "{common_name}":
            {', '.join([f'"{name}"' for name in original_names])}

            Should these all be merged into the same common name, or should some be kept separate?
            Consider if they truly represent the same coffee processing method.
            """

            try:
                result = await self.conflict_agent.run(prompt)
                resolution = result.output

                if not resolution.should_merge:
                    logger.warning(
                        f"Conflict detected for '{common_name}': {resolution.reason}"
                    )
                    # A pre-existing reviewed common name is never demoted by an
                    # AI reject: keep it out of the manual-review set and log.
                    if protected_common_names and common_name.lower() in protected_common_names:
                        logger.info(
                            f"Protected common name '{common_name}' kept despite AI reject: {resolution.reason}"
                        )
                        continue
                    # Keep track of conflicts that shouldn't be merged
                    resolved[common_name] = original_names

            except Exception as e:
                logger.error(f"Error resolving conflict for {common_name}: {e}")

        return resolved

    async def categorize_methods_batched(
        self,
        methods: list[str],
        batch_size: int = 50,
        existing_mappings: dict[str, ProcessingMethodMapping] | None = None,
    ) -> list[ProcessingMethodMapping]:
        """Process methods in batches with progress tracking.

        Reviewed mappings win case-insensitively (the database looks up
        ``LOWER(process)`` against ``LOWER(original_name)``): input methods
        whose lowercase form is already mapped (e.g. ``"ea decaf"`` vs a
        reviewed ``"EA Decaf"``) are skipped, and any LLM output that would
        collide with a reviewed ``original_name`` is dropped so the pre-existing
        entry wins. The returned list starts with the existing mapping values
        and appends the new mappings.
        """

        existing_mappings = existing_mappings or {}

        # Case-insensitive skip: an already-mapped method is never re-sent to
        # the AI, even under a different case. An exact-match filter would
        # manufacture case-variant duplicates like "Washed" + "washed".
        existing_lower = {name.lower() for name in existing_mappings}
        new_methods = [m for m in methods if m.lower() not in existing_lower]

        if not new_methods:
            console.print("[green]All processing methods already have mappings![/green]")
            return list(existing_mappings.values())

        all_mappings = list(existing_mappings.values())

        # Get existing common names for context
        existing_common_names = set(m.common_name for m in existing_mappings.values())

        total_batches = (len(new_methods) + batch_size - 1) // batch_size

        with Progress(
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TaskProgressColumn(),
            TimeElapsedColumn(),
            TimeRemainingColumn(),
            transient=True,
        ) as progress:
            task = progress.add_task("Categorizing processing methods", total=total_batches)

            for batch_idx in range(total_batches):
                start_idx = batch_idx * batch_size
                end_idx = min(start_idx + batch_size, len(new_methods))
                batch = new_methods[start_idx:end_idx]

                prompt = f"""
                Categorize these {len(batch)} coffee processing methods.
                Map each to a standardized common name.

                Methods to categorize:
                {chr(10).join([f'{i+1}. "{name}"' for i, name in enumerate(batch)])}

                Existing common names to consider (use these when appropriate):
                {', '.join(sorted(existing_common_names)) if existing_common_names else 'None yet'}

                Remember: Only merge methods that are truly the same process.
                Keep different processes separate even if similar.
                """

                try:
                    result = await self.agent.run(prompt)
                    batch_mappings = result.output.mappings

                    # Validate mappings
                    validated_mappings = []
                    for mapping in batch_mappings:
                        # Ensure original name is from our batch
                        if mapping.original_name not in batch:
                            logger.warning(f"Skipping hallucinated mapping: {mapping.original_name}")
                            continue

                        # Pre-existing (reviewed) mapping wins over an LLM copy,
                        # even when the two differ only by case.
                        if mapping.original_name.lower() in existing_lower:
                            logger.info(
                                f"Skipping batch mapping '{mapping.original_name}' — "
                                "collides with existing reviewed mapping (case-insensitive)"
                            )
                            continue

                        validated_mappings.append(mapping)
                        existing_common_names.add(mapping.common_name)

                    all_mappings.extend(validated_mappings)

                except Exception as e:
                    logger.error(f"Error processing batch {batch_idx + 1}: {e}")
                    # Fallback: map to original names
                    for name in batch:
                        all_mappings.append(ProcessingMethodMapping(
                            original_name=name,
                            common_name=name,
                            confidence=0.5
                        ))

                progress.update(task, advance=1)
                await asyncio.sleep(0.5)  # Rate limiting

        return all_mappings

    def print_statistics(self, mappings: list[ProcessingMethodMapping]) -> None:
        """Print statistics about the mappings."""
        common_counts = {}
        for mapping in mappings:
            common_counts[mapping.common_name] = common_counts.get(mapping.common_name, 0) + 1

        # Create table for statistics
        table = Table(title="Processing Method Categorization Statistics")
        table.add_column("Metric", style="cyan")
        table.add_column("Value", style="green")

        table.add_row("Total Original Methods", str(len(mappings)))
        table.add_row("Unique Common Names", str(len(common_counts)))
        table.add_row("Average Methods per Common Name", f"{len(mappings) / len(common_counts):.2f}")

        console.print(table)

        # Show top merged categories
        if len(common_counts) > 0:
            sorted_counts = sorted(common_counts.items(), key=lambda x: x[1], reverse=True)[:10]

            merge_table = Table(title="Top 10 Merged Categories")
            merge_table.add_column("Common Name", style="cyan")
            merge_table.add_column("Count", style="green")

            for name, count in sorted_counts:
                if count > 1:  # Only show actual merges
                    merge_table.add_row(name, str(count))

            console.print(merge_table)

    async def categorize_all_methods(self) -> Path:
        """Main method to categorize all processing methods."""

        # Load existing mappings
        existing_mappings = self.load_mappings()

        # Get all unique method names from database
        all_methods = self.get_unique_process_names()
        logger.info(f"Found {len(all_methods)} unique processing methods in database")

        # Filter out already categorized methods
        methods_to_process = [
            m for m in all_methods
            if m not in existing_mappings
        ]

        if not methods_to_process:
            logger.info("All methods already categorized")
            self.print_statistics(list(existing_mappings.values()))
            return self.mappings_file

        logger.info(f"Processing {len(methods_to_process)} new methods")

        # Categorize new methods
        new_mappings = await self.categorize_methods_batched(
            methods_to_process,
            batch_size=50,
            existing_mappings=existing_mappings
        )

        # The batched categorizer already returns the existing mappings first,
        # followed by the new ones, so no further combine is needed.
        all_mappings = new_mappings

        # Detect and resolve conflicts
        conflicts = self.detect_conflicts(all_mappings)
        if conflicts:
            logger.info(f"Detected {len(conflicts)} potential conflicts")
            # Pre-existing (reviewed) common names are protected: an AI reject
            # can never demote them into the manual-review set.
            protected_common = {m.common_name.lower() for m in existing_mappings.values()}
            unresolved = await self.resolve_conflicts(conflicts, protected_common_names=protected_common)

            if unresolved:
                console.print(f"[yellow]Warning: {len(unresolved)} conflicts require manual review[/yellow]")
                for common, originals in list(unresolved.items())[:5]:
                    console.print(f"  '{common}': {originals[:3]}...")

        # Save mappings
        self.save_mappings(all_mappings)

        # Print statistics
        self.print_statistics(all_mappings)

        return self.mappings_file

    async def review_and_merge_common_names(self) -> None:
        """Review existing common names and suggest additional merges.

        Prefers the TypeSafe Jev merge engine; on any failure it permanently
        disables the engine for this instance and falls back to the legacy LLM
        merge agent.
        """
        engine = self._get_jev_engine()
        if engine is not None:
            try:
                await self._review_and_merge_jev(engine)
                return
            except Exception as e:  # noqa: BLE001
                logger.error(f"Jev merge review failed ({type(e).__name__}: {e}); falling back to LLM merge agent")
                self._disable_jev_engine()
        await self._review_and_merge_llm()

    async def _review_and_merge_jev(self, engine) -> None:
        """Review + apply merges via the Jev engine (fresh file read after a save)."""
        type(self).load_mappings.cache_clear()  # fresh read after a prior save
        mappings = list(self.load_mappings().values())

        if not mappings:
            logger.info("No mappings to review")
            return

        result = await engine.review_merges([m.model_dump() for m in mappings])
        merges = result.get("merges") or {}
        review_components = result.get("review_components") or []
        review_pairs = result.get("review_pairs") or []

        if merges:
            console.print(f"[green]Found {len(merges)} canonical name(s) to merge[/green]")

            # Apply merges
            for mapping in mappings:
                target = merges.get(mapping.common_name)
                if target:
                    mapping.common_name = target

            # Save updated mappings
            self.save_mappings(mappings)
            console.print("[green]✅ Merges applied and saved[/green]")
        else:
            console.print("[yellow]No additional merges suggested[/yellow]")

        if review_components or review_pairs:
            console.print(
                f"[yellow]Warning: {len(review_components)} ambiguous merge group(s) need manual review[/yellow]"
            )
            for members in review_components[:5]:
                console.print(f"  {members}")
            for a, b, score in list(review_pairs)[:5]:
                console.print(f"  '{a}' vs '{b}' (score={score})")

    async def _review_and_merge_llm(self) -> None:
        """Review existing common names and suggest additional merges (LLM agent)."""
        mappings = list(self.load_mappings().values())

        if not mappings:
            logger.info("No mappings to review")
            return

        # Get unique common names
        common_names = sorted(set(m.common_name for m in mappings))

        console.print(f"[cyan]Reviewing {len(common_names)} common names for potential merges...[/cyan]")

        # Process in batches
        batch_size = 20
        merge_suggestions = {}

        for i in range(0, len(common_names), batch_size):
            batch = common_names[i:i+batch_size]

            prompt = f"""
            Review these coffee processing method names and identify which should be merged:
            {chr(10).join([f'- "{name}"' for name in batch])}

            Only suggest merges for names that clearly refer to the SAME process.
            Be conservative - when in doubt, keep them separate.

            Return mappings where original_name is the current name and common_name is what it should be merged to.
            """

            try:
                result = await self.merge_agent.run(prompt)
                for mapping in result.output.mappings:
                    if mapping.original_name != mapping.common_name:
                        merge_suggestions[mapping.original_name] = mapping.common_name

            except Exception as e:
                logger.error(f"Error reviewing batch: {e}")

        if merge_suggestions:
            console.print(f"[green]Found {len(merge_suggestions)} potential merges[/green]")

            # Apply merges
            for mapping in mappings:
                if mapping.common_name in merge_suggestions:
                    mapping.common_name = merge_suggestions[mapping.common_name]

            # Save updated mappings
            self.save_mappings(mappings)
            console.print("[green]✅ Merges applied and saved[/green]")
        else:
            console.print("[yellow]No additional merges suggested[/yellow]")

@app.command()
def validate_mappings(
    mappings_file: Path = typer.Option(
        Path(__file__).parent.parent / "database/processing_methods_mappings.json",
        "--mappings-file",
        help="Path to the processing_methods_mappings.json file to validate",
    ),
    allow_redundant: bool = typer.Option(
        False,
        "--allow-redundant",
        help="Only fail on duplicates with conflicting common_name; allow harmless duplicates that agree.",
    ),
):
    """Validate that each original_name appears at most once in the mappings file.

    Exits with a non-zero status if any duplicate is found, making this command
    suitable for use as a CI check (e.g. ``uv run kissaten-pm validate-mappings``).
    """
    if not mappings_file.exists():
        console.print(f"[red]Mappings file not found: {mappings_file}[/red]")
        raise typer.Exit(code=1)

    with open(mappings_file, encoding="utf-8") as f:
        data = json.load(f)

    issues = ProcessCategorizer.validate_mappings_static(data)

    if allow_redundant:
        issues = [issue for issue in issues if issue["is_conflict"]]

    ProcessCategorizer.print_validation_report_static(issues, mappings_file)

    if issues:
        raise typer.Exit(code=1)


# CLI entrypoint
@app.command()
def categorize(
    review_and_merge: bool = typer.Option(
        False,
        "--review-and-merge",
        help="Run the review and merge phase after categorization"
    ),
    database_path: Path = typer.Option(
        Path(__file__).parent.parent.parent.parent / "data/kissaten.duckdb",
        "--database-path",
        help="Path to the DuckDB database file"
    ),
):
    """Categorize coffee processing methods, optionally review and merge common names."""
    async def run():
        categorizer = ProcessCategorizer(database_path)
        console.print("[bold cyan]Starting coffee processing method categorization...[/bold cyan]")
        output_file = await categorizer.categorize_all_methods()
        console.print(f"[green]✅ Categorization complete! Results saved to {output_file}[/green]")
        if review_and_merge:
            console.print("\n[bold cyan]Reviewing common names for additional merges...[/bold cyan]")
            await categorizer.review_and_merge_common_names()
            console.print("[green]🔄 Review complete![/green]")
    asyncio.run(run())


if __name__ == "__main__":
    app()
