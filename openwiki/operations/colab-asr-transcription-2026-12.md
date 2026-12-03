---
type: "Operations"
title: "Colab T4 ASR Transcription Runbook — 2026-12"
description: "How to transcribe the podcast backlog with faster-whisper on a Google Colab T4, managed with uv and hosted in herdr. Covers session provisioning, CUDA/cuDNN library traps, Buzzsprout CDN geo-blocking, batched-inference settings that prevent hotword regurgitation, and quality gates."
---

# Colab T4 ASR Transcription Runbook — 2026-12

## Context

Kissaten has ~145 podcast episodes in `podcast_data/` — 87 `making-coffee-with-lucia-solis` and 58 `tim-wendelboe`. Transcripts feed `scripts/ingest_podcasts.py` → `kissaten refresh-media` → `/v1/podcasts/search`.

44 episodes (~41.5 hours of audio, 4.21 GB) had no transcript and needed transcribing. The local machine is an RTX 4060 Max-Q (8 GB), where faster-whisper `large-v3` measured only **0.35–0.66× realtime** — slower than realtime. 41.5 h of audio would have taken 63–118 h locally.

The job was moved to a Colab T4 instead. Final result: **44/44 episodes, mean 20.94× realtime, ~1 h 46 m total** wall clock across two passes.

## Setup Architecture

Three layers, all on the Colab VM:

1. **`uv` project** at `/content/asr/` — a `pyproject.toml` with exact pins plus a `transcribe.py` CLI (`run` / `status` subcommands). Reproducible and inspectable.
2. **`herdr`** (terminal workspace manager) hosting the job in a detached pane so it survives SSH disconnects. Installed with `curl -fsSL https://herdr.dev/install.sh | sh` → `/root/.local/bin/herdr`, which is **not** on the default PATH.
3. **`tmux` as fallback**:

```bash
tmux new-session -d -s asr 'bash /content/asr/run.sh 2>&1 | tee -a /content/asr.log'
```

A `run.sh` wrapper exported `LD_LIBRARY_PATH` and exec'd the job, so a reconnecting shell only had to re-attach or tail the log:

```bash
#!/usr/bin/env bash
set -euo pipefail
export LD_LIBRARY_PATH="/usr/lib64-nvidia:$(find /usr/local/lib/python3.13/dist-packages/nvidia -type d -path '*/nvidia/*/lib' | paste -sd: -):${LD_LIBRARY_PATH:-}"
exec uv run --project /content/asr python transcribe.py run
```

## Required Inference Settings

These are mandatory; each one is load-bearing.

```python
from faster_whisper import WhisperModel, BatchedInferencePipeline

model = WhisperModel("large-v3", device="cuda", compute_type="float16")
pipeline = BatchedInferencePipeline(model=model)

segments, info = pipeline.transcribe(
    audio_path,
    batch_size=8,
    beam_size=5,
    vad_filter=True,
    language="en",
    word_timestamps=False,
    without_timestamps=False,
    condition_on_previous_text=False,
    hotwords=",".join(hotwords),
)
```

- `word_timestamps=False` — downstream format is segment-level `{text, timestamp: [start, end]}`, so word timestamps are wasted work.
- **`without_timestamps=False`** — `BatchedInferencePipeline` defaults this to `True` and would silently drop all segment timestamps.
- **`condition_on_previous_text=False`** — MANDATORY. With it left on, the model regurgitated the hotword list for ~19 consecutive blocks at the start of the transcript **and** ran ~2.3× slower (5.74× vs 12.97× realtime on the same episode).
- Per-episode `hotwords` passed as a comma-joined string.

## Measured Throughput

RTF below is audio seconds processed per wall-clock second (higher is better).

| Config | RTF | Peak VRAM |
|---|---|---|
| Single-stream, default `condition_on_previous_text=True` | 5.74× (and produced regurgitated output) | ~5.1 GB |
| Single-stream, `condition_on_previous_text=False` | 12.97× | — |
| Batched `batch_size=8` | **20.9–22.2×** | ~6.5 GB |

Full-run projection: 41.5 h audio ÷ ~21× ≈ 2 h. Actual: 1 h 46 m.

## Pitfalls

### 1. `uv run python <script>` ignores PEP-723 inline dependencies

Running `uv run python scripts/get_podcast_episodes.py` fails with:

```text
ModuleNotFoundError: No module named 'feedparser'
```

The dependencies are declared only in the script's `# /// script` block, which is honored when the script is executed directly. Use `uv run <script.py>`. This bit us twice, in the podcast and blog scripts.

### 2. The Colab session was not the requested GPU

The named session reported `accelerator: NONE`, had no `/dev/nvidia*`, and `nvidia-smi: command not found` — it was a CPU/STANDARD runtime. Always verify with `nvidia-smi` before running anything, and re-provision if needed.

### 3. `colab ssh` allows only one concurrent connection

Running two commands in parallel yields:

```text
[colab] Already-active SSH session (HTTP 429)
```

An orphaned local `colab ssh` client (PPID 1) can hold the slot indefinitely. Run all SSH/scp strictly sequentially, and check `ps aux | grep 'colab ssh'` when a connection fails.

### 4. `av` version pinning

`faster-whisper==1.2.1` breaks with `av` 19.x:

```text
TypeError: open() got an unexpected keyword argument 'metadata_errors'
```

Pin `av==16.0.0`.

### 5. A CUDA-13 image still needs CUDA-12 libraries

`ctranslate2` declares no `nvidia-*` wheels, so a fresh venv fails with:

```text
RuntimeError: Library libcublas.so.12 is not found or cannot be loaded
```

Fix: export `LD_LIBRARY_PATH` including the system cu12 dirs, e.g. discovered via

```bash
find /usr/local/lib/python3.13/dist-packages/nvidia -type d -path '*/nvidia/*/lib'
```

plus `/usr/lib64-nvidia`. Note the venv itself may have no `nvidia/` dirs, so do not assume the libs live next to the project.

### 6. Buzzsprout blocks the Colab egress region (HTTP 403)

`audio.buzzsprout.com` (Amazon CloudFront) returns a hard 403 `Request blocked` for the VM's region. Browser headers, `Referer`, `Range`, session cookies, alternate URL forms, RSS `enclosure` URLs, and two public proxies all failed. **`curl` also gets 403** — but from a *local* machine, Python `requests` with a browser User-Agent succeeds. So: **download Buzzsprout audio locally and `scp` it to the VM.** Podbean (`mcdn.podbean.com`) works fine directly from Colab.

Practical consequence: the runner's "download from URL" path must tolerate a pre-staged local file. The tested design is a `/content/audio/` staging dir that the downloader checks first:

```python
if dest.exists() and dest.stat().st_size > 0:
    return dest
```

### 7. herdr specifics

- Installs to `/root/.local/bin` — not on PATH for non-interactive SSH shells; export it.
- Start a detached server with `nohup setsid herdr --session <name> server`.
- `herdr --remote <ssh-alias> --session <name>` and `herdr session attach <name>` both attach an **interactive TUI** and will hang a non-interactive shell. For scripted inspection use the read form: `herdr --session <name> pane read <pane-id> --source recent-unwrapped --lines 60`.
- `herdr --remote` requires a real OpenSSH host alias in `~/.ssh/config`; a bare `ProxyCommand` string is not enough.
- `herdr machine add` requires interactive SSH auth/approval and cannot be scripted.
- Pane/workspace IDs are issued by the server (`w1`, `w1:t1`, `w1:p1`) — read them from JSON responses, never predict them.

### 8. Colab sessions are ephemeral

`/content` is lost when the session stops. Model cache (~3.1 GB for `large-v3`), the venv, and outputs all vanish. Design for resume: skip episodes whose output already exists as a valid JSON object with non-empty text; write each transcript atomically (tmp + rename); append one line per episode to `progress.jsonl`.

### 9. Session cap is ~12 h (24 h on Pro+)

Our 41.5 h of audio completed in ~2 h of compute, so it fits easily. Even so: checkpoint per episode, sync results off the VM, and assume the session may die.

### 10. The runner deletes each MP3 after successful transcription

`audio.unlink()` leaves `/content/audio/` empty after a clean run. Do not treat the VM as an audio archive — the local `podcast_data/` remains authoritative.

## Quality Gates

Run these after transcription, before ingesting.

| Gate | Expected | Observed / Fix |
|---|---|---|
| Words per minute | ~80–220 | 135–172; outside the band indicates truncation or hallucination |
| Timestamp monotonicity | chunk starts non-decreasing | clamp `start = max(start, prev_end)`; drop zero/negative-length segments |
| Coverage | max chunk end within ~5% of audio duration | measured ≥99.6% |
| Hotword repetition | no runs of identical segments | a hotword >30× is a flag, but distinguish topical repetition from looping |
| Language contamination | no unexpected non-English characters | — |

- **Hotword repetition / regurgitation**: count each hotword's occurrences and check for runs of consecutive identical segments. A hotword appearing >30× is a flag — but distinguish *topical* repetition (e.g. `Kenya` mentioned 66× in a Kenya-focused episode) from pathological looping (consecutive identical blocks). The failure mode to catch is verbatim repetition of the hotword list, which is exactly what `condition_on_previous_text=True` caused.

## Where the Hotwords Come From

Per-episode hotwords are built from the episode **title + RSS description**, extracted into typed entities (persons / farms / locations / processes / varietals) by `scripts/extract_podcast_entities.py` (`google:gemini-2.5-flash-lite`), and written to `podcast_data/<podcast>/<slug>.entities.json`.

Sponsor/boilerplate tokens (Patreon, Bisbee, Hafner, etc.) are filtered out. Feeding a name that was never spoken causes fabricated transcript text and deleted real speech. Prefer a short, high-confidence list — the tested design capped at ≤20 items / ≤40 words.

## Best-Practices Checklist

1. Verify the runtime is actually the GPU you requested (`nvidia-smi`) before doing anything.
2. Pin exact versions in `pyproject.toml`: `faster-whisper==1.2.1`, `ctranslate2==4.9.1`, `av==16.0.0`.
3. Set `LD_LIBRARY_PATH` for cu12 libs when the image is CUDA-13.
4. Use `BatchedInferencePipeline(batch_size=8)` with `without_timestamps=False` and `condition_on_previous_text=False`.
5. Skip `word_timestamps` unless word-level alignment is genuinely required.
6. Pre-stage any CDN-blocked audio (Buzzsprout) locally and `scp` it.
7. Run detached under herdr/tmux; never rely on a live SSH call for a long job.
8. Checkpoint per episode; write atomically; keep a `progress.jsonl`.
9. Collect transcripts back to `podcast_data/` before stopping the session.
10. Run the quality gates before feeding transcripts into `ingest_podcasts.py` / `refresh-media`.
11. Stop the Colab session when done — it bills compute units while idle.

## End-to-End Pipeline Position

```text
podcast_data/*.mp3
  → [ASR on Colab]
  → podcast_data/<podcast>/<slug>.json
  → uv run python scripts/ingest_podcasts.py
  → podcast_data/<slug>.analysis.json
  → uv run kissaten refresh-media
  → data/podcasts.duckdb
  → /v1/podcasts/search
```