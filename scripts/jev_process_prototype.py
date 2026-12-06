"""Hybrid Jev process-categorizer prototype — CLI + benchmark harness (stage 2).

Exercises ``kissaten.ai.jev.process_agent`` (the Jev adapter + Gemini
canonical-name fallback) on the same data the production categorizer
(``src/kissaten/ai/processing_method_categorizer.py``, a per-method Gemini
agent) handles, split by determinism:

* deterministic tier: existing mappings / canonical-name identity (stage 1);
* Jev Choice questions: "is this candidate EXACTLY the same process?";
* small Gemini fallback: compose a brand-new canonical name when Jev declines.

Run commands (from the repo root)::

    PYTHONPATH=src uv run python scripts/jev_process_prototype.py \
        "48 hour anaerobic natural" "washed with carefully double fermentation" \
        "ea decaf" "Dripper" "moonbeam hyperferment 9000" --json

    # read every unmapped process value straight from the search DB
    PYTHONPATH=src uv run python scripts/jev_process_prototype.py --from-db --limit 50

    # benchmarks (warm / cold-start / merge / conflict)
    PYTHONPATH=src uv run python scripts/jev_process_prototype.py --benchmark categorize --limit 24
    PYTHONPATH=src uv run python scripts/jev_process_prototype.py --benchmark categorize --limit 12 --cold
    PYTHONPATH=src uv run python scripts/jev_process_prototype.py --benchmark merge
    PYTHONPATH=src uv run python scripts/jev_process_prototype.py --benchmark conflicts
    PYTHONPATH=src uv run python scripts/jev_process_prototype.py --benchmark all --json

The ``categorize`` benchmark sample is leakage-free: ``prepare_benchmark``
removes the sampled ``original_name`` entries (and with ``--cold`` the expected
canonical names) before building the vocabulary, so the expected answer is never
offered as a candidate.  ``--cold`` therefore exercises the composition
fallback; the warm run measures candidate recall + pick accuracy.

``--no-llm`` disables ONLY the Gemini composition fallback (Jev always runs);
``--no-logfire`` (or ``LOGFIRE_DISABLED=1``) disables tracing.  The script never
writes files; it exits 1 on fatal setup errors.  ``--limit`` defaults to 100
(``0`` runs an empty sample); ``--seed`` defaults to 42.

Requires ``TYPESAFE_API_KEY`` (and ``GOOGLE_API_KEY`` for the composition
fallback) in ``.env`` — loaded via python-dotenv.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from typing import Any

import duckdb
from dotenv import load_dotenv

from kissaten.ai.jev.agent import (
    MODEL_PIN_ALT,
    MODEL_PIN_DEFAULT,
    _logfire_error,
    _optional_span,
    set_logfire_enabled,
)
from kissaten.ai.jev.process_agent import (
    LLM_MODEL_DEFAULT,
    run_categorize,
    run_conflicts,
    run_merge_review,
)
from kissaten.ai.jev.process_common import (
    CATEGORIZE_TRACKED_METRICS,
    CONFLICT_GOLDEN_SET,
    DEFAULT_BATCH_SIZE,
    DEFAULT_CANDIDATE_LIMIT,
    DEFAULT_CONFLICT_BATCH,
    DEFAULT_MERGE_BATCH,
    MERGE_GOLDEN_SET,
    build_categorize_benchmark,
    build_vocabulary,
    existing_mapping_lookup,
    load_mappings_file,
    mapping_key,
    mapping_matches,
    normalize_process_text,
    prepare_benchmark,
)

load_dotenv()

try:
    import logfire as _logfire
except ImportError:  # pragma: no cover - unsupported without logfire installed
    _logfire = None


# ---------------------------------------------------------------------------
# Logfire tracing (optional — never breaks --json output)
# ---------------------------------------------------------------------------


def _setup_logfire(no_logfire: bool) -> bool:
    """Configure logfire and enable tracing; returns True when tracing is active.

    Honors ``--no-logfire`` and ``LOGFIRE_DISABLED=1``; the console sink is
    routed to stderr so ``--json`` output on stdout stays machine-readable.
    Missing logfire or a configure failure only warns on stderr and falls back
    to an untraced run — telemetry never breaks the pipeline.
    """
    if no_logfire or os.environ.get("LOGFIRE_DISABLED") == "1":
        set_logfire_enabled(False)
        if _logfire is not None:
            # ``kissaten.ai.search_agent`` (pulled in by the jev.agent import
            # chain) configures logfire at import time with the default console
            # sink on stdout.  Reconfigure with every sink off so --no-logfire
            # can never pollute the machine-readable output.
            try:
                _logfire.configure(scrubbing=False, send_to_logfire=False, console=False)
            except Exception as exc:  # noqa: BLE001
                print(f"warning: could not disable ambient logfire ({exc})", file=sys.stderr)
        return False
    if _logfire is None:
        print("warning: logfire is not installed; continuing without tracing", file=sys.stderr)
        set_logfire_enabled(False)
        return False
    try:
        console_options = getattr(_logfire, "ConsoleOptions", None)
        console = console_options(output=sys.stderr, show_project_link=True) if console_options else False
        _logfire.configure(scrubbing=False, console=console)
    except Exception as exc:  # noqa: BLE001
        print(f"warning: logfire.configure failed ({exc}); continuing without tracing", file=sys.stderr)
        set_logfire_enabled(False)
        return False
    try:
        _logfire.instrument_pydantic_ai()
    except (ImportError, AttributeError) as exc:
        print(
            "warning: logfire.instrument_pydantic_ai() is unavailable "
            f"({type(exc).__name__}: {exc}); continuing with manual spans only",
            file=sys.stderr,
        )
    set_logfire_enabled(True)
    return True


# ---------------------------------------------------------------------------
# Input helpers
# ---------------------------------------------------------------------------


def _split_methods(values: list[str]) -> list[str]:
    """A single ``"a; b; c"`` argument is split on semicolons; otherwise keep values."""
    if len(values) == 1 and ";" in values[0]:
        return [part.strip() for part in values[0].split(";") if part.strip()]
    return list(values)


def _dedupe_methods(values: list[str]) -> list[str]:
    """Dedupe preserving order, case-insensitively (mirrors the DB lookup key)."""
    seen: set[str] = set()
    methods: list[str] = []
    for value in values:
        name = normalize_process_text(value)
        key = mapping_key(name)
        if key and key not in seen:
            seen.add(key)
            methods.append(name)
    return methods


def _load_unmapped_db_methods(db_path: str, lookup: dict[str, dict]) -> list[str]:
    """Read DISTINCT processes from the search DB, keeping values with no mapping.

    Read-only connection; values that already have a case-insensitive
    ``original_name`` mapping are skipped (the deterministic tier resolves
    those without a model call).
    """
    conn = duckdb.connect(db_path, read_only=True)
    try:
        rows = conn.execute(
            "SELECT DISTINCT process FROM origins "
            "WHERE process IS NOT NULL AND trim(process) != '' ORDER BY process"
        ).fetchall()
    finally:
        conn.close()
    methods: list[str] = []
    for row in rows:
        name = normalize_process_text(row[0])
        if not name or mapping_key(name) in lookup:
            continue
        methods.append(name)
    return methods


# ---------------------------------------------------------------------------
# Single-run report
# ---------------------------------------------------------------------------


async def _run_single(
    methods: list[str], vocabulary: Any, lookup: dict[str, dict], args: argparse.Namespace
) -> int:
    result = await run_categorize(
        methods,
        vocabulary,
        lookup,
        model_pin=args.pin,
        batch_size=args.batch_size or DEFAULT_BATCH_SIZE,
        candidate_limit=args.candidate_limit,
        use_llm=not args.no_llm,
        llm_model=args.llm_model,
    )
    if args.json:
        payload = {
            "benchmark": None,
            "methods": methods,
            "mappings": result["mappings"],
            "sources": result["sources"],
            "review": result["review"],
            "candidates": result["candidates"],
            "needs_composition": result["needs_composition"],
            "usage": result["usage_totals"],
            "latency_ms": round(result["latency_ms"], 1),
            "model_name": result["model_name"],
            "batches": result["batches"],
        }
        print(json.dumps(payload, indent=2, default=str))
        return 0

    sources = result["sources"]
    print(f"methods: {len(methods)}  model: {result['model_name']}  latency: {result['latency_ms']:.0f} ms")
    print(f"{'input':<48} {'common_name':<48} confidence  source")
    for mapping in result["mappings"]:
        name = mapping["original_name"]
        source = sources.get(name, "?")
        print(f'{name:<48} {mapping["common_name"]:<48} {mapping["confidence"]:>10.2f}  {source}')
    for pick in result["review"]:
        print(
            f'  review warning: "{pick["original_name"]}" -> "{pick["common_name"]}" '
            f'(confidence {pick["confidence"]:.2f})'
        )
    if result["needs_composition"]:
        print(f"composition (Jev declined / no candidates): {result['needs_composition']}")
    usage = result["usage_totals"]
    print(
        f"usage: input={usage['input_tokens']} output={usage['output_tokens']} "
        f"requests={usage['requests']}  batches={len(result['batches'])}"
    )
    return 0


# ---------------------------------------------------------------------------
# Categorize benchmark
# ---------------------------------------------------------------------------


async def _run_categorize_benchmark(mappings: list[dict], args: argparse.Namespace) -> dict[str, Any]:
    sample = build_categorize_benchmark(mappings, limit=args.limit, seed=args.seed)
    vocabulary, lookup = prepare_benchmark(mappings, sample, cold=args.cold, keep_canonicals=args.realistic)
    methods = [entry["original_name"] for entry in sample]

    wall_start = time.monotonic()
    result = await run_categorize(
        methods,
        vocabulary,
        lookup,
        model_pin=args.pin,
        batch_size=args.batch_size or DEFAULT_BATCH_SIZE,
        candidate_limit=args.candidate_limit,
        use_llm=not args.no_llm,
        llm_model=args.llm_model,
    )
    wall_sec = time.monotonic() - wall_start

    # Metric semantics (all rendered as matched/total):
    #   deterministic      deterministic-tier entries that matched / entries with
    #                      source "deterministic"
    #   candidate_recall   expected canonical offered in candidates[method] /
    #                      model-routed (non-deterministic) entries; skipped in
    #                      cold mode (expected canonicals are removed up front)
    #   jev_correct        source "pick" AND matched / pick entries
    #   false_merge        source "pick" AND mismatched / pick entries
    #   none_of_the_above  composed/fallback entries / model-routed entries
    #   composition_match  composed/fallback AND matched / composed/fallback entries
    #   overall_match      matched / all sampled entries
    aggregate: dict[str, list[int]] = {metric: [0, 0] for metric in CATEGORIZE_TRACKED_METRICS}
    results: list[dict[str, Any]] = []

    for entry, mapping in zip(sample, result["mappings"]):
        method = entry["original_name"]
        expected = entry["common_name"]
        got = mapping["common_name"]
        confidence = float(mapping["confidence"])
        source = result["sources"].get(method, "fallback")
        method_candidates = result["candidates"].get(method, [])
        matched = mapping_matches(expected, got)
        recall = None if args.cold else any(mapping_matches(expected, cand) for cand in method_candidates)

        aggregate["overall_match"][1] += 1
        if matched:
            aggregate["overall_match"][0] += 1
        if source == "deterministic":
            aggregate["deterministic"][1] += 1
            if matched:
                aggregate["deterministic"][0] += 1
        else:
            aggregate["none_of_the_above"][1] += 1
            if not args.cold:
                aggregate["candidate_recall"][1] += 1
                if recall:
                    aggregate["candidate_recall"][0] += 1
            if source == "pick":
                aggregate["jev_correct"][1] += 1
                aggregate["false_merge"][1] += 1
                if matched:
                    aggregate["jev_correct"][0] += 1
                else:
                    aggregate["false_merge"][0] += 1
            elif source in ("composed", "fallback"):
                aggregate["none_of_the_above"][0] += 1
                aggregate["composition_match"][1] += 1
                if matched:
                    aggregate["composition_match"][0] += 1

        results.append(
            {
                "input": method,
                "original_name": method,
                "expected": expected,
                "got": got,
                "confidence": confidence,
                "source": source,
                "matched": matched,
                "candidate_recall": recall,
                "candidates": method_candidates,
            }
        )

    usage = result["usage_totals"]
    timing = {
        "entries": len(sample),
        "cold": args.cold,
        "seed": args.seed,
        "limit": args.limit,
        "model_name": result["model_name"],
        "latency_ms": round(result["latency_ms"], 1),
        "wall_sec": round(wall_sec, 3),
        "requests": usage["requests"],
        "input_tokens": usage["input_tokens"],
        "output_tokens": usage["output_tokens"],
        "batches": result["batches"],
    }
    return {
        "benchmark": "categorize",
        "results": results,
        "aggregate": {metric: {"matched": counts[0], "total": counts[1]} for metric, counts in aggregate.items()},
        "timing": timing,
    }


def _print_categorize_report(payload: dict[str, Any], args: argparse.Namespace) -> None:
    timing = payload["timing"]
    print("== categorize benchmark ==")
    print(
        f"entries={timing['entries']} cold={timing['cold']} seed={timing['seed']} limit={timing['limit']} "
        f"model={timing['model_name']}"
    )
    print(
        f"tokens: input={timing['input_tokens']} output={timing['output_tokens']} requests={timing['requests']}  "
        f"latency={timing['latency_ms']:.0f} ms  wall={timing['wall_sec']:.1f} s"
    )
    print(f"{'metric':<28} matched/total")
    for metric, counts in payload["aggregate"].items():
        matched, total = counts["matched"], counts["total"]
        if metric == "candidate_recall" and timing["cold"]:
            print(f"{metric:<28} n/a (cold)")
        else:
            pct = f"{100 * matched / total:.0f}%" if total else "n/a"
            print(f"{metric:<28} {matched}/{total} ({pct})")
    misses = [entry for entry in payload["results"] if not entry["matched"]]
    if misses:
        print("misses (input -> got | expected):")
        for entry in misses:
            print(
                f'  - "{entry["input"]}" -> "{entry["got"]}" | "{entry["expected"]}" '
                f'({entry["source"]}, conf={entry["confidence"]:.2f})'
            )


# ---------------------------------------------------------------------------
# Merge benchmark
# ---------------------------------------------------------------------------

_MERGE_EXPECTED = {"same": 2, "review": 1, "different": 0}
_MERGE_LABELS = {2: "same", 1: "review", 0: "different"}


async def _run_merge_benchmark(vocabulary: Any, args: argparse.Namespace) -> dict[str, Any]:
    golden = MERGE_GOLDEN_SET[: args.limit]
    pairs = [(item["a"], item["b"]) for item in golden]
    expected = [_MERGE_EXPECTED[item["expected"]] for item in golden]

    wall_start = time.monotonic()
    result = await run_merge_review(
        vocabulary,
        pairs=pairs,
        batch_size=args.batch_size or DEFAULT_MERGE_BATCH,
        model_pin=args.pin,
    )
    wall_sec = time.monotonic() - wall_start

    scores = [score for _a, _b, score in result["pair_scores"]]
    results: list[dict[str, Any]] = []
    correct = 0
    confusion: dict[str, int] = {}
    for index, (a, b) in enumerate(pairs):
        score = scores[index] if index < len(scores) else None
        got = round(score) if score is not None else None
        expected_value = expected[index]
        ok = got == expected_value
        if ok:
            correct += 1
        expected_label = _MERGE_LABELS[expected_value]
        got_label = _MERGE_LABELS.get(got, "none") if got is not None else "none"
        confusion[f"{expected_label}->{got_label}"] = confusion.get(f"{expected_label}->{got_label}", 0) + 1
        results.append(
            {
                "a": a,
                "b": b,
                "expected": expected_label,
                "score": score,
                "got": got_label,
                "correct": ok,
            }
        )

    review_pairs = {frozenset(pair[:2]) for pair in result["review_pairs"]}
    for entry, pair in zip(results, pairs):
        if frozenset(pair) in review_pairs:
            entry["bucket"] = "review"
        elif pair[0] in result["merges"] or pair[1] in result["merges"]:
            entry["bucket"] = "merged"
        else:
            entry["bucket"] = "separate"

    usage = result["usage_totals"]
    timing = {
        "pairs": len(pairs),
        "model_name": result["model_name"],
        "latency_ms": round(result["latency_ms"], 1),
        "wall_sec": round(wall_sec, 3),
        "requests": usage["requests"],
        "input_tokens": usage["input_tokens"],
        "output_tokens": usage["output_tokens"],
        "batches": result["batches"],
    }
    return {
        "benchmark": "merge",
        "results": results,
        "aggregate": {
            "correct": correct,
            "total": len(pairs),
            "accuracy": round(correct / len(pairs), 4) if pairs else 0.0,
            "confusion": confusion,
        },
        "timing": timing,
    }


def _print_merge_report(payload: dict[str, Any]) -> None:
    aggregate = payload["aggregate"]
    timing = payload["timing"]
    print("== merge benchmark ==")
    print(
        f"pairs={timing['pairs']} model={timing['model_name']} tokens: input={timing['input_tokens']} "
        f"output={timing['output_tokens']} requests={timing['requests']}  latency={timing['latency_ms']:.0f} ms"
    )
    print(f"accuracy: {aggregate['correct']}/{aggregate['total']} ({aggregate['accuracy'] * 100:.1f}%)")
    print("confusion (expected->got): " + ", ".join(f"{key}={value}" for key, value in aggregate["confusion"].items()))
    print(f"{'pair':<70} {'expected':<10} {'got':<8} {'score':<6} bucket")
    for entry in payload["results"]:
        pair = f'"{entry["a"]}" / "{entry["b"]}"'
        score = f"{entry['score']:.2f}" if entry["score"] is not None else "-"
        marker = " " if entry["correct"] else "!"
        print(f"{pair:<70} {entry['expected']:<10} {entry['got']:<8} {score:<6} {entry['bucket']} {marker}")


# ---------------------------------------------------------------------------
# Conflicts benchmark
# ---------------------------------------------------------------------------

_CONFLICT_LABELS = {0: "keep", 1: "review", 2: "split"}


async def _run_conflicts_benchmark(args: argparse.Namespace) -> dict[str, Any]:
    golden = CONFLICT_GOLDEN_SET[: args.limit]
    groups = {f"g{index}": list(item["originals"]) for index, item in enumerate(golden)}
    expected = {f"g{index}": int(item["expected"]) for index, item in enumerate(golden)}

    wall_start = time.monotonic()
    result = await run_conflicts(
        groups,
        batch_size=args.batch_size or DEFAULT_CONFLICT_BATCH,
        model_pin=args.pin,
    )
    wall_sec = time.monotonic() - wall_start

    results: list[dict[str, Any]] = []
    correct = 0
    confusion: dict[str, int] = {}
    for index, item in enumerate(golden):
        key = f"g{index}"
        # ``run_conflicts`` numbers its model fields globally, so the field for
        # the index-th golden group is ``group_<index>``.
        field = f"group_{index}"
        expected_value = expected[key]
        score = result["group_scores"].get(field)
        got = round(score) if score is not None else None
        ok = got == expected_value
        if ok:
            correct += 1
        expected_label = _CONFLICT_LABELS[expected_value]
        got_label = _CONFLICT_LABELS.get(got, "none") if got is not None else "none"
        confusion[f"{expected_label}->{got_label}"] = confusion.get(f"{expected_label}->{got_label}", 0) + 1
        common_name = result["group_keys"].get(field) or item["common_name"]
        results.append(
            {
                "key": key,
                "common_name": common_name,
                "golden_common_name": item["common_name"],
                "originals": groups[key],
                "expected": expected_label,
                "score": score,
                "got": got_label,
                "correct": ok,
                "bucket": "resolved" if common_name in result["resolved"] else "kept",
                "note": result["notes"].get(common_name, "") if common_name else "",
            }
        )

    total = len(golden)
    usage = result["usage_totals"]
    timing = {
        "groups": total,
        "model_name": result["model_name"],
        "latency_ms": round(result["latency_ms"], 1),
        "wall_sec": round(wall_sec, 3),
        "requests": usage["requests"],
        "input_tokens": usage["input_tokens"],
        "output_tokens": usage["output_tokens"],
        "batches": result["batches"],
    }
    return {
        "benchmark": "conflicts",
        "results": results,
        "aggregate": {
            "correct": correct,
            "total": total,
            "accuracy": round(correct / total, 4) if total else 0.0,
            "confusion": confusion,
        },
        "timing": timing,
    }


def _print_conflicts_report(payload: dict[str, Any]) -> None:
    aggregate = payload["aggregate"]
    timing = payload["timing"]
    print("== conflicts benchmark ==")
    print(
        f"groups={timing['groups']} model={timing['model_name']} tokens: input={timing['input_tokens']} "
        f"output={timing['output_tokens']} requests={timing['requests']}  latency={timing['latency_ms']:.0f} ms"
    )
    print(f"accuracy: {aggregate['correct']}/{aggregate['total']} ({aggregate['accuracy'] * 100:.1f}%)")
    print("confusion (expected->got): " + ", ".join(f"{key}={value}" for key, value in aggregate["confusion"].items()))
    for index, entry in enumerate(payload["results"]):
        marker = " " if entry["correct"] else "!"
        score = f"{entry['score']:.2f}" if entry["score"] is not None else "-"
        print(
            f'{index}. "{entry["golden_common_name"]}" <- {entry["originals"]}  '
            f'expected={entry["expected"]} got={entry["got"]} score={score} {entry["bucket"]} {marker}'
        )
        if entry["note"]:
            print(f"     note: {entry['note']}")


# ---------------------------------------------------------------------------
# Benchmark orchestration
# ---------------------------------------------------------------------------


async def _run_benchmarks(mappings: list[dict], args: argparse.Namespace) -> int:
    vocabulary = build_vocabulary(mappings)
    payloads: list[dict[str, Any]] = []

    if args.benchmark in ("categorize", "all"):
        payload = await _run_categorize_benchmark(mappings, args)
        payloads.append(payload)
        if not args.json:
            _print_categorize_report(payload, args)
    if args.benchmark in ("merge", "all"):
        payload = await _run_merge_benchmark(vocabulary, args)
        payloads.append(payload)
        if not args.json:
            _print_merge_report(payload)
    if args.benchmark in ("conflicts", "all"):
        payload = await _run_conflicts_benchmark(args)
        payloads.append(payload)
        if not args.json:
            _print_conflicts_report(payload)

    if args.json:
        if len(payloads) == 1:
            print(json.dumps(payloads[0], indent=2, default=str))
        else:
            print(json.dumps({"benchmark": "all", "runs": payloads}, indent=2, default=str))
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="jev_process_prototype",
        description="Hybrid Jev processing-method categorizer prototype (Kissaten stage 2).",
    )
    parser.add_argument(
        "methods",
        nargs="*",
        help='Processing-method names; a single "a; b; c" argument is split on semicolons.',
    )
    parser.add_argument(
        "--mappings-file",
        default="src/kissaten/database/processing_methods_mappings.json",
        help="Processing-method mappings JSON (default: src/kissaten/database/processing_methods_mappings.json)",
    )
    parser.add_argument(
        "--from-db",
        action="store_true",
        help="Also read DISTINCT unmapped process values from --db-path (read-only).",
    )
    parser.add_argument("--db-path", default="data/kissaten.duckdb", help="DuckDB path for --from-db")
    parser.add_argument(
        "--benchmark",
        choices=["categorize", "merge", "conflicts", "all"],
        default=None,
        help="Run a benchmark instead of a single categorization.",
    )
    parser.add_argument(
        "--cold",
        action="store_true",
        help="Categorize benchmark: remove expected canonicals from the vocabulary (composition path).",
    )
    parser.add_argument(
        "--realistic",
        action="store_true",
        help=(
            "Categorize benchmark: keep the full catalogue (all canonicals) while still hiding held-out "
            "originals from the lookup and alias lists."
        ),
    )
    parser.add_argument("--limit", type=int, default=100, help="Benchmark sample size (default: 100; 0 = empty)")
    parser.add_argument("--seed", type=int, default=42, help="Categorize benchmark sampling seed (default: 42)")
    parser.add_argument(
        "--batch-size",
        type=int,
        default=None,
        help=f"Batch size override (defaults: categorize {DEFAULT_BATCH_SIZE}, merge {DEFAULT_MERGE_BATCH}, "
        f"conflicts {DEFAULT_CONFLICT_BATCH}).",
    )
    parser.add_argument(
        "--candidate-limit",
        type=int,
        default=DEFAULT_CANDIDATE_LIMIT,
        help=f"Candidates offered per categorize question (default: {DEFAULT_CANDIDATE_LIMIT}).",
    )
    parser.add_argument(
        "--pin",
        default=MODEL_PIN_DEFAULT,
        help=f"TypeSafe Jev model pin (default: {MODEL_PIN_DEFAULT}; alt: {MODEL_PIN_ALT}).",
    )
    parser.add_argument(
        "--llm-model",
        default=LLM_MODEL_DEFAULT,
        help=f"Gemini model for the composition fallback (default: {LLM_MODEL_DEFAULT}).",
    )
    parser.add_argument(
        "--no-llm",
        action="store_true",
        help="Disable the Gemini composition fallback (Jev still runs; composed names fall back to identity).",
    )
    parser.add_argument("--json", action="store_true", help="Machine-readable JSON output")
    parser.add_argument(
        "--no-logfire",
        action="store_true",
        help="Disable Logfire tracing for this run (also honored via LOGFIRE_DISABLED=1)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    methods = _split_methods(args.methods)
    if not methods and not args.from_db and not args.benchmark:
        print(
            "error: provide positional methods (or --from-db / --benchmark); see --help for examples",
            file=sys.stderr,
        )
        return 1

    _setup_logfire(args.no_logfire)

    try:
        mappings = load_mappings_file(args.mappings_file)
    except Exception as exc:  # noqa: BLE001
        print(f"error: failed to load mappings file {args.mappings_file}: {exc}", file=sys.stderr)
        return 1
    vocabulary = build_vocabulary(mappings)

    if args.benchmark:
        try:
            return asyncio.run(_run_benchmarks(mappings, args))
        except Exception as exc:  # noqa: BLE001
            _logfire_error("jev.process.benchmark failed", error=str(exc), error_type=type(exc).__name__)
            print(f"error: benchmark failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1

    lookup = existing_mapping_lookup(mappings)
    if args.from_db:
        try:
            db_methods = _load_unmapped_db_methods(args.db_path, lookup)
        except Exception as exc:  # noqa: BLE001
            print(f"error: failed to read {args.db_path}: {exc}", file=sys.stderr)
            return 1
        methods = _dedupe_methods([*methods, *db_methods])
    else:
        methods = _dedupe_methods(methods)

    if not methods:
        print("error: no methods to categorize", file=sys.stderr)
        return 1

    with _optional_span("jev.process.run", methods=len(methods), model=args.pin, cold=False):
        try:
            return asyncio.run(_run_single(methods, vocabulary, lookup, args))
        except Exception as exc:  # noqa: BLE001
            _logfire_error("jev.process.run failed", error=str(exc), error_type=type(exc).__name__)
            print(f"error: categorize run failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1


if __name__ == "__main__":
    raise SystemExit(main())
