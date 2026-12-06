"""Head-to-head comparison: Jev hybrid vs the incumbent Gemini ``ProcessCategorizer``.

Runs the same benchmark data through three categorizers and scores them
identically:

* **Jev hybrid** — ``run_categorize(..., use_llm=True)`` (Jev Choice questions +
  the Gemini canonical-name fallback).
* **Jev only** — ``run_categorize(..., use_llm=False)`` (no Gemini fallback).
* **Incumbent** — the production ``kissaten.ai.processing_method_categorizer``
  agent (``google:gemini-3.5-flash``), called directly with the exact prompt
  strings from ``categorize_methods_batched`` / ``review_and_merge_common_names``
  / ``resolve_conflicts``.

Modes:
* default "artifact" mode uses ``prepare_benchmark`` as before (a canonical whose
  only alias is the held-out original disappears);
* ``--realistic`` uses ``prepare_benchmark(..., keep_canonicals=True)``: the full
  catalogue survives, only the held-out originals are hidden from the lookup and
  alias lists.

Run commands (from the repo root)::

    uv run python scripts/jev_process_compare_llm.py --suite categorize --limit 48
    uv run python scripts/jev_process_compare_llm.py --suite categorize --limit 24
    uv run python scripts/jev_process_compare_llm.py --suite categorize --limit 48 --realistic
    uv run python scripts/jev_process_compare_llm.py --suite categorize --limit 24 --realistic
    uv run python scripts/jev_process_compare_llm.py --suite merge
    uv run python scripts/jev_process_compare_llm.py --suite conflicts
    uv run python scripts/jev_process_compare_llm.py --suite all --json

The incumbent module calls ``logfire.configure(scrubbing=False)`` (stdout
console) at import time, so this harness reconfigures logfire after importing it
(console to stderr, or fully off with ``--no-logfire``) to keep ``--json`` stdout
machine-readable.  The script never writes files and exits 1 on fatal setup
errors.  Requires ``TYPESAFE_API_KEY`` and ``GOOGLE_API_KEY`` in ``.env``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, cast

from dotenv import load_dotenv

load_dotenv()

# ---------------------------------------------------------------------------
# Imports (all before logfire is reconfigured: both the incumbent and the Jev
# adapter import chain call logfire.configure at import time)
# ---------------------------------------------------------------------------

try:
    from kissaten.ai.processing_method_categorizer import (
        ProcessCategorizer,
        ProcessingMethodBatch,
        ProcessingMethodMapping,
    )

    INCUMBENT_IMPORT_ERROR: str | None = None
except Exception as exc:  # noqa: BLE001
    ProcessCategorizer = None  # type: ignore[assignment,misc]
    ProcessingMethodBatch = None  # type: ignore[assignment,misc]
    ProcessingMethodMapping = None  # type: ignore[assignment,misc]
    INCUMBENT_IMPORT_ERROR = f"{type(exc).__name__}: {exc}"

from kissaten.ai.jev.agent import MODEL_PIN_DEFAULT, set_logfire_enabled  # noqa: E402
from kissaten.ai.jev.process_agent import run_categorize, run_conflicts, run_merge_review  # noqa: E402
from kissaten.ai.jev.process_common import (  # noqa: E402
    CONFLICT_GOLDEN_SET,
    MERGE_GOLDEN_SET,
    build_categorize_benchmark,
    build_vocabulary,
    canonical_key,
    load_mappings_file,
    mapping_key,
    mapping_matches,
    prepare_benchmark,
)

try:
    import logfire as _logfire
except ImportError:  # pragma: no cover
    _logfire = None

LLM_MODEL_ID = "google:gemini-3.5-flash"
LLM_BATCH_SIZE = 50  # production ``categorize_methods_batched`` default


# ---------------------------------------------------------------------------
# Logfire (console disabled / stderr; never pollutes --json stdout)
# ---------------------------------------------------------------------------


def _configure_logfire(no_logfire: bool) -> bool:
    """Reconfigure the logfire the incumbent configured at import time.

    ``--no-logfire`` turns every sink off; otherwise the console sink is routed
    to stderr so ``--json`` output on stdout stays machine-readable.
    """
    if _logfire is None:
        set_logfire_enabled(False)
        return False
    try:
        if no_logfire or os.environ.get("LOGFIRE_DISABLED") == "1":
            _logfire.configure(scrubbing=False, send_to_logfire=False, console=False)
            set_logfire_enabled(False)
            return False
        console_options = getattr(_logfire, "ConsoleOptions", None)
        console = console_options(output=sys.stderr, show_project_link=True) if console_options else False
        _logfire.configure(scrubbing=False, console=console)
        set_logfire_enabled(True)
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"warning: logfire.configure failed ({exc}); continuing without tracing", file=sys.stderr)
        set_logfire_enabled(False)
        return False


# ---------------------------------------------------------------------------
# Exact production prompts (copied verbatim from processing_method_categorizer.py)
# ---------------------------------------------------------------------------


def _categorize_prompt(batch: list[str], existing_common_names: set[str]) -> str:
    return f"""
                Categorize these {len(batch)} coffee processing methods.
                Map each to a standardized common name.

                Methods to categorize:
                {chr(10).join([f'{i+1}. "{name}"' for i, name in enumerate(batch)])}

                Existing common names to consider (use these when appropriate):
                {', '.join(sorted(existing_common_names)) if existing_common_names else 'None yet'}

                Remember: Only merge methods that are truly the same process.
                Keep different processes separate even if similar.
                """


def _merge_prompt(common_names: list[str]) -> str:
    return f"""
            Review these coffee processing method names and identify which should be merged:
            {chr(10).join([f'- "{name}"' for name in common_names])}

            Only suggest merges for names that clearly refer to the SAME process.
            Be conservative - when in doubt, keep them separate.

            Return mappings where original_name is the current name and common_name is what it should be merged to.
            """


def _conflict_prompt(common_name: str, original_names: list[str]) -> str:
    return f"""
            The following processing methods are all mapped to "{common_name}":
            {', '.join([f'"{name}"' for name in original_names])}

            Should these all be merged into the same common name, or should some be kept separate?
            Consider if they truly represent the same coffee processing method.
            """


# Faithful fallback system prompts, copied verbatim from the incumbent
# ``_create_agent`` / ``_create_merge_agent`` / ``_create_conflict_resolution_agent``.
_CATEGORIZE_SYSTEM_PROMPT = """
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

_MERGE_SYSTEM_PROMPT = """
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

_CONFLICT_SYSTEM_PROMPT = """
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


# ---------------------------------------------------------------------------
# Incumbent runner (direct ProcessCategorizer, or faithful manual replication)
# ---------------------------------------------------------------------------


class IncumbentRunner:
    """Wraps the production categorizer's three agents.

    Uses ``ProcessCategorizer`` directly when it constructs under the installed
    pydantic-ai; if construction raises, falls back to the same model id / output
    types / system prompts built with ``Agent(..., instructions=...)``.
    """

    def __init__(self, mappings_file: str) -> None:
        self.error: str | None = None
        self.path_used = "ProcessCategorizer"
        self.cat: Any = None
        self._manual: dict[str, Any] = {}

        if ProcessCategorizer is None:
            self.error = INCUMBENT_IMPORT_ERROR or "incumbent import failed"
            self.path_used = "unavailable"
            return
        try:
            self.cat = ProcessCategorizer(
                database_path=Path("/tmp/kissaten_compare_throwaway.duckdb"),
                mappings_file=Path(mappings_file),
            )
            return
        except Exception as exc:  # noqa: BLE001
            self.error = f"{type(exc).__name__}: {exc}"

        # Faithful manual replication (pydantic-ai 2.x uses ``instructions``).
        from pydantic_ai import Agent

        from kissaten.ai.processing_method_categorizer import ConflictResolution

        self.path_used = "manual Agent(instructions=...)"
        self._manual = {
            "categorize": Agent(
                LLM_MODEL_ID,
                output_type=cast(Any, ProcessingMethodBatch),
                instructions=_CATEGORIZE_SYSTEM_PROMPT,
            ),
            "merge": Agent(
                LLM_MODEL_ID, output_type=cast(Any, ProcessingMethodBatch), instructions=_MERGE_SYSTEM_PROMPT
            ),
            "conflict": Agent(
                LLM_MODEL_ID, output_type=cast(Any, ConflictResolution), instructions=_CONFLICT_SYSTEM_PROMPT
            ),
        }

    def agent(self, kind: str) -> Any:
        if self.cat is not None:
            return {"categorize": self.cat.agent, "merge": self.cat.merge_agent, "conflict": self.cat.conflict_agent}[
                kind
            ]
        return self._manual[kind]

    @property
    def available(self) -> bool:
        return self.cat is not None or bool(self._manual)


def _mapping_list(result: Any) -> list[Any]:
    return list(result.output.mappings)


def _usage_of(result: Any) -> dict[str, int]:
    usage = getattr(result, "usage", None)
    if usage is None:
        return {"requests": 0, "input_tokens": 0, "output_tokens": 0}
    return {
        "requests": int(getattr(usage, "requests", 0) or 0),
        "input_tokens": int(getattr(usage, "input_tokens", 0) or 0),
        "output_tokens": int(getattr(usage, "output_tokens", 0) or 0),
    }


def _add_usage(total: dict[str, int], usage: dict[str, int]) -> None:
    for key in ("requests", "input_tokens", "output_tokens"):
        total[key] = total.get(key, 0) + int(usage.get(key, 0) or 0)


def _mapping_by_method(methods: list[str], result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {method: mapping for method, mapping in zip(methods, result["mappings"])}


# ---------------------------------------------------------------------------
# Incumbent calls
# ---------------------------------------------------------------------------


async def _incumbent_categorize(
    runner: IncumbentRunner, methods: list[str], existing_common_names: set[str]
) -> tuple[dict[str, str], dict[str, int], float]:
    """Run the production categorize prompt in production-sized batches."""
    agent = runner.agent("categorize")
    by_key: dict[str, str] = {}
    usage_totals = {"requests": 0, "input_tokens": 0, "output_tokens": 0}
    start = time.monotonic()
    for index in range(0, len(methods), LLM_BATCH_SIZE):
        batch = methods[index : index + LLM_BATCH_SIZE]
        prompt = _categorize_prompt(batch, existing_common_names)
        result = await agent.run(prompt)
        _add_usage(usage_totals, _usage_of(result))
        for mapping in _mapping_list(result):
            if mapping.original_name not in batch:
                continue  # hallucinated original name
            by_key[mapping_key(mapping.original_name)] = mapping.common_name
            existing_common_names.add(mapping.common_name)
    return by_key, usage_totals, (time.monotonic() - start) * 1000


async def _incumbent_merge(
    runner: IncumbentRunner, common_names: list[str]
) -> tuple[dict[str, str], dict[str, int], float]:
    """Run the production merge prompt over the union of pair names."""
    agent = runner.agent("merge")
    proposals: dict[str, str] = {}
    usage_totals = {"requests": 0, "input_tokens": 0, "output_tokens": 0}
    start = time.monotonic()
    prompt = _merge_prompt(common_names)
    result = await agent.run(prompt)
    _add_usage(usage_totals, _usage_of(result))
    for mapping in _mapping_list(result):
        if mapping.original_name != mapping.common_name:
            proposals[mapping.original_name] = mapping.common_name
    return proposals, usage_totals, (time.monotonic() - start) * 1000


async def _incumbent_conflict(
    runner: IncumbentRunner, common_name: str, originals: list[str]
) -> tuple[bool, dict[str, int], float]:
    """Run the production conflict prompt for one group; returns should_merge."""
    agent = runner.agent("conflict")
    start = time.monotonic()
    result = await agent.run(_conflict_prompt(common_name, originals))
    usage = _usage_of(result)
    return bool(result.output.should_merge), usage, (time.monotonic() - start) * 1000


# ---------------------------------------------------------------------------
# Suites
# ---------------------------------------------------------------------------


async def _compare_categorize(mappings: list[dict], args: argparse.Namespace, runner: IncumbentRunner) -> dict:
    sample = build_categorize_benchmark(mappings, limit=args.limit, seed=args.seed)
    methods = [entry["original_name"] for entry in sample]
    vocabulary, lookup = prepare_benchmark(mappings, sample, cold=False, keep_canonicals=args.realistic)
    canonical_keys = {canonical_key(canonical) for canonical in vocabulary.canonicals}

    jev_hybrid = await run_categorize(
        methods, vocabulary, lookup, model_pin=args.pin, use_llm=True, llm_model=args.llm_model
    )
    jev_only = await run_categorize(
        methods, vocabulary, lookup, model_pin=args.pin, use_llm=False, llm_model=args.llm_model
    )
    hybrid_by_method = _mapping_by_method(methods, jev_hybrid)
    only_by_method = _mapping_by_method(methods, jev_only)

    llm_by_key: dict[str, str] = {}
    llm_usage = {"requests": 0, "input_tokens": 0, "output_tokens": 0}
    llm_latency = 0.0
    if runner.available:
        llm_by_key, llm_usage, llm_latency = await _incumbent_categorize(
            runner, methods, set(vocabulary.canonicals)
        )

    aggregate = {
        "jev_hybrid": {"matched": 0, "total": len(sample)},
        "jev_only": {"matched": 0, "total": len(sample)},
        "llm": {"matched": 0, "total": len(sample)},
    }
    novelty = {"novel": 0, "emitted": 0}
    results: list[dict[str, Any]] = []
    for entry in sample:
        method = entry["original_name"]
        expected = entry["common_name"]
        hybrid = hybrid_by_method.get(method, {})
        only = only_by_method.get(method, {})
        hybrid_got = hybrid.get("common_name")
        only_got = only.get("common_name")
        llm_got = llm_by_key.get(mapping_key(method))
        hybrid_match = mapping_matches(expected, hybrid_got)
        only_match = mapping_matches(expected, only_got)
        llm_match = llm_got is not None and mapping_matches(expected, llm_got)
        if hybrid_match:
            aggregate["jev_hybrid"]["matched"] += 1
        if only_match:
            aggregate["jev_only"]["matched"] += 1
        if llm_match:
            aggregate["llm"]["matched"] += 1
        llm_novel: bool | None = None
        if llm_got is not None:
            novelty["emitted"] += 1
            llm_novel = canonical_key(llm_got) not in canonical_keys
            if llm_novel:
                novelty["novel"] += 1
        results.append(
            {
                "input": method,
                "expected": expected,
                "jev": hybrid_got,
                "jev_source": jev_hybrid["sources"].get(method),
                "jev_matched": hybrid_match,
                "jev_only": only_got,
                "jev_only_matched": only_match,
                "llm": llm_got,
                "llm_matched": llm_match,
                "llm_novel": llm_novel,
            }
        )

    return {
        "suite": "categorize",
        "mode": "realistic" if args.realistic else "artifact",
        "limit": args.limit,
        "seed": args.seed,
        "aggregate": aggregate,
        "novelty": novelty,
        "results": results,
        "timing": {
            "jev_hybrid": {**jev_hybrid["usage_totals"], "latency_ms": round(jev_hybrid["latency_ms"], 1)},
            "jev_only": {**jev_only["usage_totals"], "latency_ms": round(jev_only["latency_ms"], 1)},
            "llm": {**llm_usage, "latency_ms": round(llm_latency, 1)},
        },
    }


def _llm_merges(pair: tuple[str, str], proposals: dict[str, str]) -> bool:
    a, b = pair
    if proposals.get(a) == b or proposals.get(b) == a:
        return True
    return a in proposals and b in proposals and proposals[a] == proposals[b]


async def _compare_merge(mappings: list[dict], args: argparse.Namespace, runner: IncumbentRunner) -> dict:
    vocabulary = build_vocabulary(mappings)
    pairs = [(entry["a"], entry["b"]) for entry in MERGE_GOLDEN_SET]
    golden_merge = [entry["expected"] == "same" for entry in MERGE_GOLDEN_SET]

    jev = await run_merge_review(vocabulary, pairs=pairs, model_pin=args.pin)
    jev_scores = {tuple(score[:2]): score[2] for score in jev["pair_scores"]}

    proposals: dict[str, str] = {}
    llm_usage = {"requests": 0, "input_tokens": 0, "output_tokens": 0}
    llm_latency = 0.0
    if runner.available:
        union_names = sorted({name for pair in pairs for name in pair})
        proposals, llm_usage, llm_latency = await _incumbent_merge(runner, union_names)

    jev_correct = 0
    llm_correct = 0
    results: list[dict[str, Any]] = []
    for pair, expected_merge in zip(pairs, golden_merge):
        score = jev_scores.get(pair)
        jev_merge = score is not None and round(score) == 2
        llm_merge = _llm_merges(pair, proposals)
        jev_ok = jev_merge == expected_merge
        llm_ok = llm_merge == expected_merge
        jev_correct += int(jev_ok)
        llm_correct += int(llm_ok)
        results.append(
            {
                "a": pair[0],
                "b": pair[1],
                "expected_merge": expected_merge,
                "jev_score": score,
                "jev_merge": jev_merge,
                "jev_correct": jev_ok,
                "llm_merge": llm_merge,
                "llm_correct": llm_ok,
                "llm_proposal": {"a->b": proposals.get(pair[0]), "b->a": proposals.get(pair[1])},
            }
        )

    total = len(pairs)
    return {
        "suite": "merge",
        "aggregate": {
            "jev": {"correct": jev_correct, "total": total},
            "llm": {"correct": llm_correct, "total": total},
        },
        "proposals": proposals,
        "results": results,
        "timing": {
            "jev": {**jev["usage_totals"], "latency_ms": round(jev["latency_ms"], 1)},
            "llm": {**llm_usage, "latency_ms": round(llm_latency, 1)},
        },
    }


async def _compare_conflicts(mappings: list[dict], args: argparse.Namespace, runner: IncumbentRunner) -> dict:
    groups = {f"g{index}": list(entry["originals"]) for index, entry in enumerate(CONFLICT_GOLDEN_SET)}
    expected = {f"g{index}": int(entry["expected"]) for index, entry in enumerate(CONFLICT_GOLDEN_SET)}

    jev = await run_conflicts(groups, model_pin=args.pin)
    llm_usage = {"requests": 0, "input_tokens": 0, "output_tokens": 0}
    llm_latency = 0.0

    jev_correct = 0
    llm_correct = 0
    results: list[dict[str, Any]] = []
    for index, entry in enumerate(CONFLICT_GOLDEN_SET):
        field = f"group_{index}"
        key = f"g{index}"
        score = jev["group_scores"].get(field)
        # keep (0) == merge; split/review == do-not-merge (incumbent only has a binary).
        expected_merge = expected[key] == 0
        jev_merge = score is not None and round(score) == 0
        llm_merge: bool | None = None
        if runner.available:
            should_merge, usage, latency = await _incumbent_conflict(runner, entry["common_name"], entry["originals"])
            llm_merge = should_merge
            _add_usage(llm_usage, usage)
            llm_latency += latency
        jev_ok = jev_merge == expected_merge
        llm_ok = llm_merge is not None and llm_merge == expected_merge
        jev_correct += int(jev_ok)
        llm_correct += int(llm_ok)
        results.append(
            {
                "key": key,
                "common_name": entry["common_name"],
                "originals": entry["originals"],
                "expected": expected[key],
                "expected_merge": expected_merge,
                "jev_score": score,
                "jev_merge": jev_merge,
                "jev_correct": jev_ok,
                "llm_should_merge": llm_merge,
                "llm_correct": llm_ok,
                "note": jev["notes"].get(entry["common_name"], ""),
            }
        )

    total = len(CONFLICT_GOLDEN_SET)
    return {
        "suite": "conflicts",
        "aggregate": {
            "jev": {"correct": jev_correct, "total": total},
            "llm": {"correct": llm_correct, "total": total},
        },
        "results": results,
        "timing": {
            "jev": {**jev["usage_totals"], "latency_ms": round(jev["latency_ms"], 1)},
            "llm": {**llm_usage, "latency_ms": round(llm_latency, 1)},
        },
    }


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def _print_categorize(payload: dict) -> None:
    aggregate = payload["aggregate"]
    timing = payload["timing"]
    print(f"== categorize ({payload['mode']} mode, limit={payload['limit']}, seed={payload['seed']}) ==")
    for side in ("jev_hybrid", "jev_only", "llm"):
        stats = aggregate[side]
        pct = 100 * stats["matched"] / stats["total"] if stats["total"] else 0.0
        t = timing[side]
        print(
            f"  {side:<11} {stats['matched']:>2}/{stats['total']} ({pct:.0f}%)  "
            f"tokens in/out/req={t['input_tokens']}/{t['output_tokens']}/{t['requests']}  "
            f"latency={t['latency_ms']:.0f} ms"
        )
    novelty = payload["novelty"]
    rate = 100 * novelty["novel"] / novelty["emitted"] if novelty["emitted"] else 0.0
    print(f"  llm novelty: {novelty['novel']}/{novelty['emitted']} emitted names not in the catalogue ({rate:.0f}%)")
    print(f"  {'input':<52} {'expected':<34} {'jev':<34} {'jev_only':<34} {'llm':<34} src")
    for entry in payload["results"]:
        print(
            f"  {entry['input'][:52]:<52} {str(entry['expected'])[:34]:<34} {str(entry['jev'])[:34]:<34} "
            f"{str(entry['jev_only'])[:34]:<34} {str(entry['llm'])[:34]:<34} {entry['jev_source']}"
        )


def _print_merge(payload: dict) -> None:
    aggregate = payload["aggregate"]
    print("== merge ==")
    for side in ("jev", "llm"):
        stats = aggregate[side]
        print(f"  {side:<4} {stats['correct']}/{stats['total']} ({100 * stats['correct'] / stats['total']:.0f}%)")
    print(f"  llm proposals: {json.dumps(payload['proposals'], ensure_ascii=False)}")
    print(f"  {'pair':<68} {'exp':<7} {'jev':<9} {'llm':<6}")
    for entry in payload["results"]:
        pair = f'"{entry["a"]}" / "{entry["b"]}"'
        marker = "" if (entry["jev_correct"] and entry["llm_correct"]) else "  <-- disagreement/miss"
        print(
            f"  {pair[:68]:<68} {'merge' if entry['expected_merge'] else 'no':<7} "
            f"{'merge' if entry['jev_merge'] else 'no':<9} {'merge' if entry['llm_merge'] else 'no':<6}{marker}"
        )


def _print_conflicts(payload: dict) -> None:
    aggregate = payload["aggregate"]
    print("== conflicts ==")
    for side in ("jev", "llm"):
        stats = aggregate[side]
        print(f"  {side:<4} {stats['correct']}/{stats['total']} ({100 * stats['correct'] / stats['total']:.0f}%)")
    print(f"  {'group':<24} {'exp':<7} {'jev':<7} {'llm':<7}")
    for entry in payload["results"]:
        marker = "" if (entry["jev_correct"] and entry["llm_correct"]) else "  <-- disagreement/miss"
        print(
            f"  {entry['common_name'][:24]:<24} {entry['expected']:<7} "
            f"{'merge' if entry['jev_merge'] else 'keep':<7} "
            f"{'merge' if entry['llm_should_merge'] else 'keep':<7}{marker}"
        )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="jev_process_compare_llm",
        description="Head-to-head: Jev hybrid vs the incumbent Gemini ProcessCategorizer.",
    )
    parser.add_argument(
        "--suite",
        choices=["categorize", "merge", "conflicts", "all"],
        default="categorize",
        help="Which comparison suite to run (default: categorize).",
    )
    parser.add_argument(
        "--mappings-file",
        default="src/kissaten/database/processing_methods_mappings.json",
        help="Processing-method mappings JSON (default: src/kissaten/database/processing_methods_mappings.json)",
    )
    parser.add_argument("--limit", type=int, default=48, help="Categorize sample size (default: 48)")
    parser.add_argument("--seed", type=int, default=42, help="Categorize sampling seed (default: 42)")
    parser.add_argument(
        "--realistic",
        action="store_true",
        help="Keep the full catalogue (all canonicals) while hiding held-out originals from lookup/aliases.",
    )
    parser.add_argument("--runs", type=int, default=1, help="Categorize runs to average (default: 1)")
    parser.add_argument(
        "--pin", default=MODEL_PIN_DEFAULT, help=f"TypeSafe Jev model pin (default: {MODEL_PIN_DEFAULT})"
    )
    parser.add_argument(
        "--llm-model", default="gemini-3.5-flash", help="Gemini model for the Jev composition fallback"
    )
    parser.add_argument("--json", action="store_true", help="Machine-readable JSON output")
    parser.add_argument("--no-logfire", action="store_true", help="Disable Logfire tracing (also LOGFIRE_DISABLED=1)")
    return parser


async def _run(args: argparse.Namespace, mappings: list[dict], runner: IncumbentRunner) -> dict[str, Any]:
    payload: dict[str, Any] = {"incumbent_path": runner.path_used, "incumbent_error": runner.error}
    if args.suite in ("categorize", "all"):
        runs = []
        for _ in range(max(1, args.runs)):
            runs.append(await _compare_categorize(mappings, args, runner))
        payload["categorize"] = runs[0] if len(runs) == 1 else {"runs": runs}
        if args.suite == "all":
            payload["categorize"] = runs[0] if len(runs) == 1 else {"runs": runs}
    if args.suite in ("merge", "all"):
        payload["merge"] = await _compare_merge(mappings, args, runner)
    if args.suite in ("conflicts", "all"):
        payload["conflicts"] = await _compare_conflicts(mappings, args, runner)
    return payload


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _configure_logfire(args.no_logfire)

    try:
        mappings = load_mappings_file(args.mappings_file)
    except Exception as exc:  # noqa: BLE001
        print(f"error: failed to load mappings file {args.mappings_file}: {exc}", file=sys.stderr)
        return 1

    runner = IncumbentRunner(args.mappings_file)
    if not runner.available:
        print(f"error: incumbent unavailable: {runner.error}", file=sys.stderr)
        return 1
    if runner.error:
        print(f"warning: ProcessCategorizer construction failed ({runner.error}); using {runner.path_used}",
              file=sys.stderr)

    try:
        payload = asyncio.run(_run(args, mappings, runner))
    except Exception as exc:  # noqa: BLE001
        print(f"error: comparison failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(payload, indent=2, default=str))
        return 0

    print(f"incumbent path: {payload['incumbent_path']}")
    if payload["incumbent_error"]:
        print(f"incumbent construction error: {payload['incumbent_error']}")
    if "categorize" in payload:
        cat = payload["categorize"]
        if "runs" in cat:
            for run in cat["runs"]:
                _print_categorize(run)
        else:
            _print_categorize(cat)
    if "merge" in payload:
        _print_merge(payload["merge"])
    if "conflicts" in payload:
        _print_conflicts(payload["conflicts"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
