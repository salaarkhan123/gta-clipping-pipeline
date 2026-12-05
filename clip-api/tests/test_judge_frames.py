"""The AI judge is shown several frames of each candidate, in time order, instead of one (JUDGE_FRAMES)."""
import base64
import json
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from app import ai as ai_module
from app import worker
from app.ai import ClaudeAI
from app.config import Settings, get_settings
from app.pipeline import JUDGE_FRAMES, PipelineOptions, Timer, run_pipeline
from tests.test_api import upload
from tests.test_launch import FakeAI, three_bursts  # noqa: F401
from tests.test_punchier_clips import Talker

JPEG_MAGIC = b"\xff\xd8"


def _judge(seen):
    def judge(text, frame, ctx):
        frames = ctx.get("frames")
        seen.append({"frame": frame, "frames": frames, "window": ctx.get("window"),
                     # the files exist while the judge runs: read them now, they are deleted afterwards
                     "bytes": [Path(p).read_bytes()[:2] for _, p in frames or []]})
        return {"title": "t", "virality": {"score": 80}}
    return judge


def test_the_judge_is_shown_three_frames_in_time_order_with_their_time_marks(three_bursts, tmp_path):  # noqa: F811
    seen, timer = [], Timer()
    assert PipelineOptions().judge_frames == JUDGE_FRAMES == 3
    run_pipeline(three_bursts, PipelineOptions(max_clips=1, clip_length=12, tighten=False), tmp_path / "o",
                 transcriber=Talker(), judge=_judge(seen), timer=timer)
    assert seen
    for call in seen:
        marks = [m for m, _ in call["frames"]]
        a, b = call["window"]
        assert len(marks) == 3 and marks == sorted(marks) and a < marks[0] and marks[-1] < b      # inside the moment
        assert marks[1] == pytest.approx((a + b) / 2, abs=0.2)                                    # the middle one...
        assert call["frames"][1][1] == call["frame"] and call["frame"].name.startswith("cand")   # ...is the frame argument
        assert marks[1] - marks[0] == pytest.approx((b - a) / 3, abs=0.2)                         # evenly spread
        assert call["bytes"] == [JPEG_MAGIC] * 3
    counts = timer.as_dict()["counts"]
    assert counts["judge_frames"] == 3 * counts["judged"]
    assert not list((tmp_path / "o").glob("cand*.jpg"))                                           # all cleaned up


def test_one_frame_is_exactly_what_the_judge_got_before(three_bursts, tmp_path):  # noqa: F811
    seen, timer = [], Timer()
    run_pipeline(three_bursts, PipelineOptions(max_clips=1, clip_length=12, tighten=False, judge_frames=1), tmp_path / "o",
                 transcriber=Talker(), judge=_judge(seen), timer=timer)
    assert seen and all(c["frames"] is None and c["frame"] is not None for c in seen)             # no `frames` in the context
    assert timer.as_dict()["counts"]["judge_frames"] == timer.as_dict()["counts"]["judged"]
    odd = []
    run_pipeline(three_bursts, PipelineOptions(max_clips=1, clip_length=12, tighten=False, judge_frames=4), tmp_path / "p",
                 transcriber=Talker(), judge=_judge(odd))
    assert odd and all(c["frames"] is None for c in odd)                                          # not 1, 3 or 5: one frame


def test_five_frames_are_five_frames(three_bursts, tmp_path):  # noqa: F811
    seen = []
    run_pipeline(three_bursts, PipelineOptions(max_clips=1, clip_length=12, tighten=False, judge_frames=5), tmp_path / "o",
                 transcriber=Talker(), judge=_judge(seen))
    assert seen and all(len(c["frames"]) == 5 and c["frames"][2][1] == c["frame"] for c in seen)


def _ai(seen):
    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"stop_reason": "tool_use", "content": [{"type": "tool_use", "input": {
            "titles": ["a", "b", "c"], "hook": "h", "hashtags": ["gta6"], "reason": "r", "kind": "clutch",
            "virality": {"hook": 60, "payoff": 60, "clarity": 60, "emotion": 60, "pacing": 60}}}]})
    return ClaudeAI("sk-test", "model-x", httpx.Client(transport=httpx.MockTransport(handler)))


def _jpegs(tmp_path, n):
    out = []
    for k in range(n):
        p = tmp_path / f"f{k}.jpg"
        p.write_bytes(JPEG_MAGIC + bytes([k]) * 8)
        out.append(p)
    return out


def test_the_request_labels_each_frame_with_its_mark_and_adds_the_frames_rule(tmp_path):
    seen, (a, b, c) = {}, _jpegs(tmp_path, 3)
    meta = _ai(seen).clip_meta("no way", {"length": 30, "signals": {"audio": 1.0}, "frames": [(20.0, c), (4.5, a), (12.0, b)]}, b)
    assert meta["virality"]["score"] == 60
    content = seen["body"]["messages"][0]["content"]
    assert [x["type"] for x in content] == ["text", "image", "text", "image", "text", "image", "text"]
    assert [x["text"] for x in content[0:6:2]] == ["Frame at [4.5]:", "Frame at [12.0]:", "Frame at [20.0]:"]      # time order
    assert [base64.b64decode(x["source"]["data"]) for x in content[1:6:2]] == [p.read_bytes() for p in (a, b, c)]
    assert "no way" in content[-1]["text"] and seen["body"]["system"].endswith(ai_module.FRAMES_RULE)
    assert "FRAMES." in ai_module.FRAMES_RULE and ai_module.FRAMES_RULE not in ai_module.SYSTEM


def test_one_frame_or_none_sends_the_request_it_always_sent(tmp_path):
    seen, (a, b) = {}, _jpegs(tmp_path, 2)
    for context in ({}, {"frames": [(4.5, a)]}, {"frames": [(4.5, tmp_path / "gone.jpg"), (9.0, a)]}, {"frames": "junk"},
                    {"frames": [("x", a), (1.0,)]}):
        _ai(seen).clip_meta("no way", {"length": 30, **context}, b)
        content = seen["body"]["messages"][0]["content"]
        assert [x["type"] for x in content] == ["image", "text"]                                  # the single middle frame
        assert base64.b64decode(content[0]["source"]["data"]) == b.read_bytes()
        assert seen["body"]["system"] == ai_module.SYSTEM
    many = [(float(k), p) for k, p in enumerate(_jpegs(tmp_path, 8))]
    _ai(seen).clip_meta("x", {"frames": many}, None)
    assert sum(1 for x in seen["body"]["messages"][0]["content"] if x["type"] == "image") == ai_module.MAX_FRAMES


def test_the_setting_is_1_3_or_5_and_reaches_a_job(client, user, video, monkeypatch):
    assert Settings.model_fields["judge_frames"].default == 3 and Settings(judge_frames="5").judge_frames == 5
    for bad in (0, 2, 4, 7):
        with pytest.raises(ValidationError, match="JUDGE_FRAMES must be 1, 3 or 5"):
            Settings(judge_frames=bad)
    headers, _ = user
    up = upload(client, headers, video)
    for setting, expected in ((3, 3), (1, None)):
        monkeypatch.setattr(get_settings(), "judge_frames", setting)
        client.post("/v1/clips", json={"upload_id": up["upload_id"], "options": {"max_clips": 1, "clip_length": 10}},
                    headers=headers)
        ai = FakeAI()
        assert worker.run_once(Talker(), ai=ai) == "SUCCEEDED"
        got = ai.calls[0][1].get("frames")
        assert (len(got) if got else None) == expected and ai.calls[0][2] is not None
