---
type: "Experiment"
title: "Jev Brew-Context Prototype"
description: "Standalone prototype using TypeSafe's Jev System One model as a per-session relevance/keep-discard filter over a user's past tasting sessions before they enter the brew-assistant recipe prompt — with catalog metadata enrichment, holdout-based evaluation against the user's actual last session per bean, and prompt-variant experiments (history analysis, theory-temperature stripping)."
---

# Jev Brew-Context Prototype

## Goal

Improve the personalization context of the brew assistant
(`src/kissaten/api/brew_assistant.py`, `previous_brewing_notes`) by judging —
with TypeSafe's Jev System One model — which of a user's past tasting sessions
are actually relevant to the bean being brewed today, instead of shipping every
session the user ever logged. The recipe composer stays Gemini
(`gemini-3.5-flash`, the production agent and prompt); Jev only curates context.

The prototype is intentionally standalone and read-only:
`scripts/jev_brew_context_prototype.py` over `frontend/local.db` (the Dexie
mirror of `tasting_sessions` / `custom_beans`) plus a read-only open of
`data/kissaten.duckdb` for bean metadata. No existing source file is modified;
production models/prompt are imported as-is
(`kissaten.api.brew_assistant.BrewRecipeRequest` / `BrewRecipeResponse` /
`get_assistant_prompt`) so experiments isolate exactly one variable at a time.

## Baseline (current production behavior)

The frontend (`frontend/src/routes/(main)/brew-assistant/+page.svelte`) loads
ALL tasting sessions with notes > 4 chars, stringifies each via
`formatTastingForAI`, and splits them into two buckets purely by name/URL match
(`isSameBeanAsSelected`): `for_this_bean` and `for_other_beans`. Both buckets
are shipped to the recipe agent verbatim.

Measured on the test account (86 sessions / 84 with notes /
59 distinct beans, Jun–Nov 2026):

| Metric | Value |
|---|---|
| Tokens shipped per recipe request | ~7.8k |
| Sessions in `for_other_beans` for a typical bean | ~80, mostly irrelevant |
| Notes containing brew parameters (gear/clicks/temps/pours) | 78/84 |
| Pure tasting impressions (no brew signal) | 8/84 |
| Sessions with no bean link at all ("Thai coffee from Andressa") | ~11–17 |

Weaknesses: name-only bucketing (roaster/lot ambiguity breaks it), no relevance
semantics (an espresso session is as "relevant" to a V60 request as another
pour-over), no keep/discard, and no per-session signal weighting (a note with a
self-correction is worth more than "very tasty").

## Prototype pipeline

1. **Load** sessions from SQLite; resolve the target bean's profile
   (process/variety/origin/tasting notes) from `custom_beans` or, for catalog
   beans, `coffee_beans_with_origin` (joined on the session's `beanUrlPath`).
2. **Deterministic pre-filter (code owns exact lookups):** sessions for the
   same bean bypass Jev entirely (they go to `for_this_bean`); notes with no
   brew-parameter regex hit are dropped (pure impressions can't inform a recipe).
3. **Jev fan-out** — one small request per candidate session, independent
   questions over the same state (`Agent('typesafe:jev-latest', output_type=SessionJudgment)`):
   - `relevance` — **float Field(ge=0, le=1) → raw Noul probability** (see
     Finding F1): could this session help personalize a recipe for THIS bean?
   - `match_reason` — **Choice**: `same_bean | same_producer_or_farm |
     same_process | similar_flavor_profile | same_brewer_and_grinder |
     general_brewing_style | not_relevant`
   - `dialing_signal` — **Noul**: does the note contain reusable parameters or
     an explicit self-correction ("next time …", "a bit over-extracted")?
   - `transferability` — **Score** (IntEnum 1–5 with member docstrings): how
     much of the session's approach transfers.
   State per request: the current bean's profile + one candidate session
   (~100-char note + ratings). 79 sessions judged in ~5–6 s (~12–15/s at
   concurrency 8).
4. **Policy in code:** rank by (relevance, transferability, dialing_signal,
   recency), cap `for_other_beans` at top-N (default 10), keep `for_this_bean`
   unconditionally.
5. **Enriched history lines:** each kept line carries the bean's catalog
   metadata — `{Origin: Ethiopia, Sidamo | Process: Lacto-ferment natural |
   Variety: Enat Buna, 74158, 74112}` — restoring what the frontend's
   `formatTastingForAI` *intends* via `t.beanData` but usually lacks in stored
   sessions (F2).
6. **Recipe generation** with the production agent/prompt, plus a §8
   "Personal History Analysis" addition (treat notes as data; extract the
   user's parameter clusters on the same gear; honor self-corrections;
   user-beats-theory precedence).

Context cost: ~7.8k tokens → ~1k (top-10) / ~2.4k (top-25).

## Evaluation: holdout methodology

For each bean: remove the bean's most recent session (the holdout), drop every
session dated after it (temporal leakage guard — simulate what history existed
at the moment of that brew), generate the recipe, compare against the holdout
note (`--holdout-last`). Beans tested: Pangkhon (custom bean, only session held
out), Guji Megadu Ethiopia, M20, Ecuador – Finca Eliza, Finca Soledad TyOxi.

### Headline results

- Structure (dose/water/pours) reproduces almost exactly in every run.
- **Grind: exact in most holdouts** (Guji ZP6 5.2; M20 ZP6 4.8; TyOxi JX-Pro
  2.9.0 correctly translated to "ZP6 ~5.0 — calibrated from your preferred
  JX-Pro 2.7–2.8 range").
- **Temperature: systematic hot bias** — the one persistent residual (see F4/F5).
- Process-aware ranking works after enrichment: `same_process` tops the
  rankings where it should (Guji's top-4 picks are all natural/lacto lots at
  rel 0.69–0.72; M20's #1 is the Peru SL9 anaerobic lot at 0.75).

### Prompt-variant matrix (3 beans × top-N × prompt variants)

| Question | Result |
|---|---|
| Does more context help (top-10 → 25 → 45)? | **No.** Quality flat; extra notes add tokens, not signal. Keep top-10 (maybe 15). |
| Does a history-analysis prompt section help? | **Yes.** Avg temp error +2.0°C → ~+1.0°C; the model began honoring written self-corrections (M20: "maybe lower temp next time" → 90°C instead of the 92°C default) and citing per-session contrasts in the `introduction`. |
| Do enriched history lines (process/variety/origin per note) help? | Neutral on raw parameters, but visibly better grounded reasoning — the model cites the bean's process ("Oxidator process Typica") and cross-grinder calibration in its justifications. |

## Findings

**F1 — Get raw probabilities, not thresholded bools.** The pydantic-ai
TypeSafe adapter thresholds nouls at `decision_boolean_threshold` before they
reach structured output; with a `bool` field every session above 0.5 looks
identical, and 79/79 sessions came back "relevant" with `match_reason`
collapsed to the catch-all. A field typed `float = Field(ge=0.0, le=1.0)` maps
to the *raw* noul (`_set(args, name, answer.noul * bound)` in
`pydantic_ai.models.decision`), which is what ranking needs.

**F2 — Candidate coverage: the model cannot judge an omitted value.** The
first relevance run ignored varietal/origin/process entirely because candidate
sessions carried only name/roaster/note while the current bean had full
metadata — a one-sided comparison. Jev anchored on the only visible
discriminative tokens (gear names in the note text), so picks clustered by
brewer and `same_process`/`similar_flavor_profile` never fired. Enriching each
candidate with catalog metadata from `coffee_beans_with_origin` +
`custom_beans` (37/47 + 10/47 URL paths = full coverage) fixed it: process-aware
reasons fired, transferability spread widened, recipe temps moved toward the
holdout. Any production port must enrich candidates the same way.

**F3 — Judgment stability is the weak spot at the fringe.** Three independent
judgment passes at identical settings: median relevance ~0.50, max ~0.65 —
compressed and centered on 0.5. Run-to-run per-session jitter is typically
±0.05 (worst ±0.09, enough to cross a threshold). Jaccard overlap of kept sets:
thr 0.5 / top-10 → 0.43–0.54 (noisiest cut, because the threshold bisects the
densest part of the distribution); top-5 or top-20 → 0.67–0.82; stable core
(top-10 in all 3 runs) = ~6 sessions, and they are exactly the right ones
(coolest-brew sessions, the `same_process` hit, the exact-grind match).
Mitigations: rank-only policy (no absolute threshold — scores are compressed
and version-dependent), 3-pass ensembling (~1s extra wall time at current
throughput), pinning a dated model (`jev-1.x.y`) instead of `jev-latest`. The
*discard* half is far more trustworthy than the keep ordering: parameter-free
notes, dad/gift brews, and espresso sessions are consistently bottom-ranked
across runs.

**F4 — User history ≠ user preference.** The strongest negative result. Hypothesis
tested: with a rich history, strip the extraction-theory temperature ranges from
the prompt so the model relies purely on the user's sessions
(`--temp-policy auto`, richness = ≥5 curated notes carrying explicit temps).
The mechanism works (the model does cite history for its temperature choice),
but every holdout got ~1°C *worse* (Guji 92 vs 91; M20 92 vs 90–91; TyOxi 94 vs
93, confirmed stable across repeat controls). Reason: the session log records
what the user *brewed* — which is hot-biased (91–96°C, median ~92) because it
includes the brews they later corrected — while their revealed preference is
88–92°C. The theory ranges (88–91°C for naturals/anaerobics) acted as a
corrective prior pulling toward that preference; the best results come from the
*tension* between theory and history plus self-corrections, not from either
alone. Default left at `--temp-policy never`; `auto`/`always` retained for
other users whose histories may be differently distributed.

**F5 — The residual ~+1°C temp bias is an aggregation problem for code, not
the model.** Parsing temps/clicks from the already-curated notes
deterministically and injecting a computed baseline line ("User's demonstrated
baseline on Baby Orea + ZP6 across N sessions: 88–92°C, median 90, ZP6
4.5–5.2, 2:15–2:30") would turn "please analyze the notes" into an
unmissable fact — the same "code owns the calculation, the model supplies
semantics" split as the smart-search prototype. Not yet implemented.

**F6 — Same-bean history can lock in an outdated brew format.** Bette Buna
Lacto Natural: four earlier hot sessions drove the recipe, but the holdout was
an iced V60 brew — a format change the hot-history mimicry correctly ignored
and therefore missed. Passing the brew format in the request ("iced pour-over")
fixed it: the recipe built a concentrated-hot-over-ice structure (24g, 1:6.7
hot over ice, 3 pours, 30 clicks, 91°C vs holdout 24g, 260g/100g, 3 pours,
29 clicks, 92°C) instead of mimicking the hot sessions. The format signal in
the request dominates same-bean mimicry pressure.

**F7 — Rare methods need a device cascade; the naive alias table is brittle
in two different ways.** Testing rare brew requests (iced V60, AeroPress,
Cafelat Robot lever espresso) exposed that Jev's relevance is
bean-similarity-dominated: device/format match is a tiebreaker at best
(`same_brewer_and_grinder` fired only once across all runs). Fix — a three-layer
cascade with a strict division of labor:

1. **Deterministic device detector** (alias table → canonical family:
   orea / v60 / relax_fruit / aeropress / cafela_robot / …; the user's whole
   84-session vocabulary is ~6 families, and the device names the first clause
   of every note). Its verdict is ONLY used as a *recall floor*: same-device
   sessions are force-kept when the device is rare in history
   (`--device-floor-max`, force = count ≤ 3), and its family tag is injected
   into Jev state and onto history lines (`[aeropress]`). It never classifies
   extraction mode and never causes a drop.
2. **Jev `same_extraction_mode` noul**: judges the *procedure described in the
   note* (percolation / immersion / hybrid / pressure), explicitly instructed
   not to trust device names — because the same device can be brewed either
   way. Verified against real data: for a "percolation AeroPress" request,
   Jev scored the 2-pour drawdown-style session 0.62, the ambiguous
   "1 min total" 0.34, and "steep then plunge" 0.09 — correctly ordering
   percolation above immersion where a token lookup cannot (all three notes
   say "Aeropress"). Note this user's own history contains all modes
   ("Relax Fruit (switch)", "50g bloom, 80g immersion" inside a pour-over).
3. **Policy**: floor → inclusion; mode → ranking order only. Under-ranking is
   recoverable; dropping is not.

Brittleness accounting for the naive-table version this replaces: unknown
brewers fall through to Jev (worst case = today's behavior, self-healing via
user-history-derived vocabulary), and usage-style classification is kept away
from regex entirely — the detector asserts only what it is infallible at.

Also corrected during rare-method testing: an earlier reading of the
AeroPress holdout blamed Jev for ranking an AeroPress session at rel 0.30 —
that session was in fact *temporally excluded* (brewed after the holdout
date); the ranked lines were Lumen's non-AeroPress sessions. A first-ever
method brew correctly has no same-device history. Holdout interpretation
requires checking the candidate pool, not just the output recipe.

Robot-lever result: with the device family in state, Jev's #1 pick for the
GESHA VILLAGE espresso holdout was the user's other Cafelat Robot session
(rel 0.74, t=4, `same_brewer_and_grinder`) and the recipe honored the
"coarser next time" self-correction (ZP6 1.8 vs 1.4) — but it produced a
conventional 1:2.67 ratio instead of the user's 1:6 turbo split-cup style:
rare-method *idiom* transfer remains open, only device constraints transferred.

F7b — Turbo-shot requests close the idiom gap through the request surface,
not history. With `--guidance "Turbo shot."` (minimal), the recipe is
genuinely turbo-shaped (1:3.0, 45g yield, fast pull, low pressure) instead of
the conventional 1:2.5 — the model knows the idiom from one word — but it
anchors on the textbook definition. With the preference spelled out
("1:6-ish split cup, fast 20s, coarse-ish"), the recipe lands on the holdout
itself (1:6/90g/20s, ZP6 1.8 coarser — matching the user's "go courser"
correction that was invisible to the model). Two-part conclusion: idiom
*recognition* comes from the request (correct channel — at brew time the user
often has no prior session in the new style, which is why they're asking);
idiom *calibration* needs either user specification or accumulated same-idiom
sessions. Product implication: method presets (turbo / standard / iced) in
the request UI would make the minimal phrasing sufficient.

**F8 — New-user and sparse-history behavior is the degenerate case, and it
is clean.** The pipeline is O(sessions), so a brand-new account (0 sessions)
skips the Jev fan-out entirely — zero requests, zero latency, zero cost — and
ships the production prompt's existing empty-bucket fallbacks, i.e. exactly
today's theory-driven recipe minus the token dump. Verified with a
`--limit-history` simulation: N=0 produces a pure extraction-theory recipe
(92°C, 1:16 for a natural on Baby Orea) driven by the request's bean profile
(process/variety/origin arrive from the API/catalog regardless of history);
N=2 keeps and judges both sessions in 0.7s, floor ON but harmless, recipe
landed between theory and the two sessions (91°C) without overfitting.
Sparse-band rules for production: skip the fan-out below ~3 candidates;
gate the §8 history-analysis prompt section (or F5's computed baseline line)
on a minimum session count so the model never "derives ranges" from one
brew; temperature policy auto-resolves correctly (theory stays ON until ≥5
temp-bearing notes — sparse users get the theory prior, which F4 showed is
the corrective prior the mid-richness zone also needs). The device floor is
naturally right for new users: with few sessions, every same-device one is
gold. Cost curve is anti-regressive: zero at signup, growing with history,
capped value-per-token via top-N.

**F9 — Learning an unconventional style (synthetic-user simulation): the
production prompt actively overrides the user; two prompt fixes close it.**
Simulated a user with a consistent, deliberately non-conventional style —
80°C main water, 60°C cold bloom, short ratios (~1:13) — across 7 synthetic
sessions on real catalog beans spanning multiple process families (so the
style is user-level, not process-level), then requested a recipe for a bean
they never brewed (washed Green Tip Gesha, where theory §1 says 93–96°C):

| Prompt variant | Temp | Ratio | Learned the style? |
|---|---|---|---|
| current (production) | 94–95°C | 1:16 | **No — actively overrides**: "We step away from low-temperature blooming here" |
| improved (§8 history analysis) | 60°C bloom / 80°C main | 1:16 | Partially — temps fully adopted, ratio not |
| improved + history-aware ratio line | 60°C bloom / 80°C main | **1:13.3** | Fully |

Findings within the finding: (1) §8 makes the model follow user style over
theory even at an extreme contradiction (80 vs 93–96), and the most
*salient* signature (the 60°C cold bloom) transferred even in the partial
case. (2) The ratio regression was traced to a hardcoded line in the
production *user* prompt — "normally between 1:15 and 1:17" — which silently
pins the ratio regardless of history; one sentence ("if the user's notes
consistently use a different ratio, follow the user") fixed it. This is a
production prompt bug the simulation exposed: hardcoded defaults in the
prompt silently cap how much a user can personalize. (3) Caveats: the
synthetic history is cleaner than real ones (consistent, positive outcomes);
one run per variant, though the gaps are large (94 vs 80°C), not marginal;
and "user wins" needs a stated-deviation escape hatch (§8 already requires
the model to state any deviation + reason) — personalization should not
disable the model's ability to warn when a preference may be counterproductive.

## Reproducing

```bash
# Single holdout test with the full matrix sweep
LOGFIRE_DISABLED=1 uv run python scripts/jev_brew_context_prototype.py \
    --user-email <user-email> --bean "Guji Megadu Ethiopia" \
    --holdout-last --top-n-list 10,25 --prompt-variants current,improved

# Baseline comparison (current behavior: dump all sessions)
... --holdout-last --no-jev

# Judgment stability (no Gemini cost)
... --holdout-last --no-recipe   # run 3×, compare judgment lines

# Inspect the exact prompt shipped to Gemini
... --holdout-last --dump-prompt
```

Requires `TYPESAFE_API_KEY` and `GOOGLE_API_KEY` in `.env`.

## Integration sketch (see "Production implementation" below — shipped)

- Server-side context builder (the frontend currently does the bucketing):
  pre-filter → Jev fan-out → policy → enriched lines → prompt; the frontend
  would send only bean + device parameters.
- Reuse the existing Jev adapter pattern (`src/kissaten/ai/jev/agent.py`,
  `KISSATEN_AI_SEARCH_ENGINE`-style engine selection) and cache a per-user
  curated/relevance snapshot invalidated on new sessions, so recipe requests
  don't re-judge 80 sessions every time.
- Keep Gemini as the composer; Jev is context selection only.

## Production implementation (implemented)

The prototype's curation pipeline now runs server-side. Wiring:

- `src/kissaten/api/brew_context.py` — the curation module. Ported from this
  prototype: deterministic pre-filter (`has_brew_parameters`, `is_same_bean`),
  same-device floor (≤2 same-device sessions force-kept), extraction-mode
  tie-breaker (ranking only, never drops),
  Jev judgment fan-out — one `Agent("typesafe:jev-latest")` call per candidate
  session capped at `JEV_CONCURRENCY = 8`, skipped entirely below
  `JEV_MIN_CANDIDATES = 3` (the F8 degenerate case: with so few candidates the
  deterministic recency fallback is cheaper and just as good),
  catalog enrichment from `coffee_beans_with_origin`, and graceful fallbacks:
  Jev failure or a missing `TYPESAFE_API_KEY` falls back to recency-ranked
  pre-filter results (Jev is curation only — the recipe must never fail because
  of it).
- `src/kissaten/api/brew_assistant.py` — the `/v1/brew-assistant/recipe` request
  gains `raw_sessions` + `bean_url_path`; the endpoint calls `curate_brew_context`
  and builds the prompt with curated buckets. The client's
  `previous_brewing_notes` buckets are still accepted and used only as fallback
  when curation fails or the client sends no raw sessions. The `history_analysis`
  flag (§8 prompt gating) is set from curated-session count, not raw dumps —
  thresholds: same-device ≥2, else ≥4 (F3). The F9 ratio-yield line ("follow the
  user's demonstrated ratio instead of the 1:15-1:17 default") is in the user
  prompt. Agent is cached keyed on the flag (personal-prompt variants are static
  per flag value).
- `frontend/src/routes/(main)/brew-assistant/+page.svelte` — sends
  `raw_sessions` (camelCase aliases mapped server-side onto
  `TastingSessionContext`) plus `bean_url_path`; keeps the client buckets as
  fallback; the transparency popover explains the server-side curation step.
- Custom bean origin support: `BrewRecipeRequest` gains `origin`,
  `origin_region`, `producer`; the frontend composes them from the bean's
  `origins[]` (`extractOriginInfo`, identical `Bean[]` shape for custom and
  catalog beans), and `resolve_origin` prefers catalog enrichment for catalog
  beans while custom beans (`custom_*`/unknown URL paths) rely on the request
  fields. The recipe prompt gained `ORIGIN:`/`PRODUCER:` lines and the Jev
  `bean_state` carries origin/producer for both flows. The catalog metadata
  loader now also selects `producer` from `coffee_beans_with_origin`.
- Tests: `tests/unit/test_brew_context.py` (28 tests across 18 functions —
  pre-filter, device detection, floor policy, enrichment formatting, catalog
  loader, fallback orchestrator, custom-bean state/origin fallback) and
  `tests/test_api_brew_context.py` (8 API tests — curated buckets reach the
  prompt, §8 gating on count, fallback to client buckets, new-user empty
  strings, F9 line, camelCase round-trip, custom `custom_*` URL path and
  origin/producer in the prompt).

Deliberate deviations from the prototype:

- Judgments fan out per-session (`JEV_CONCURRENCY = 8`) instead of one
  whole-batch prompt — each judgment stays small and latency-bounded, at the
  cost of N short model calls instead of 1 long one.
- Jev is skipped below 3 candidates; the prototype judged everything.
- The per-user curated/relevance cache (sketch bullet 2) is deferred: without
  it, the added latency per request is one Jev fan-out round-trip, and the
  request is already seconds long due to recipe generation. Revisit when
  measuring Jev fan-out p50 > ~2s on production history sizes.
