# Scheduled Scraping

`kissaten run-all-scrapers` can be split across the day so we don't firehose
~150+ roasters in a single tick. A 16-batch hourly schedule is the supported
default, but the mechanism is generic: any number of batches is fine.

The recommended schedule scrapes **hourly** but refreshes and validates the
database **every 3 hours** (on every 3rd batch tick). Each refresh/validate
batch tick still benefits from the full traced `run_all_scrapers_batch` span,
so logfire shows `scrape → refresh → validate` as one timeline. Search
results are at most ~3 hours stale instead of ~1 hour, but each refresh does
more work in one go rather than 16 tiny ones. See [Database refresh](#database-refresh)
and [Database validation](#database-validation) for the rationale.

## How it works

Three flags on `run-all-scrapers` control the schedule:

| Flag | Purpose |
|---|---|
| `--num-batches N` | Split the shuffled scraper list into N roughly-equal chunks. Default `1` (run everything). |
| `--batch-index I` | 0-indexed chunk to run. Must satisfy `0 <= I < N`. Default `0`. |
| `--date YYYY-MM-DD` | Seed source for the shuffle. Defaults to today (UTC). Use to replay/backfill. |

The shuffle is seeded with `kissaten-<date>`, so:

- All 16 cron ticks on a given day see the **same** order — batch 0's last
  scraper is batch 1's first scraper, etc.
- The next day gets a **fresh** order, so we don't establish a fixed
  fingerprint per roaster over time.
- Replaying a past day with `--date 2026-07-02` is fully deterministic.

Chunks are interleaved (`[s0, sN, s2N, ...]`) rather than contiguous slices,
so each batch contains a mix of "early" and "late" scrapers in the shuffle
instead of always being the same prefix.

The default `--status available` filter is preserved, so the chunking happens
after filtering.

## Recommended cron (16 hourly batches, 04:00–19:00 UTC, 3-hourly refresh)

One line per slot is the readable form. The `$((10#$(date +\%H) - 4))`
arithmetic in the compact form computes `batch-index` from the current hour.

**Refresh ticks** (batch indices 3, 6, 9, 12, 15 → hours 07, 10, 13, 16, 19
UTC) run with default flags, so `kissaten refresh --incremental` and
`kissaten validate-db` fire as subprocesses at the end of the tick. All
other ticks pass `--no-refresh --no-validate` to skip those steps. Putting
a refresh on the last batch of the day (19:00) means nothing sits
unrefreshed overnight; the next refresh is at 07:00 next day.

### Readable form

```cron
# 16 hourly scraper batches, 04:00–19:00 UTC, 1 batch per slot
# Refresh+validate runs on hours 07, 10, 13, 16, 19 (batch indices 3, 6, 9, 12, 15)
0 4  * * *  cd /srv/kissaten && /usr/local/bin/uv run kissaten run-all-scrapers --num-batches 16 --batch-index 0   --no-refresh --no-validate >> /var/log/kissaten/scrape.log 2>&1
0 5  * * *  cd /srv/kissaten && /usr/local/bin/uv run kissaten run-all-scrapers --num-batches 16 --batch-index 1   --no-refresh --no-validate >> /var/log/kissaten/scrape.log 2>&1
0 6  * * *  cd /srv/kissaten && /usr/local/bin/uv run kissaten run-all-scrapers --num-batches 16 --batch-index 2   --no-refresh --no-validate >> /var/log/kissaten/scrape.log 2>&1
0 7  * * *  cd /srv/kissaten && /usr/local/bin/uv run kissaten run-all-scrapers --num-batches 16 --batch-index 3                                >> /var/log/kissaten/scrape.log 2>&1
0 8  * * *  cd /srv/kissaten && /usr/local/bin/uv run kissaten run-all-scrapers --num-batches 16 --batch-index 4   --no-refresh --no-validate >> /var/log/kissaten/scrape.log 2>&1
0 9  * * *  cd /srv/kissaten && /usr/local/bin/uv run kissaten run-all-scrapers --num-batches 16 --batch-index 5   --no-refresh --no-validate >> /var/log/kissaten/scrape.log 2>&1
0 10 * * *  cd /srv/kissaten && /usr/local/bin/uv run kissaten run-all-scrapers --num-batches 16 --batch-index 6                                >> /var/log/kissaten/scrape.log 2>&1
0 11 * * *  cd /srv/kissaten && /usr/local/bin/uv run kissaten run-all-scrapers --num-batches 16 --batch-index 7   --no-refresh --no-validate >> /var/log/kissaten/scrape.log 2>&1
0 12 * * *  cd /srv/kissaten && /usr/local/bin/uv run kissaten run-all-scrapers --num-batches 16 --batch-index 8   --no-refresh --no-validate >> /var/log/kissaten/scrape.log 2>&1
0 13 * * *  cd /srv/kissaten && /usr/local/bin/uv run kissaten run-all-scrapers --num-batches 16 --batch-index 9                                >> /var/log/kissaten/scrape.log 2>&1
0 14 * * *  cd /srv/kissaten && /usr/local/bin/uv run kissaten run-all-scrapers --num-batches 16 --batch-index 10  --no-refresh --no-validate >> /var/log/kissaten/scrape.log 2>&1
0 15 * * *  cd /srv/kissaten && /usr/local/bin/uv run kissaten run-all-scrapers --num-batches 16 --batch-index 11  --no-refresh --no-validate >> /var/log/kissaten/scrape.log 2>&1
0 16 * * *  cd /srv/kissaten && /usr/local/bin/uv run kissaten run-all-scrapers --num-batches 16 --batch-index 12                               >> /var/log/kissaten/scrape.log 2>&1
0 17 * * *  cd /srv/kissaten && /usr/local/bin/uv run kissaten run-all-scrapers --num-batches 16 --batch-index 13  --no-refresh --no-validate >> /var/log/kissaten/scrape.log 2>&1
0 18 * * *  cd /srv/kissaten && /usr/local/bin/uv run kissaten run-all-scrapers --num-batches 16 --batch-index 14  --no-refresh --no-validate >> /var/log/kissaten/scrape.log 2>&1
0 19 * * *  cd /srv/kissaten && /usr/local/bin/uv run kissaten run-all-scrapers --num-batches 16 --batch-index 15                               >> /var/log/kissaten/scrape.log 2>&1
```

### Compact form

```cron
0 4-6,8-9,11-12,14-15,17-18 * * * cd /srv/kissaten && /usr/local/bin/uv run kissaten run-all-scrapers --num-batches 16 --batch-index $((10#$(date +\%H) - 4)) --no-refresh --no-validate >> /var/log/kissaten/scrape.log 2>&1
0 7-19/3       * * * cd /srv/kissaten && /usr/local/bin/uv run kissaten run-all-scrapers --num-batches 16 --batch-index $((10#$(date +\%H) - 4))                      >> /var/log/kissaten/scrape.log 2>&1
```

The first line covers scrape-only hours (4–6, 8–9, 11–12, 14–15, 17–18).
The second line covers refresh ticks every 3 hours from 7 to 19 inclusive.
Both forms behave identically. The per-line form is easier to comment/disable
individual slots; the compact form is shorter and harder to typo.

### Post-scrape page-cache sync (19:00)

On this deployment the 19:00 tick is split onto its own line so the page-cache
mirror to Cloudflare R2 runs right after the last scrape batch of the day
(see [Page cache archive](../openwiki/operations/page-cache-archive.md) and
[`docs/CACHE_ARCHIVE.md`](CACHE_ARCHIVE.md)):

```cron
PATH=/usr/local/bin:/usr/bin:/bin:/snap/bin
0 19 * * * cd /srv/kissaten && /usr/local/bin/uv run kissaten run-all-scrapers --num-batches 16 --batch-index 15 >> /var/log/kissaten/scrape.log 2>&1; cd /srv/kissaten && /usr/local/bin/uv run kissaten cache-sync --verify >> /var/log/kissaten/cache-sync.log 2>&1
```

Details:

- The two commands are chained with `;`, not `&&` — a partial scraper failure
  (some roasters error every day) must not stop the archive mirror from
  syncing the pages that *were* fetched.
- The `PATH` line is required because `kissaten cache-sync` resolves `rclone`
  with `shutil.which`, and cron's default `PATH` (`/usr/bin:/bin`) does not
  include `/snap/bin` (snap-installed rclone).
- `--verify` runs a one-way `rclone check --size-only` after the copy and exits
  non-zero if any local archive is missing from R2; check
  `cache-sync.log` for failures.
- `cache-sync` loads the repo `.env` itself (`R2` credentials via
  `KISSATEN_R2_*`), so the cron line needs no exported secrets.
- A once-daily sync (instead of per-tick) keeps the multi-gigabyte local tree
  walk to once a day; the archive is append-only, so nothing is lost by
  delaying the upload until end of day.

## What each tick does

1. Filter scrapers by `--status` (default `available`).
2. Shuffle with `random.Random(f"kissaten-{date}")` so order is deterministic
   for that day.
3. Pick the chunk for `--batch-index`.
4. Run those scrapers sequentially (`--max-concurrent 1` by default).
5. On success/failure, log per-scraper and run-level stats to logfire.
6. Run `kissaten refresh --incremental` as a subprocess so the DB picks up
   everything this batch wrote. Pass `--no-refresh` to skip the refresh
   (e.g. when you'd rather a single nightly refresh in a separate cron,
   or in this schedule's scrape-only ticks that refresh every 3rd batch).
7. Run `kissaten validate-db` as a subprocess to catch silent data loss,
   referential-integrity damage, normalization regressions, and stale
   refreshes. Pass `--no-validate` to skip this step (e.g. scrape-only
   ticks in the 3-hourly-refresh schedule, where validation only runs on
   refresh ticks because the DB only changes then).

Each of those four phases is its own logfire span under a single parent
`run_all_scrapers_batch` span, so a tick's full trace (scrape → refresh →
validate) shows up as one timeline in the logfire UI. Every per-scraper
log event carries `batch_index`, `num_batches`, `date`, `seed`, and
`duration_seconds` so you can filter by batch or chart scrape duration
without correlating across unrelated events.

## Database refresh

The recommended schedule runs `kissaten refresh --incremental` on every
3rd batch tick (batch indices 3, 6, 9, 12, 15 → hours 07, 10, 13, 16, 19
UTC) — scrape-only ticks pass `--no-refresh`. Each refresh is a bit bigger
than the per-tick variant (3 batches of writes per refresh instead of 1),
but there are 5 refreshes/day instead of 16, so total refresh work is
roughly unchanged. Search results are up to ~3 hours stale rather than
~1 hour. Putting the final refresh on the 19:00 batch means nothing sits
unrefreshed overnight; the next refresh is 07:00 the following day.

If you'd rather refresh on every scrape tick (older behaviour, search
results ~1h stale, 16 small refreshes/day), drop `--no-refresh` from all
16 cron lines above. If you'd rather a single nightly refresh, see the
"single nightly refresh" cron variant below.

## Database validation

On the recommended schedule, `kissaten validate-db` runs only after each
refresh tick (every 3rd batch). The DB only changes on refresh ticks, so
re-validating the same unchanged data on scrape-only ticks would be
redundant. The check set is:

- **A. Volume drift** — table row counts vs. last-known-good snapshot (±2 %)
- **B. Required fields** — `name`, `roaster`, `url`, `scraped_at`, `in_stock` non-null
- **C. Referential integrity** — beans↔roasters and beans↔origins links intact
- **D. Normalization** — `price`→`price_usd` and `currency_rates` coverage
- **E. Freshness** — at least one bean scraped in the last 24 h
- **F. FTS index** — three sub-checks: `coffee_beans_fts_source` within 200
  rows of `coffee_beans`; the FTS index artifacts (`fts_main_coffee_beans_fts_source.docs`
  / `.terms`) exist, `docs` keeps pace with the source, and the terms
  dictionary is non-empty; and a functional `match_bm25(id, <probe term>)`
  probe returns at least one hit (the probe term comes from a live bean name,
  with a static fallback if no name is recoverable). The artifacts + probe
  sub-checks catch the failure mode where the FTS index is wiped or rebuilt
  against empty data — every `/search?fts_query=...` request then returns
  zero even though `coffee_beans_fts_source` looks close to `coffee_beans`
  in row count. If F fails, run `kissaten refresh` to rebuild.
- **G. In-stock drift** — global in-stock count drop >30 % vs snapshot, or any
  roaster with ≥10 in-stock beans in the snapshot now at 0. Catches mass
  `in_stock` flips that row-count checks cannot see (e.g. the 2026-07-27/28
  proxy outage, when failed scrapes marked whole catalogues out of stock).
  The snapshot gains `in_stock_beans` / `in_stock_by_roaster` keys the next
  time you re-baseline with `--update-snapshot`.
- **H. Batch health** — the last scraping batch (recorded by
  `run-all-scrapers` in `data/last_batch_results.json`) must not have ≥50 %
  failed scrapers or 0 beans found overall. A missing, unreadable, or stale
  (>36 h) batch-results file only skips the gate, so validation never
  deadlocks when scraping is paused.

A failure does **not** fail the cron tick (the rw DB itself is still
valid; we just shouldn't promote it to production). It logs an error
event and prints a red `❌` to the cron log. Pass `--no-validate` to
skip the check entirely (e.g. on the first run of a day, when you're
seeding a fresh DB and don't have a baseline snapshot yet).

The baseline snapshot lives at `data/.last_good_counts.json`. After a
green validation pass, you can refresh it with:

```bash
kissaten validate-db --update-snapshot
```

Only do this once the current DB is known-good; the snapshot is the
reference for tomorrow's drift check, so re-baselining against a bad
DB hides future regressions.

If you'd rather have a single nightly refresh:

```cron
0 4-18 * * * cd /srv/kissaten && /usr/local/bin/uv run kissaten run-all-scrapers --num-batches 15 --batch-index $((10#$(date +\%H) - 4)) --no-refresh >> /var/log/kissaten/scrape.log 2>&1
0 19 * * *   cd /srv/kissaten && /usr/local/bin/uv run kissaten run-all-scrapers --num-batches 15 --batch-index 14                                          >> /var/log/kissaten/scrape.log 2>&1
0 20 * * *   cd /srv/kissaten && /usr/local/bin/uv run kissaten refresh --incremental                                                                  >> /var/log/kissaten/refresh.log 2>&1
```

## Manual replay / backfill

To re-run a specific batch for a past day (useful for retrying a slot that
crashed):

```bash
kissaten run-all-scrapers --num-batches 16 --batch-index 3 --date 2026-07-02
```

Two runs of the same `(date, batch-index)` pair produce the same scraper
set, so you can correlate logs to the exact set of roasters that tick
should have touched.

To see what a batch would run without actually running it, add
`--max-concurrent 0` — wait, that's a no-op. Use `--continue-on-error` plus
a single dry-run, or just read the log line "Scrapers in this batch: ..."
that the CLI prints at startup.

## Tradeoffs and known limitations

- **No overlap protection.** A hung Playwright run that exceeds the hourly
  window will collide with the next cron tick. Acceptable for now; add
  `flock` (e.g. `flock -n /var/lock/kissaten.scheduler.lock …`) in the cron
  command if a slow scraper becomes a real problem.
- **No leader election.** If the cron host changes timezone (e.g. DST) you
  can get duplicate or skipped batches at the transition. Use UTC throughout.
- **Random order is per-day, not per-batch.** That is the whole point: each
  batch doesn't re-shuffle, so the cumulative schedule stays randomised but
  reproducible.
- **The refresh subprocess uses the production DB.** That's intentional
  (the CLI sets `KISSATEN_ALLOW_PRODUCTION_DB=1` via `kissaten refresh`),
  but means tests must not invoke this CLI against the real DB.
