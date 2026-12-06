"""Unit tests for the Jev merge/conflict dispatch in ``ProcessCategorizer``.

No network: the Jev engine is replaced with a fake that records its calls, and
the legacy LLM fallback path is driven by fake agents returning canned outputs.
"""

import json
from types import SimpleNamespace

from kissaten.ai.processing_method_categorizer import (
    ConflictResolution,
    ProcessCategorizer,
    ProcessingMethodBatch,
    ProcessingMethodMapping,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _mapping(original_name: str, common_name: str, **overrides) -> ProcessingMethodMapping:
    entry = {"original_name": original_name, "common_name": common_name, "confidence": 1.0}
    entry.update(overrides)
    return ProcessingMethodMapping(**entry)


def _rejection(original_names: list[str], common_name: str, reason: str = "distinct process") -> ConflictResolution:
    return ConflictResolution(
        original_names=original_names, common_name=common_name, should_merge=False, reason=reason
    )


class _FakeAgent:
    """Stand-in for a pydantic-ai Agent that returns canned outputs in order."""

    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.calls = 0

    async def run(self, prompt):
        self.calls += 1
        return SimpleNamespace(output=self.outputs.pop(0))


class _FakeEngine:
    """Stand-in for ``ProcessJevEngine`` that records calls and returns canned dicts."""

    def __init__(self, *, conflicts=None, merges=None, fail=None):
        self.conflict_calls: list = []
        self.merge_calls: list = []
        self._conflicts = conflicts if conflicts is not None else {"resolved": {}, "notes": {}}
        self._merges = (
            merges if merges is not None else {"merges": {}, "review_components": [], "review_pairs": []}
        )
        self.fail = fail

    async def resolve_conflicts(self, groups, protected_common_names=None):
        self.conflict_calls.append((groups, protected_common_names))
        if self.fail == "conflicts":
            raise RuntimeError("conflict boom")
        return self._conflicts

    async def review_merges(self, mappings=None):
        self.merge_calls.append(mappings)
        if self.fail == "merges":
            raise RuntimeError("merge boom")
        return self._merges


def _write_mappings(path, entries) -> None:
    path.write_text(json.dumps(entries, indent=2), encoding="utf-8")


def _read_common_names(path) -> dict[str, str]:
    return {m["original_name"]: m["common_name"] for m in json.loads(path.read_text(encoding="utf-8"))}


def _make_categorizer(tmp_path, entries) -> ProcessCategorizer:
    mappings_file = tmp_path / "processing_methods_mappings.json"
    _write_mappings(mappings_file, entries)
    cat = ProcessCategorizer(database_path=tmp_path / "unused.duckdb", mappings_file=mappings_file)
    cat._engine = "jev"
    return cat


# ---------------------------------------------------------------------------
# resolve_conflicts dispatch
# ---------------------------------------------------------------------------


class TestResolveConflictsDispatch:
    async def test_dispatches_to_engine_and_passes_protected(self, tmp_path):
        cat = _make_categorizer(tmp_path, [])
        engine = _FakeEngine(
            conflicts={"resolved": {"Honey": ["Honey", "Black Honey"]}, "notes": {"Honey": "review: uncertain"}}
        )
        cat._jev_engine = engine

        groups = {"Honey": ["Honey", "Black Honey"]}
        resolved = await cat.resolve_conflicts(groups, protected_common_names={"washed"})

        assert resolved == {"Honey": ["Honey", "Black Honey"]}
        assert engine.conflict_calls == [(groups, {"washed"})]

    async def test_engine_failure_falls_back_to_llm(self, tmp_path, caplog):
        cat = _make_categorizer(tmp_path, [])
        cat._jev_engine = _FakeEngine(fail="conflicts")
        setattr(cat, "conflict_agent", _FakeAgent([_rejection(["Honey", "Black Honey"], "Honey")]))

        with caplog.at_level("ERROR", logger="kissaten.ai.processing_method_categorizer"):
            resolved = await cat.resolve_conflicts({"Honey": ["Honey", "Black Honey"]})

        assert resolved == {"Honey": ["Honey", "Black Honey"]}
        assert cat._jev_disabled is True
        assert cat._jev_engine is None
        assert any("falling back to LLM conflict agent" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# review_and_merge_common_names dispatch
# ---------------------------------------------------------------------------


class TestReviewAndMergeDispatch:
    async def test_engine_merges_applied_and_saved(self, tmp_path, capsys):
        entries = [
            {"original_name": "Natural Process", "common_name": "Natural Process", "confidence": 1.0},
            {"original_name": "Natural", "common_name": "Natural", "confidence": 1.0},
        ]
        cat = _make_categorizer(tmp_path, entries)
        cat._jev_engine = _FakeEngine(
            merges={"merges": {"Natural Process": "Natural"}, "review_components": [], "review_pairs": []}
        )

        await cat.review_and_merge_common_names()

        assert _read_common_names(cat.mappings_file) == {"Natural Process": "Natural", "Natural": "Natural"}
        assert cat._jev_engine.merge_calls and len(cat._jev_engine.merge_calls[0]) == 2
        assert "Merges applied and saved" in capsys.readouterr().out

    async def test_ambiguous_components_reported_without_changes(self, tmp_path, capsys):
        entries = [
            {"original_name": "A original", "common_name": "A", "confidence": 1.0},
            {"original_name": "B original", "common_name": "B", "confidence": 1.0},
        ]
        cat = _make_categorizer(tmp_path, entries)
        cat._jev_engine = _FakeEngine(
            merges={"merges": {}, "review_components": [["A", "B"]], "review_pairs": [("A", "B", 1.0)]}
        )

        await cat.review_and_merge_common_names()

        assert _read_common_names(cat.mappings_file) == {"A original": "A", "B original": "B"}
        out = capsys.readouterr().out
        assert "need manual review" in out
        assert "'A' vs 'B' (score=1.0)" in out

    async def test_engine_failure_falls_back_to_llm(self, tmp_path, caplog):
        entries = [
            {"original_name": "Natural Process", "common_name": "Natural Process", "confidence": 1.0},
            {"original_name": "Natural", "common_name": "Natural", "confidence": 1.0},
        ]
        cat = _make_categorizer(tmp_path, entries)
        cat._jev_engine = _FakeEngine(fail="merges")
        setattr(
            cat,
            "merge_agent",
            _FakeAgent([ProcessingMethodBatch(mappings=[_mapping("Natural Process", "Natural")])]),
        )

        with caplog.at_level("ERROR", logger="kissaten.ai.processing_method_categorizer"):
            await cat.review_and_merge_common_names()

        assert _read_common_names(cat.mappings_file) == {"Natural Process": "Natural", "Natural": "Natural"}
        assert cat._jev_disabled is True
        assert any("falling back to LLM merge agent" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# Engine selection
# ---------------------------------------------------------------------------


class TestEngineSelection:
    def test_llm_engine_returns_none(self, tmp_path):
        cat = _make_categorizer(tmp_path, [])
        cat._engine = "llm"
        assert cat._get_jev_engine() is None
        assert cat._jev_disabled is False

    def test_construction_failure_disables_engine(self, tmp_path, monkeypatch, caplog):
        import kissaten.ai.jev.process_agent as pa

        class _Boom:
            def __init__(self, *args, **kwargs):
                raise RuntimeError("no key")

        monkeypatch.setattr(pa, "ProcessJevEngine", _Boom)
        cat = _make_categorizer(tmp_path, [])

        with caplog.at_level("WARNING", logger="kissaten.ai.processing_method_categorizer"):
            assert cat._get_jev_engine() is None

        assert cat._jev_disabled is True
        assert any("Jev process engine unavailable" in r.getMessage() for r in caplog.records)
