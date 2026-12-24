"""Unit tests for the server-side brew-context curation (kissaten.api.brew_context)."""

import duckdb
import pytest

from kissaten.api import brew_context as bc
from kissaten.api.brew_context import (
    SessionJudgment,
    TastingSessionContext,
    apply_policy,
    build_bean_state,
    curate_brew_context,
    detect_device,
    detect_iced,
    format_session,
    get_catalog_metadata,
    has_brew_parameters,
    is_same_bean,
    reset_catalog_cache,
)


def session(**kwargs) -> TastingSessionContext:
    defaults = {
        "date": "2026-11-01T10:00:00.000Z",
        "beanName": "Guji Megadu",
        "roasterName": "Coffever",
        "brewingNotes": "Baby O, 15g, 200g, 92C, ZP6 4.8. Tastes great.",
        "basics": {"sweetness": "High"},
        "mouthfeel": {"body": "Medium/Silky"},
        "intensity": {"sweetness": 4},
        "selectedNotes": ["Jasmine"],
    }
    defaults.update(kwargs)
    return TastingSessionContext.model_validate(defaults)


def judgment(relevance=0.5, transfer=3, dial=0.5, mode=0.5) -> SessionJudgment:
    return SessionJudgment(
        relevance=relevance,
        match_reason="general_brewing_style",
        dialing_signal=dial,
        transferability=transfer,
        same_extraction_mode=mode,
    )


# --- deterministic pre-filter -------------------------------------------------


@pytest.mark.parametrize(
    "note,expected",
    [
        ("Baby O, 15g, 200g, 92C, ZP6 4.8", True),
        ("v60, 3 pours, 2:30", True),
        ("bright acidity, lovely florals, juicy", False),
        ("amazing coffee, will buy again", False),
    ],
)
def test_has_brew_parameters(note, expected):
    assert has_brew_parameters(note) is expected


def test_is_same_bean_name_fallback():
    assert is_same_bean(session(), "Guji Megadu Ethiopia")
    assert is_same_bean(session(beanName=None, sourceBean="Guji Megadu"), "Guji")
    assert not is_same_bean(session(), "Different Bean")
    assert not is_same_bean(session(beanName="Guji"), "Megadu")  # containment, not token overlap
    assert not is_same_bean(session(beanName=None, sourceBean=None), "Guji")


# --- device detector ----------------------------------------------------------


@pytest.mark.parametrize(
    "text,family",
    [
        ("Baby O, 15g", "orea"),
        ("bloomed on the Orea", "orea"),
        ("Aeropress, steep 1 min", "aeropress"),
        ("Cafelat Robot, 2 bars pre-infusion", "cafela_robot"),
        ("V60, 93C", "v60"),
        ("Flair 58 espresso", "espresso"),
        ("Chemex, coarse grind", "chemex"),
        ("just tasting notes", None),
    ],
)
def test_detect_device(text, family):
    assert detect_device(text) == family


def test_detect_iced():
    assert detect_iced("iced v60 over ice")
    assert not detect_iced("V60, 93C")


# --- policy: device floor + ranking -------------------------------------------


def test_apply_policy_rare_device_floor():
    """Rare same-device sessions are force-kept even at low relevance."""
    rare1 = session(beanName="A")
    rare2 = session(beanName="B")
    other = session(beanName="C")
    pairs = [
        (other, judgment(relevance=0.9)),
        (rare1, judgment(relevance=0.2)),
        (rare2, judgment(relevance=0.3)),
    ]
    device_ids = {id(rare1), id(rare2)}
    kept = apply_policy(pairs, top_n=10, device_match_ids=device_ids, rare_device=True)
    # Floor semantics: forced same-device sessions first (ranked by relevance),
    # then the rest ("C", highest relevance first).
    assert [k.bean_name for k in kept] == ["B", "A", "C"]


def test_apply_policy_daily_driver_pure_relevance():
    s1 = session(beanName="A")
    s2 = session(beanName="B")
    s3 = session(beanName="C")
    pairs = [
        (s3, judgment(relevance=0.2)),
        (s1, judgment(relevance=0.9)),
        (s2, judgment(relevance=0.5)),
    ]
    kept = apply_policy(pairs, top_n=2, device_match_ids={id(s1), id(s2), id(s3)}, rare_device=False)
    assert [k.bean_name for k in kept] == ["A", "B"]  # top-2 by relevance, no floor


def test_apply_policy_caps_other_bucket():
    pairs = [(session(beanName=f"B{i}"), judgment(relevance=0.1 + i / 10)) for i in range(5)]
    kept = apply_policy(pairs, top_n=3, device_match_ids=set(), rare_device=False)
    assert len(kept) == 3


def test_apply_extraction_mode_orders_ranking_only():
    """Mode influences order (floor ON) but never drops sessions."""
    percolation = session(beanName="perc")
    immersion = session(beanName="imm")
    pairs = [
        (percolation, judgment(relevance=0.6, mode=0.9)),
        (immersion, judgment(relevance=0.8, mode=0.1)),
    ]
    kept = apply_policy(pairs, top_n=10, device_match_ids={id(percolation), id(immersion)}, rare_device=True)
    # Immersion has higher raw relevance but wrong mode -> ranked second.
    assert [k.bean_name for k in kept] == ["perc", "imm"]
    # With the floor OFF, pure relevance wins and mode is ignored.
    kept_rel = apply_policy(pairs, top_n=10, device_match_ids={id(percolation), id(immersion)}, rare_device=False)
    assert [k.bean_name for k in kept_rel] == ["imm", "perc"]


# --- formatting ---------------------------------------------------------------


def test_format_session_enrichment_and_tags():
    s = session()
    meta = {
        "process": "Natural",
        "process_common_name": None,
        "variety": "74158",
        "origin": "Ethiopia, Guji",
        "roast_level": "Light",
        "tasting_notes": ["Jasmine", "Peach"],
    }
    line = format_session(s, meta, device="orea", iced=True)
    assert line.startswith("[orea|iced] On 2026-11-01, brewed Guji Megadu by Coffever")
    assert "Origin: Ethiopia, Guji" in line
    assert "Process: Natural" in line
    assert "Variety: 74158" in line
    assert "Roast Level: Light" in line
    assert "Basics(sweetness: High)" in line
    assert "Intensity(sweetness: 4)" in line
    assert "Flavor Notes: Jasmine" in line
    assert line.endswith('-> Note: "Baby O, 15g, 200g, 92C, ZP6 4.8. Tastes great."')


def test_format_session_unenriched():
    line = format_session(session(beanUrlPath=None), None)
    assert not line.startswith("[")  # no device/iced tag
    assert "{" not in line  # no catalog metadata block


# --- catalog metadata ---------------------------------------------------------


def test_get_catalog_metadata_reads_view(tmp_path, monkeypatch):
    """Metadata loader maps the coffee_beans_with_origin view to enrichment dicts."""
    path = tmp_path / "meta.duckdb"
    conn = duckdb.connect(str(path))
    conn.execute(
        "CREATE TABLE coffee_beans_with_origin(bean_url_path VARCHAR, process VARCHAR, "
        "process_common_name VARCHAR, variety VARCHAR, country_full_name VARCHAR, "
        "region VARCHAR, roast_level VARCHAR, tasting_notes VARCHAR, producer VARCHAR)"
    )
    conn.execute(
        "INSERT INTO coffee_beans_with_origin VALUES ('/roaster/bean', 'Natural', NULL, "
        "'74158', 'Ethiopia', 'Guji', 'Light', '[]', 'Adado Coop')"
    )
    monkeypatch.setattr(bc.db, "conn", conn)
    reset_catalog_cache()
    meta = get_catalog_metadata()
    reset_catalog_cache()
    assert meta["/roaster/bean"]["process"] == "Natural"
    assert meta["/roaster/bean"]["origin"] == "Ethiopia, Guji"
    assert meta["/roaster/bean"]["producer"] == "Adado Coop"


# --- orchestrator -------------------------------------------------------------


class _Params:
    dose_g = 15.0
    brewer = "Baby Orea"
    grinder = "1Zpresso ZP6"


class _Request:
    bean_name = "Guji Megadu"
    roaster_name = "Coffever"
    bean_url_path = "/coffever/guji_megadu"
    process = "Natural"
    variety = None
    roast_profile = "Filter"
    tasting_notes = ["Jasmine"]
    additional_guidance = None
    parameters = _Params()


@pytest.fixture(autouse=True)
def _no_jev(monkeypatch):
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)


async def test_curate_deterministic_fallback_recency_cap(monkeypatch):
    """Without TYPESAFE_API_KEY: pre-filter + recency-ordered top-N, no Jev."""
    sessions = [session(date=f"2026-11-0{d}T10:00:00Z", beanName=f"B{d}") for d in range(1, 6)] + [
        session(date="2026-11-10T10:00:00Z", beanName="Guji Megadu"),  # same bean: bypass
        session(date="2026-11-11T10:00:00Z", beanName="Impression", brewingNotes="lovely cup"),  # dropped
    ]
    result = await curate_brew_context(sessions, _Request.bean_name, _Request.roaster_name, _Request())
    assert result.jev_used is False
    assert result.same_bean_sessions == 1
    assert result.candidates == 5
    assert result.dropped_no_params == 1
    assert len(result.for_other_beans) == 5  # under the top-N cap: all kept
    # Recency-ordered: newest first.
    dates = [line.split(",")[0] for line in result.for_other_beans]
    assert dates == sorted(dates, reverse=True)


async def test_curate_caps_other_bean_bucket(monkeypatch):
    sessions = [session(date=f"2026-11-0{d}T10:00:00Z", beanName=f"B{d}") for d in range(1, 16)]
    result = await curate_brew_context(sessions, _Request.bean_name, _Request.roaster_name, _Request())
    assert len(result.for_other_beans) == bc.TOP_N


async def test_curate_skips_jev_below_min_candidates(monkeypatch):
    """< JEV_MIN_CANDIDATES: no fan-out even with a key set (F8 degenerate case)."""
    monkeypatch.setenv("TYPESAFE_API_KEY", "test-key")
    called = False

    async def _fail(*a, **kw):
        nonlocal called
        called = True
        raise AssertionError("Jev fan-out must not run")

    monkeypatch.setattr(bc, "judge_sessions", _fail)
    sessions = [session(beanName=f"B{i}") for i in range(2)]
    result = await curate_brew_context(sessions, _Request.bean_name, _Request.roaster_name, _Request())
    assert not called
    assert result.jev_used is False
    assert len(result.for_other_beans) == 2

# --- custom bean flows --------------------------------------------------------


def test_build_bean_state_unknown_url_path_falls_back_to_request(monkeypatch):
    """A custom_*/unknown bean_url_path misses the catalog; request fields win."""
    monkeypatch.setattr(bc, "get_catalog_metadata", lambda: {})
    req = _Request()
    req.bean_url_path = "custom_abc123"
    state = build_bean_state("My Custom Washed Lot", "Home Roaster", req)
    assert state["bean_name"] == "My Custom Washed Lot"
    assert state["process"] == "Natural"  # straight from the request, no catalog override
    assert state["origin"] is None  # no catalog enrichment for custom beans
    assert state["tasting_notes"] == ["Jasmine"]


def test_is_same_bean_custom_placeholder():
    """The literal 'custom' placeholder cannot accidentally claim real sessions."""
    assert not is_same_bean(session(), "Custom Coffee Bean")
    # ...unless the user genuinely named the bean that
    assert is_same_bean(session(beanName="My Custom Coffee Bean"), "Custom Coffee Bean")

def test_build_bean_state_catalog_origin_wins_over_request(monkeypatch):
    """Catalog beans: normalized catalog origin/producer take precedence."""
    monkeypatch.setattr(
        bc, "get_catalog_metadata",
        lambda: {"/roaster/bean": {"origin": "Ethiopia, Guji", "producer": "Adado Coop"}},
    )
    req = _Request()
    req.bean_url_path = "/roaster/bean"
    req.origin = "Somewhere"
    req.origin_region = "Elsewhere"
    state = build_bean_state("Guji Megadu", "Coffever", req)
    assert state["origin"] == "Ethiopia, Guji"
    assert state["producer"] == "Adado Coop"


def test_build_bean_state_custom_bean_uses_request_origin(monkeypatch):
    """Custom beans (no catalog entry): origin composed from request fields."""
    monkeypatch.setattr(bc, "get_catalog_metadata", lambda: {})
    req = _Request()
    req.bean_url_path = "/custom/custom_abc123"
    req.origin = "Ethiopia"
    req.origin_region = "Guji"
    req.producer = "Adado Coop"
    state = build_bean_state("My Home Lot", "Home Roaster", req)
    assert state["origin"] == "Ethiopia, Guji"
    assert state["producer"] == "Adado Coop"


def test_get_catalog_metadata_for_paths_targeted_and_cached(tmp_path, monkeypatch):
    """Targeted path lookup fetches only requested beans and caches misses/hits."""
    path = tmp_path / "meta_paths.duckdb"
    conn = duckdb.connect(str(path))
    conn.execute(
        "CREATE TABLE coffee_beans_with_origin(bean_url_path VARCHAR, process VARCHAR, "
        "process_common_name VARCHAR, variety VARCHAR, country_full_name VARCHAR, "
        "region VARCHAR, roast_level VARCHAR, tasting_notes VARCHAR, producer VARCHAR)"
    )
    conn.execute(
        "INSERT INTO coffee_beans_with_origin VALUES "
        "('/r/a', 'Natural', NULL, '74158', 'Ethiopia', 'Guji', 'Light', '[]', 'Adado'),"
        "('/r/b', 'Washed', NULL, 'SL28', 'Kenya', 'Nyeri', 'Light', '[]', 'Karimikui')"
    )
    monkeypatch.setattr(bc.db, "conn", conn)
    reset_catalog_cache()
    try:
        meta = bc.get_catalog_metadata_for_paths(["/r/a", "/r/missing"])
        assert list(meta.keys()) == ["/r/a"]
        assert meta["/r/a"]["origin"] == "Ethiopia, Guji"
        # Second call for the same path should hit the per-path cache even if DB fails.
        monkeypatch.setattr(bc, "_load_catalog_metadata_for_paths", lambda *a, **k: (_ for _ in ()).throw(AssertionError("should hit cache")))
        cached = bc.get_catalog_metadata_for_paths(["/r/a", "/r/missing"])
        assert cached == meta
    finally:
        reset_catalog_cache()


async def test_judge_sessions_reuses_single_agent(monkeypatch):
    """judge_sessions reuses one Jev Agent instead of constructing one per candidate."""
    created = 0

    class _FakeAgent:
        async def run(self, state):
            return type("Res", (), {"output": judgment(relevance=0.7)})()

    def _get():
        nonlocal created
        created += 1
        return _FakeAgent()

    monkeypatch.setattr(bc, "_get_jev_agent", _get)
    candidates = [session(beanName=f"B{i}") for i in range(5)]
    pairs = await bc.judge_sessions(candidates, {"bean_name": "Target"}, {})
    assert len(pairs) == 5
    assert created == 1


async def test_curate_falls_back_on_jev_timeout(monkeypatch):
    """When Jev exceeds JEV_TIMEOUT_SECONDS, curation degrades cleanly to recency order."""
    import asyncio

    monkeypatch.setenv("TYPESAFE_API_KEY", "test-key")
    monkeypatch.setattr(bc, "JEV_TIMEOUT_SECONDS", 0.05)

    async def _slow_judge(*args, **kwargs):
        await asyncio.sleep(5.0)
        return []

    monkeypatch.setattr(bc, "judge_sessions", _slow_judge)
    sessions = [session(date=f"2026-11-0{d}T10:00:00Z", beanName=f"B{d}") for d in range(1, 6)]
    result = await curate_brew_context(sessions, _Request.bean_name, _Request.roaster_name, _Request())
    assert result.jev_used is False
    assert len(result.for_other_beans) == 5

