"""Regression tests for transcript discovery in scripts/ingest_podcasts.py.

Guards against non-transcript artifacts (``.entities.json``, ``.analysis.json``,
``.metadata.json``) and root-level manifests (``transcription_manifest.json``)
being picked up as transcripts and sent to Gemini.
"""

import importlib.util
import json
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parents[2] / "scripts" / "ingest_podcasts.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("ingest_podcasts", MODULE_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_json(path: Path, payload: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))


def test_discover_transcripts_excludes_sidecars_and_root_manifest(tmp_path, monkeypatch):
    podcast_dir = tmp_path / "podcast_data"
    blog_dir = tmp_path / "blog_data"

    ep_dir = podcast_dir / "some-podcast"
    _write_json(ep_dir / "episode-one.json", {"text": "hello", "chunks": []})
    _write_json(ep_dir / "episode-one.entities.json", {"entities": []})
    _write_json(ep_dir / "episode-one.analysis.json", {"summary": "x"})
    _write_json(ep_dir / "episode-one.metadata.json", {"title": "x"})
    _write_json(podcast_dir / "transcription_manifest.json", {"episodes": []})

    blog_ep_dir = blog_dir / "some-blog"
    _write_json(blog_ep_dir / "post-one.json", {"text": "hello", "chunks": []})
    _write_json(blog_ep_dir / "post-one.analysis.json", {"summary": "x"})

    module = _load_module()
    monkeypatch.setattr(module, "PODCAST_DATA_DIR", podcast_dir)
    monkeypatch.setattr(module, "BLOG_DATA_DIR", blog_dir)

    selected = module.discover_transcripts()

    assert selected == [
        ep_dir / "episode-one.json",
        blog_ep_dir / "post-one.json",
    ]
    assert all(p.name not in {"transcription_manifest.json"} for p in selected)
    assert all(not p.name.endswith((".entities.json", ".analysis.json", ".metadata.json")) for p in selected)
