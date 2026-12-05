"""visual_action: what is on screen as a moment signal, from the upload's CLIP index. It ships at weight 0 and costs
nothing until a weight is set (SIGNAL_WEIGHTS or a template)."""
import importlib.util
import logging
import sys
from pathlib import Path

import numpy as np
import pytest

from app import worker
from app.config import get_settings
from app.pipeline import WEIGHTS, PipelineOptions, PipelineTimeout, Timer, run_pipeline
from app.pipeline.visual import ACTION_PROMPTS, IDLE_PROMPTS, VISUAL_ACTION, action_values
from app.storage import get_storage, vindex_key
from tests.test_api import upload
from tests.test_launch import three_bursts  # noqa: F401

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
RED, BLUE = (1.0, 0.0, 0.0), (0.0, 0.0, 1.0)


class Colours:
    """Stands in for CLIP: the action prompts are red, the idle prompts are blue, an image is its mean colour."""
    def __init__(self):
        self.images = 0

    def embed_images(self, frames):
        self.images += len(frames)
        v = frames.reshape(len(frames), -1, 3).mean(axis=1).astype(np.float32) + 1e-3
        return v / np.linalg.norm(v, axis=1, keepdims=True)

    def embed_text(self, texts):
        return np.asarray([RED if t in ACTION_PROMPTS else BLUE if t in IDLE_PROMPTS else (0.577, 0.577, 0.577)
                           for t in texts], dtype=np.float32)


def test_the_signal_ships_at_zero():
    assert VISUAL_ACTION == "visual_action" and WEIGHTS["visual_action"] == 0.0
    assert not set(ACTION_PROMPTS) & set(IDLE_PROMPTS)


def test_action_values_are_per_second_high_where_the_frame_looks_like_action():
    emb = np.asarray([BLUE, BLUE, RED, RED, BLUE], dtype=np.float32)        # one frame every 2 s: action from 4 to 8 s
    vals = action_values(emb, 2.0, Colours(), 12)
    assert len(vals) == 12 and vals[:4] == [0.0] * 4 and vals[8:10] == [0.0, 0.0]
    assert vals[4] == vals[5] == vals[6] == vals[7] == pytest.approx(2.0)   # red - blue margin, shifted so idle is 0
    assert vals[10:] == [0.0, 0.0]                                          # past the last indexed frame
    assert action_values(emb, 2.0, Colours(), 3) == [0.0, 0.0, 0.0]         # shorter than the index: cut, not an error
    assert action_values(np.zeros((0, 3), np.float32), 2.0, Colours(), 4) == [0.0] * 4
    same = action_values(np.asarray([RED, RED], dtype=np.float32), 2.0, Colours(), 4)
    assert same == [0.0] * 4                                                # nothing stands out: nothing is scored


def _opts(**kw):
    return PipelineOptions(max_clips=1, clip_length=10, tighten=False, captions=False, **kw)


def test_weight_zero_never_asks_for_the_picture(three_bursts, tmp_path):  # noqa: F811
    def boom():
        raise AssertionError("the visual signal was computed at weight 0")
    timer = Timer()
    clips = run_pipeline(three_bursts, _opts(), tmp_path / "o", timer=timer, visual_action=boom)
    assert clips and "visual_action" not in clips[0].signals and "visual_action" not in timer.stages


def test_with_a_weight_the_picture_can_move_the_pick(three_bursts, tmp_path):  # noqa: F811
    plain = run_pipeline(three_bursts, _opts(), tmp_path / "a")
    assert plain[0].start < 34                                              # loudness alone: one of the earlier bursts
    calls = []

    def seen():
        calls.append(1)
        return [1.0 if 40 <= t < 48 else 0.0 for t in range(61)]           # the screen says: 40 to 48 s
    timer = Timer()
    clips = run_pipeline(three_bursts, _opts(weights={"visual_action": 5.0}), tmp_path / "b", timer=timer, visual_action=seen)
    assert calls == [1] and "visual_action" in timer.stages
    assert 34 <= clips[0].start <= 48 and clips[0].signals["visual_action"] > 0.3 and "visual_action_peak" in clips[0].features


def test_a_picture_model_that_fails_does_not_fail_the_job(three_bursts, tmp_path, caplog):  # noqa: F811
    def broken():
        raise RuntimeError("model failed to load")
    timer = Timer()
    with caplog.at_level(logging.WARNING):
        clips = run_pipeline(three_bursts, _opts(weights={"visual_action": 1.0}), tmp_path / "o", timer=timer, visual_action=broken)
    assert clips and "visual_action" not in clips[0].signals and timer.as_dict()["counts"]["visual_action_unavailable"] == 1
    assert "could not be computed" in caplog.text

    def late():
        raise PipelineTimeout()
    with pytest.raises(PipelineTimeout):                                    # out of time is still out of time
        run_pipeline(three_bursts, _opts(weights={"visual_action": 1.0}), tmp_path / "p", visual_action=late)
    nothing = run_pipeline(three_bursts, _opts(weights={"visual_action": 1.0}), tmp_path / "q", visual_action=lambda: None)
    assert nothing and "visual_action" not in nothing[0].signals            # no index: no signal, no error


def test_a_range_reads_its_own_seconds_of_the_picture(three_bursts, tmp_path):  # noqa: F811
    got = {}
    run_pipeline(three_bursts, _opts(weights={"visual_action": 1.0}, range={"start": 20, "end": 55}), tmp_path / "o",
                 visual_action=lambda: [1.0 if 40 <= t < 48 else 0.0 for t in range(61)],
                 on_signals=lambda series, base: got.update(series=series, base=base))
    vals = got["series"]["visual_action"]
    assert got["base"] == 20 and vals[20:26].max() > 0.5 and vals[:10].max() < 0.3      # source 40-48 s is index 20-28


def test_a_job_builds_the_index_once_stores_it_and_the_next_job_reuses_it(client, user, video, transcriber, monkeypatch):
    headers, _ = user
    up = upload(client, headers, video)
    body = {"upload_id": up["upload_id"], "options": {"max_clips": 1, "clip_length": 10}}
    clip = Colours()
    job_id = client.post("/v1/clips", json=body, headers=headers).json()["job_id"]
    assert worker.run_once(transcriber, embedder=clip) == "SUCCEEDED"
    assert clip.images == 0 and not get_storage().exists(vindex_key(up["upload_id"]))    # no weight: no frame embedded
    assert "visual_action" not in client.get(f"/v1/jobs/{job_id}", headers=headers).json()["result"]["stages"]

    monkeypatch.setattr(get_settings(), "signal_weights", '{"visual_action": 0.5}')
    job_id = client.post("/v1/clips", json=body, headers=headers).json()["job_id"]
    assert worker.run_once(transcriber, embedder=clip) == "SUCCEEDED"
    result = client.get(f"/v1/jobs/{job_id}", headers=headers).json()["result"]
    assert clip.images > 0 and result["counts"]["visual_index_frames"] == clip.images and "visual_action" in result["stages"]
    assert get_storage().exists(vindex_key(up["upload_id"]))                             # kept for Video Finder and the next job

    class NoImages(Colours):
        def embed_images(self, frames):
            raise AssertionError("the index was rebuilt")
    job_id = client.post("/v1/clips", json=body, headers=headers).json()["job_id"]
    assert worker.run_once(transcriber, embedder=NoImages()) == "SUCCEEDED"
    assert client.get(f"/v1/jobs/{job_id}", headers=headers).json()["result"]["counts"]["visual_index_reused"] == 1
    job_id = client.post("/v1/clips", json=body, headers=headers).json()["job_id"]
    assert worker.run_once(transcriber) == "SUCCEEDED"                                   # VISUAL_SEARCH off: no model, no signal
    assert "visual_action" not in client.get(f"/v1/jobs/{job_id}", headers=headers).json()["result"]["stages"]


def test_the_fit_script_measures_the_picture_signal_or_says_it_could_not(three_bursts):  # noqa: F811
    spec = importlib.util.spec_from_file_location("fit_signal_weights", SCRIPTS / "fit_signal_weights.py")
    fw = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fw)
    series, missing = fw.measure(three_bursts, embedder=Colours())
    assert "visual_action" in series and len(series["visual_action"]) >= 55 and "visual_action" not in missing

    class Broken:
        def embed_images(self, frames):
            raise RuntimeError("model failed to load")
        embed_text = embed_images
    series, missing = fw.measure(three_bursts, embedder=Broken())
    assert "visual_action" not in series and "visual_action" in missing and "audio" in series
