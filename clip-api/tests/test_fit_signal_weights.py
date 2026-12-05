"""scripts/fit_signal_weights.py: each moment signal measured against the owner's labels, the weights fitted from
them, and the SIGNAL_WEIGHTS setting that applies a fit without a code change."""
import csv
import importlib.util
import json
import logging
import sys
from pathlib import Path

import numpy as np
import pytest

import app.pipeline as pipeline
from app import worker
from app.config import Settings, get_settings
from app.pipeline import WEIGHTS, PipelineError, PipelineOptions, Timer, run_pipeline
from app.pipeline.sound_events import EVENTS
from tests.test_api import upload
from tests.test_launch import three_bursts  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))


def load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ev, fw = load("eval_clips"), load("fit_signal_weights")
N = 3600        # one synthetic hour


def hms(t):
    return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}"


def spikes(at, n=N, width=45):
    """A series that is 1 for `width` seconds from each start in `at`, else 0."""
    out = np.zeros(n)
    for t in at:
        out[t:t + width] = 1.0
    return out


# One hour. The loud moments (what `audio` finds) are weak; the gunfire moments (what `gunshot` finds) are good.
LOUD = [300 + 300 * i for i in range(8)]          # 300, 600, ... 2400
SHOTS = [450 + 300 * i for i in range(8)]         # 450, 750, ... 2550


def sheet(path, held_out=("gta-rp-1",), vods=("gta-online-1", "gta-rp-1"), good=SHOTS, weak=LOUD):
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=ev.V2_FIELDS)
        w.writeheader()
        for vod in vods:
            held = "yes" if vod in held_out else "no"
            for i, t in enumerate(weak):
                w.writerow({"id": f"{vod}-w{i}", "vod": vod, "game": "gta", "start": hms(t), "end": hms(t + 45), "rating": 1,
                            "reason": "", "held_out": held, "source": "clutchclips:x"})
            for i, t in enumerate(good):
                w.writerow({"id": f"{vod}-g{i}", "vod": vod, "game": "gta", "start": hms(t), "end": hms(t + 45),
                            "rating": 3 if i % 2 else 2, "reason": "shootout" if i % 2 else "", "held_out": held, "source": "owner"})
    return path


def series_file(path, **series):
    np.savez_compressed(path, **series)
    return path


@pytest.fixture
def world(tmp_path):
    """A sheet with a tuning and a held-out video, and their measured series: audio marks the weak moments,
    gunshot the good ones, laughter nothing."""
    labels = sheet(tmp_path / "labels.csv")
    files = {vod: series_file(tmp_path / f"{vod}.npz", audio=spikes(LOUD), gunshot=spikes(SHOTS), laughter=np.zeros(N))
             for vod in ("gta-online-1", "gta-rp-1")}
    return labels, files, tmp_path


def run(labels, files, *extra):
    import io
    from contextlib import redirect_stdout
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = fw.main([str(labels), *[f"{vod}={path}" for vod, path in files.items()], *extra])
    return code, buf.getvalue()


def test_auc_and_window_mean():
    assert fw.auc([0.9, 0.8], [0.1, 0.2]) == 1.0 and fw.auc([0.1], [0.9]) == 0.0 and fw.auc([0.5], [0.5]) == 0.5
    assert fw.auc([], [0.1]) is None and fw.auc([0.1], []) is None
    vals = spikes([10], n=100, width=10)
    assert fw.window_mean(vals, 10, 20) == 1.0 and fw.window_mean(vals, 5, 15) == 0.5 and fw.window_mean(vals, 200, 210) == 0.0


def test_picks_are_the_pipelines_own_windows_for_the_weights():
    series = {"audio": spikes(LOUD), "gunshot": spikes(SHOTS)}
    by_audio = fw.picks(series, {"audio": 1.0, "gunshot": 0.0}, 45, 40)
    assert sorted(c["start"] for c in by_audio) == [float(t) for t in LOUD] and [c["rank"] for c in by_audio] == list(range(1, 9))
    by_shots = fw.picks(series, {"gunshot": 1.0}, 45, 40)
    assert sorted(c["start"] for c in by_shots) == [float(t) for t in SHOTS]
    assert fw.picks(series, {"audio": 0.0}, 45, 40) == [] and fw.picks({"audio": np.zeros(N)}, {"audio": 1.0}, 45, 40) == []


def test_the_report_measures_each_signal_and_the_fit_moves_weight_to_the_one_that_finds_good_moments(world):
    labels, files, tmp = world
    code, text = run(labels, files, "--json", "--min-rated", "10", "--out", str(tmp / "w.json"), "--runs", str(tmp / "runs"))
    assert code == 0
    out = json.loads(text)
    assert out["tuning_videos"] == ["gta-online-1"] and out["held_out_videos"] == ["gta-rp-1"] and out["rated"] == 16
    by = {s["signal"]: s for s in out["signals"]}
    assert by["gunshot"]["auc"] == 1.0 and by["audio"]["auc"] == 0.0 and by["laughter"]["auc"] == 0.5
    assert by["gunshot"]["alone"]["hits"] == 8 and by["audio"]["alone"]["hits"] == 0 and by["laughter"]["alone"]["n"] == 0
    assert by["gunshot"]["active_share"] == pytest.approx(8 * 45 / N, abs=0.001) and by["laughter"]["active_share"] == 0
    assert out["current"]["weights"] == {"audio": WEIGHTS["audio"], "gunshot": 0.0, "laughter": 0.0}
    assert (out["current"]["tuning"]["hits"], out["current"]["tuning"]["misses"]) == (0, 8)      # loudness alone: the weak ones
    fitted = out["fitted"]
    assert fitted["beats_current"] and fitted["tuning"]["hits"] == 8 and fitted["tuning"]["great_found"] == 4
    assert fitted["weights"]["gunshot"] > 0 and fitted["changed"]["gunshot"] == fitted["weights"]["gunshot"]
    assert "laughter" not in fitted["changed"]                              # a signal that finds nothing keeps its 0
    assert fitted["held_out"]["hits"] == 8 and out["current"]["held_out"]["hits"] == 0           # totals only, weights fixed
    assert json.loads((tmp / "w.json").read_text()) == fitted["changed"] and out["written"]
    picks = json.loads((tmp / "runs" / "gta-online-1.fitted.json").read_text())["clips"]
    assert {c["start_sec"] for c in picks} >= {float(t) for t in SHOTS}
    assert not (tmp / "runs" / "gta-rp-1.fitted.json").exists()             # the held-out video's picks are never listed
    assert ev.load_run(tmp / "runs" / "gta-online-1.fitted.json")[1]         # readable by eval_clips and label_moments


def test_the_held_out_video_never_moves_the_fit(world):
    labels, files, tmp = world
    # On the held-out video the roles are swapped: fitting on it would keep audio. The fit must not see that.
    files["gta-rp-1"] = series_file(tmp / "swapped.npz", audio=spikes(SHOTS), gunshot=spikes(LOUD), laughter=np.zeros(N))
    out = json.loads(run(labels, files, "--json", "--min-rated", "10")[1])
    assert out["fitted"]["weights"]["gunshot"] > 0 and out["fitted"]["tuning"]["hits"] == 8
    assert out["fitted"]["held_out"]["hits"] < out["current"]["held_out"]["hits"] == 8           # reported, not hidden
    assert "gta-rp-1" not in out["tuning_videos"]


def test_too_few_labels_reports_the_signals_and_fits_nothing(world):
    labels, files, tmp = world
    code, text = run(labels, files, "--min-rated", "30", "--out", str(tmp / "w.json"))
    assert code == 0 and "not fitted: 16 rated moments on the tuning videos, 30 are needed" in text
    assert "gunshot" in text and "AUC" in text and not (tmp / "w.json").exists()
    assert json.loads(run(labels, files, "--min-rated", "30", "--json")[1])["fitted"] is None


def test_a_fit_that_does_not_beat_the_current_weights_is_not_written(tmp_path):
    labels = sheet(tmp_path / "labels.csv", held_out=(), vods=("gta-online-1",), good=LOUD, weak=SHOTS)   # loud = good
    files = {"gta-online-1": series_file(tmp_path / "s.npz", audio=spikes(LOUD), gunshot=spikes(SHOTS))}
    code, text = run(labels, files, "--min-rated", "10", "--out", str(tmp_path / "w.json"))
    assert code == 0 and "does not beat the current weights" in text and not (tmp_path / "w.json").exists()


def test_a_bad_sheet_or_an_unknown_video_is_refused(world, capsys):
    labels, files, tmp = world
    bad = tmp / "bad.csv"
    bad.write_text("vod,game\nx,y\n")
    assert fw.main([str(bad), f"gta-online-1={files['gta-online-1']}"]) == 2
    with pytest.raises(SystemExit):
        fw.main([str(labels), f"nope={files['gta-online-1']}"])


# ---- the pipeline hands the series over ----------------------------------------------------------------------

def test_on_signals_gets_every_computed_series_once_before_anything_is_picked(three_bursts, tmp_path, monkeypatch):  # noqa: F811
    got, order = [], []
    real = pipeline.pick_windows
    monkeypatch.setattr(pipeline, "pick_windows", lambda *a, **k: (order.append("pick"), real(*a, **k))[1])
    plain = run_pipeline(three_bursts, PipelineOptions(max_clips=1, clip_length=10, tighten=False), tmp_path / "a")
    order.clear()
    clips = run_pipeline(three_bursts, PipelineOptions(max_clips=1, clip_length=10, tighten=False), tmp_path / "b",
                         on_signals=lambda series, base: (order.append("signals"), got.append((series, base)))[1])
    assert order[0] == "signals" and len(got) == 1
    series, base = got[0]
    assert base == 0 and set(series) == {"audio", "audio_flux", "audio_bursts"}                  # the signals with a weight
    assert all(isinstance(v, np.ndarray) and 0 <= v.min() and v.max() <= 1.5 and len(v) >= 55 for v in series.values())
    assert max(series["audio"][10:13]) > max(series["audio"][20:28])                              # the loud burst at 10-13 s
    assert [(c.start, c.end, c.score) for c in clips] == [(c.start, c.end, c.score) for c in plain]   # the result is the same


def test_measure_runs_no_transcription_and_no_render_and_names_what_is_missing(three_bursts, monkeypatch):  # noqa: F811
    monkeypatch.setattr(pipeline, "render_clip", lambda *a, **k: (_ for _ in ()).throw(AssertionError("rendered")))
    class NoModel:                                               # the CLIP model is never downloaded in a test
        def embed_images(self, frames):
            raise RuntimeError("no model")
        embed_text = embed_images
    series, missing = fw.measure(three_bursts, embedder=NoModel())
    assert {"audio", "audio_flux", "audio_bursts", "scene"} <= set(series)
    assert set(missing) >= set(EVENTS)                           # no TensorFlow here: not measured, and said so
    assert "chat_motion" not in missing                          # needs a chat region: never listed as a missing detector


def test_a_weighted_sound_event_without_its_detector_does_not_fail_the_job(video, tmp_path, monkeypatch, caplog):
    def gone(*a, **k):
        raise PipelineError("sound_events_unavailable", "no tensorflow")
    monkeypatch.setattr(pipeline, "score_sound_events", gone)
    timer = Timer()
    with caplog.at_level(logging.WARNING):
        clips = run_pipeline(video, PipelineOptions(max_clips=1, clip_length=10, tighten=False, weights={"gunshot": 1.0}),
                             tmp_path / "o", timer=timer)
    assert clips and "gunshot" not in clips[0].signals and timer.as_dict()["counts"]["sound_events_unavailable"] == 1
    assert "detector is unavailable" in caplog.text

    def broken(*a, **k):
        raise PipelineError("media_error", "Sound events need 16 kHz audio.")
    monkeypatch.setattr(pipeline, "score_sound_events", broken)
    with pytest.raises(PipelineError, match="16 kHz"):           # any other failure is still a failure
        run_pipeline(video, PipelineOptions(max_clips=1, clip_length=10, tighten=False, weights={"gunshot": 1.0}), tmp_path / "p")


# ---- SIGNAL_WEIGHTS ------------------------------------------------------------------------------------------

def test_the_setting_is_read_safely(caplog):
    assert Settings.model_fields["signal_weights"].default == "" and worker.signal_weights("") == {}
    assert worker.signal_weights('{"gunshot": 0.5, "audio": 1}') == {"gunshot": 0.5, "audio": 1.0}
    with caplog.at_level(logging.WARNING):
        assert worker.signal_weights('{"gunshot": 0.5, "nope": 1, "audio": 9, "scene": "x", "laughter": true}') == {"gunshot": 0.5}
        assert worker.signal_weights("not json") == {} and worker.signal_weights("[1]") == {}
    assert "SIGNAL_WEIGHTS" in caplog.text


def test_a_job_uses_the_servers_weights_and_a_templates_own_weights_still_win(client, user, video, transcriber, monkeypatch):
    headers, _ = user
    up = upload(client, headers, video)
    seen = []

    def spy(input_path, options, *args, **kw):
        seen.append(dict(options.weights or {}))
        return run_pipeline(input_path, options, *args, **kw)
    body = {"upload_id": up["upload_id"], "options": {"max_clips": 1, "clip_length": 10}}
    client.post("/v1/clips", json=body, headers=headers)
    assert worker.run_once(transcriber, pipeline=spy) == "SUCCEEDED" and seen[-1] == {}          # nothing set: the defaults
    monkeypatch.setattr(get_settings(), "signal_weights", '{"scene": 0.25, "audio": 0.9}')
    client.post("/v1/clips", json=body, headers=headers)
    assert worker.run_once(transcriber, pipeline=spy) == "SUCCEEDED" and seen[-1] == {"scene": 0.25, "audio": 0.9}
    from app.templates import TEMPLATES
    template = next(t for t, v in TEMPLATES.items() if "audio" in (v.get("weights") or {}))
    client.post("/v1/clips", json={"upload_id": up["upload_id"], "options": {"template": template, "max_clips": 1}}, headers=headers)
    assert worker.run_once(transcriber, pipeline=spy) == "SUCCEEDED"
    assert seen[-1]["audio"] == TEMPLATES[template]["weights"]["audio"] and seen[-1]["scene"] == 0.25
