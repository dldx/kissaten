"""API tests for server-side brew-context curation on /v1/brew-assistant/recipe."""

import pytest
from test_api_brew_assistant import generate_test_jwt  # noqa: E402 - flat test layout

from kissaten.api.brew_assistant import (
    BrewParameterSummary,
    BrewRecipeResponse,
    BrewStep,
    RecipeAdjustment,
)
from kissaten.api.brew_context import CuratedHistory, TastingSessionContext


def fake_recipe_response() -> BrewRecipeResponse:
    return BrewRecipeResponse(
        introduction="A recipe.",
        concise_brewing_summary="V60, 15g, 225g. 20 clicks, 93C. 2:30.",
        parameters=BrewParameterSummary(
            coffee_dose_g=15.0,
            water_ratio="1:15",
            total_water_g=225.0,
            grind_size_recommendation="20 clicks",
            water_temp_c="93°C",
            filter_paper="V60 paper",
        ),
        steps=[
            BrewStep(
                id=1,
                title="Bloom",
                time_range="0:00 - 0:30",
                water_pour_g=30.0,
                accumulated_water_g=30.0,
                description="Pour 30g.",
            )
        ],
        adjustments=[RecipeAdjustment(condition="If sour", action="Grind finer")],
    )


class RecordingAgent:
    """Stands in for the PydanticAI agent, recording the user prompt."""

    def __init__(self):
        self.prompts = []
        self.history_analysis = None

    async def run(self, prompt):
        self.prompts.append(prompt)
        response = fake_recipe_response()
        return type("Result", (), {"output": response})()


@pytest.fixture
def recording_agent(monkeypatch):
    agent = RecordingAgent()

    def _get(history_analysis=False):
        agent.history_analysis = history_analysis
        return agent

    monkeypatch.setattr("kissaten.api.brew_assistant._get_agent", _get)
    yield agent


def curated(n_other: int, n_same: int = 0) -> CuratedHistory:
    lines_same = [f"same note {i}" for i in range(n_same)]
    lines_other = [f"other note {i}" for i in range(n_other)]
    return CuratedHistory(
        for_this_bean=lines_same,
        for_other_beans=lines_other,
        total_sessions=n_other + n_same,
        same_bean_sessions=n_same,
        candidates=n_other,
    )


def raw_sessions(n: int) -> list[dict]:
    return [
        {
            "date": f"2026-11-0{i + 1}T10:00:00Z",
            "beanName": "Some Other Bean" if i else "Pink Bourbon",
            "roasterName": "Standout Coffee",
            "brewingNotes": "V60, 15g, 200g, 92C, ZP6 4.8. Sweet and floral.",
            "selectedNotes": ["Jasmine"],
            "basics": {"sweetness": "High"},
        }
        for i in range(n)
    ]


def post_recipe(client, sessions: list[dict], headers=None):
    payload = {
        "bean_name": "Pink Bourbon",
        "roaster_name": "Standout Coffee",
        "process": "Washed",
        "raw_sessions": sessions,
        "previous_brewing_notes": {
            "for_this_bean": ["client bucket same-bean note"],
            "for_other_beans": ["client bucket other-bean note"],
        },
        "parameters": {"dose_g": 15.0, "brewer": "V60", "grinder": "Comandante C40"},
    }
    return client.post("/v1/brew-assistant/recipe", json=payload, headers=headers)


@pytest.mark.asyncio
async def test_recipe_uses_curated_buckets_and_history_analysis(client, recording_agent, monkeypatch):
    """When raw_sessions are present the server curation replaces the client buckets."""

    async def _fake_curate(sessions, bean_name, roaster_name, request, top_n=10):
        assert request.bean_name == "Pink Bourbon"
        assert len(sessions) == 4
        return curated(n_other=3, n_same=1)

    monkeypatch.setattr("kissaten.api.brew_assistant.curate_brew_context", _fake_curate)
    headers = {"Authorization": f"Bearer {generate_test_jwt()}"}
    resp = post_recipe(client, raw_sessions(4), headers=headers)

    assert resp.status_code == 200
    prompt = recording_agent.prompts[0]
    assert "same note 0" in prompt
    assert "other note 0" in prompt and "other note 2" in prompt
    assert "client bucket same-bean note" not in prompt  # fallback buckets ignored
    assert recording_agent.history_analysis is True  # 4 curated notes >= min


@pytest.mark.asyncio
async def test_recipe_gates_history_analysis_on_sparse_history(client, recording_agent, monkeypatch):
    """2 curated notes: no §8 (never derive ranges from one brew)."""

    async def _fake_curate(*args, **kwargs):
        return curated(n_other=1, n_same=1)

    monkeypatch.setattr("kissaten.api.brew_assistant.curate_brew_context", _fake_curate)
    headers = {"Authorization": f"Bearer {generate_test_jwt()}"}
    resp = post_recipe(client, raw_sessions(2), headers=headers)

    assert resp.status_code == 200
    assert recording_agent.history_analysis is False


@pytest.mark.asyncio
async def test_recipe_falls_back_to_client_buckets_on_curation_error(client, recording_agent, monkeypatch):
    async def _boom(*args, **kwargs):
        raise RuntimeError("jev down")

    monkeypatch.setattr("kissaten.api.brew_assistant.curate_brew_context", _boom)
    headers = {"Authorization": f"Bearer {generate_test_jwt()}"}
    resp = post_recipe(client, raw_sessions(4), headers=headers)

    assert resp.status_code == 200
    prompt = recording_agent.prompts[0]
    assert "client bucket same-bean note" in prompt
    assert "client bucket other-bean note" in prompt


@pytest.mark.asyncio
async def test_recipe_new_user_ships_empty_fallbacks(client, recording_agent):
    """No raw_sessions and no client buckets: empty fallbacks, no §8."""
    headers = {"Authorization": f"Bearer {generate_test_jwt()}"}
    payload = {
        "bean_name": "Pink Bourbon",
        "roaster_name": "Standout Coffee",
        "parameters": {"dose_g": 15.0, "brewer": "V60", "grinder": "Comandante C40"},
    }
    resp = client.post("/v1/brew-assistant/recipe", json=payload, headers=headers)

    assert resp.status_code == 200
    prompt = recording_agent.prompts[0]
    assert "No past brewing notes for THIS bean logged." in prompt
    assert "No brewing notes from other beans logged." in prompt
    assert recording_agent.history_analysis is False


@pytest.mark.asyncio
async def test_recipe_ratio_line_yields_to_history(client, recording_agent):
    """The hardcoded 1:15-1:17 default must not pin the ratio (F9)."""
    headers = {"Authorization": f"Bearer {generate_test_jwt()}"}
    resp = post_recipe(client, [], headers=headers)

    assert resp.status_code == 200
    prompt = recording_agent.prompts[0]
    assert "follow the user's demonstrated ratio instead of the 1:15-1:17 default" in prompt


@pytest.mark.asyncio
async def test_raw_sessions_accept_camel_case_aliases(client, recording_agent, monkeypatch):
    """The frontend's TastingSession shape round-trips through TastingSessionContext."""
    captured = {}

    async def _fake_curate(sessions, *args, **kwargs):
        captured["sessions"] = sessions
        return curated(n_other=3)

    monkeypatch.setattr("kissaten.api.brew_assistant.curate_brew_context", _fake_curate)
    headers = {"Authorization": f"Bearer {generate_test_jwt()}"}
    resp = post_recipe(client, raw_sessions(3), headers=headers)

    assert resp.status_code == 200
    s = captured["sessions"][1]
    assert isinstance(s, TastingSessionContext)
    assert s.bean_name == "Some Other Bean"
    assert s.note.startswith("V60")
    assert s.basics["sweetness"] == "High"

@pytest.mark.asyncio
async def test_recipe_custom_bean_url_path_not_in_catalog(client, recording_agent, monkeypatch):
    """Custom beans (custom_* url paths, not in coffee_beans_with_origin) still curate.

    Catalog enrichment is absent for the bean itself but the curation pipeline
    (pre-filter, device matching, prompt assembly) runs on the request fields.
    """
    async def _fake_curate(*args, **kwargs):
        captured["state"] = kwargs.get("request") or args[3]
        return curated(n_other=4)

    monkeypatch.setattr("kissaten.api.brew_assistant.curate_brew_context", _fake_curate)
    headers = {"Authorization": f"Bearer {generate_test_jwt()}"}
    payload = {
        "bean_name": "My Home Washed Lot",
        "roaster_name": "Home Roaster",
        "process": "Washed",
        "bean_url_path": "custom_abc123",
        "raw_sessions": raw_sessions(4),
        "parameters": {"dose_g": 15.0, "brewer": "V60", "grinder": "Comandante C40"},
    }
    resp = client.post("/v1/brew-assistant/recipe", json=payload, headers=headers)

    assert resp.status_code == 200
    assert captured["state"].bean_url_path == "custom_abc123"
    prompt = recording_agent.prompts[0]
    assert "other note 0" in prompt
    assert recording_agent.history_analysis is True  # 4 curated notes >= the >=4 threshold


captured: dict = {}

@pytest.mark.asyncio
async def test_recipe_custom_bean_prompt_carries_origin(client, recording_agent, monkeypatch):
    """Custom beans: origin/region/producer from the request reach the prompt."""
    async def _fake_curate(*args, **kwargs):
        return curated(n_other=4)

    monkeypatch.setattr("kissaten.api.brew_assistant.curate_brew_context", _fake_curate)
    headers = {"Authorization": f"Bearer {generate_test_jwt()}"}
    payload = {
        "bean_name": "My Home Washed Lot",
        "roaster_name": "Home Roaster",
        "process": "Washed",
        "origin": "Ethiopia",
        "origin_region": "Guji",
        "producer": "Adado Coop",
        "raw_sessions": raw_sessions(4),
        "parameters": {"dose_g": 15.0, "brewer": "V60", "grinder": "Comandante C40"},
    }
    resp = client.post("/v1/brew-assistant/recipe", json=payload, headers=headers)

    assert resp.status_code == 200
    prompt = recording_agent.prompts[0]
    assert "ORIGIN: Ethiopia, Guji" in prompt
    assert "PRODUCER: Adado Coop" in prompt

