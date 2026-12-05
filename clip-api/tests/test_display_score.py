"""display_score: the AI's own rating of a clip on a fixed 56 to 99 scale (docs/CONTRACTS.md, "Displayed score"),
worked out when clips are read and returned next to the raw numbers, which stay as they are. No clip shows 55 or
less, and the number is not stretched per job."""
import random

import pytest

from app.db import new_session
from app.models import Clip, new_id, utcnow
from app.scoring import HIGH, LOW, display_scores
from tests.test_api import upload
from tests.test_projects import make_clips, new_user
from tests.test_score_display import rated


# ---- the formula ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("raw, shown", [
    ([], []),
    ([0], [56]), ([100], [99]), ([50], [78]),       # the ends of the scale, and an ordinary clip (56 + 0.43 x raw)
    ([70], [86]), ([20], [65]),                     # a clip shows the same number alone or among others
    ([43], [74]),                                   # the job whose best moment is weak: 74, not the 90 it used to show
    ([50, 50, 50], [78, 78, 78]),
    ([35, 20, 10], [71, 65, 60]),
    ([88, 80, 71, 64, 52, 40], [94, 90, 87, 84, 78, 73]),
    ([40, 88, 52, 80, 64, 71], [73, 94, 78, 90, 84, 87]),      # the answer follows the clip, not its position
    ([88, None, 40, None], [94, None, 73, None]),   # a clip the AI did not rate has none
    ([None, None], [None, None]), ([None, 72], [None, 87]),
    ([80, 80, 60], [90, 90, 82]),                   # ties stay ties
    ([71.5, 60.25], [87, 82]),                      # raw scores need not be whole numbers
    ([-5, 120], [56, 99]),                          # never outside the scale
])
def test_the_formula(raw, shown):
    assert display_scores(raw) == shown


def test_no_clip_shows_55_or_less_and_the_scale_is_fixed():
    assert (LOW, HIGH) == (56, 99)
    every = display_scores(list(range(101)))
    assert min(every) == 56 > 55 and max(every) == 99
    assert every == sorted(every)                                           # a higher raw score never shows a lower number
    assert all(b - a in (0, 1) for a, b in zip(every, every[1:]))           # no jumps: neighbours share a number or differ by 1


def test_any_set_of_scores_keeps_its_order_and_a_clip_does_not_depend_on_the_others():
    rng = random.Random(7)
    for _ in range(2000):
        raw = [rng.choice([None, rng.randint(0, 100), rng.randint(0, 100), round(rng.uniform(0, 100), 1)])
               for _ in range(rng.randint(1, 50))]
        shown = display_scores(raw)
        assert len(shown) == len(raw)
        assert all((s is None) == (d is None) for s, d in zip(raw, shown))                     # None stays None
        pairs = [(s, d) for s, d in zip(raw, shown) if s is not None]
        assert all(type(d) is int and 56 <= d <= 99 for _s, d in pairs)                        # above 55, at most 99
        assert all(display_scores([s]) == [d] for s, d in pairs)                               # the same alone as in a job
        by_raw = sorted(pairs, key=lambda p: p[0], reverse=True)
        assert [d for _s, d in by_raw] == sorted((d for _s, d in pairs), reverse=True)         # the raw order is a display order


def test_the_best_clip_of_a_weak_job_is_not_lifted_to_ninety():
    assert display_scores([43, 28, 37]) == [74, 68, 72]            # it used to show 90, 55 and 76
    assert display_scores([90, 28, 37]) == [95, 68, 72]            # the same weak clips next to a strong one: unchanged


# ---- the API -------------------------------------------------------------------------------------------------

RAW = ("score", "virality", "rank", "rank_of", "index", "tier", "title", "start_sec", "end_sec")


def add_clips(job_id, scores) -> dict:
    """Give a finished job extra stored clips: {name: (pipeline score, meta)} -> {name: clip id}."""
    ids = {}
    with new_session() as db:
        first = db.query(Clip).filter(Clip.job_id == job_id).first()
        for n, (name, (score, meta)) in enumerate(scores.items()):
            ids[name] = new_id("clip")
            db.add(Clip(id=ids[name], job_id=job_id, idx=10 + n, start_sec=1 + n, end_sec=2 + n, score=score, signals={},
                        features={}, video_key=first.video_key, meta=meta))
        db.commit()
    return ids


def views(client, headers, upload_id, job_id) -> dict:
    """Every place a clip is returned, as {place: {clip id: clip}}."""
    out = {"job": client.get(f"/v1/jobs/{job_id}", headers=headers).json()["clips"],
           "project": client.get(f"/v1/projects/{upload_id}", headers=headers).json()["clips"],
           "library": client.get("/v1/clips", headers=headers).json()["clips"]}
    return {place: {c["id"]: c for c in clips} for place, clips in out.items()}


def test_every_clip_response_carries_the_display_score_and_the_raw_numbers_stay(client, video, transcriber):
    headers = new_user(client)
    up = upload(client, headers, video)
    job_a = make_clips(client, headers, up["upload_id"], transcriber, n=1)
    job_b = make_clips(client, headers, up["upload_id"], transcriber, n=1)
    with new_session() as db:
        first = db.query(Clip).filter(Clip.job_id == job_a).one()
        first.score, first.meta, first_id = 0.5, rated(64), first.id
        other = db.query(Clip).filter(Clip.job_id == job_b).one()
        other.meta, other_id = rated(30), other.id
        db.commit()
    before = views(client, headers, up["upload_id"], job_a)                # two clips so far, one per run
    for place, clips in before.items():
        assert clips[first_id]["display_score"] == 84, place                # raw 64 on the fixed scale, alone in its run or not
    ids = add_clips(job_a, {"best": (0.9, rated(88)), "low": (0.2, rated(40)), "unrated": (0.1, None),
                            "loud": (0.3, {"virality": {"score": 99}, "source": "signals"})})
    want = {ids["best"]: 94, first_id: 84, ids["low"]: 73, ids["unrated"]: None, ids["loud"]: None}
    after = views(client, headers, up["upload_id"], job_a)
    for place, clips in after.items():
        assert {i: clips[i]["display_score"] for i in want} == want, place          # the same answer everywhere
        assert {i: clips[i]["virality"] and clips[i]["virality"]["score"] for i in want} == \
            {ids["best"]: 88, first_id: 64, ids["low"]: 40, ids["unrated"]: None, ids["loud"]: 99}, place     # raw: untouched
        assert [clips[i]["rank"] for i in (ids["best"], first_id, ids["loud"], ids["low"], ids["unrated"])] == [1, 2, 3, 4, 5]
        assert {clips[i]["tier"] for i in (ids["best"], first_id, ids["low"])} == {"top", "strong", "solid"}
        assert clips[ids["best"]]["score"] == 0.9 and clips[first_id]["score"] == 0.5
    for place in ("project", "library"):
        assert after[place][other_id]["display_score"] == 69, place          # the other run's clip: raw 30 on the same scale
        for key in RAW:                                                      # and nothing else about its clip moved
            assert after[place][other_id][key] == before[place][other_id][key], (place, key)
    for place in after:                                                      # its own raw numbers did not move either
        for key in set(RAW) - {"rank", "rank_of"}:
            assert after[place][first_id][key] == before[place][first_id][key], (place, key)
    assert all("display_score" in c for clips in after.values() for c in clips.values())
    assert all((c["display_score"] is None) == (c["virality_score"] is None)            # rated by the AI, or neither
               for clips in after.values() for c in clips.values())

    patched = client.patch(f"/v1/clips/{first_id}", json={"title": "mine"}, headers=headers).json()
    assert (patched["display_score"], patched["rank"], patched["title"], patched["virality"]["score"]) == (84, 2, "mine", 64)

    with new_session() as db:                                                # the best clip is deleted: the others do not move
        db.get(Clip, ids["best"]).deleted_at = utcnow()
        db.commit()
    for place, clips in views(client, headers, up["upload_id"], job_a).items():
        assert ids["best"] not in clips, place
        assert (clips[first_id]["display_score"], clips[ids["low"]]["display_score"]) == (84, 73), place
        assert clips[ids["unrated"]]["display_score"] is None, place


def test_a_job_the_ai_did_not_rate_has_no_display_scores(client, video, transcriber):
    headers = new_user(client)
    up = upload(client, headers, video)
    job_id = make_clips(client, headers, up["upload_id"], transcriber, n=1)      # no AI in this run
    for place, clips in views(client, headers, up["upload_id"], job_id).items():
        assert clips and all(c["display_score"] is None and c["tier"] is None for c in clips.values()), place
    queued = client.post("/v1/clips", json={"upload_id": up["upload_id"]}, headers=headers).json()
    assert "clips" not in queued                                                 # a job without clips: nothing to score
    assert client.get(f"/v1/jobs/{queued['job_id']}", headers=headers).json()["clips"] == []
    client.post(f"/v1/jobs/{queued['job_id']}/cancel", headers=headers)
