#!/usr/bin/env python3
"""Measure each moment signal against the owner's labels, and fit the signal weights from them.

Usage: python scripts/fit_signal_weights.py <labels-v2.csv> <vod>=<video or series.npz> [...]
                                            [--k 20] [--min-rated 30] [--length 45] [--count 40]
                                            [--cache DIR] [--runs DIR] [--out weights.json] [--chat-region REGION]

<video> is the recording itself (kept outside the repo, see eval/README.md). The signals are measured on it once,
with no AI and no rendering, and kept in --cache as <vod>.npz, so a second fit takes seconds. A signal whose
detector is not installed on this machine (the sound events without TensorFlow, the picture signal without the
CLIP model) is listed as not measured.

What it prints, for the tuning videos pooled:
- per signal: how many seconds it is above zero, the chance that a good moment (rated 2 or 3) scores higher on it
  than a weak one (rated 1) ("AUC": 0.5 is a coin flip, 1.0 is perfect), and hits@k when moments are picked by that
  signal alone;
- the current weights (pipeline.WEIGHTS) against the fitted ones: hits, misses and unrated among the k best picks,
  and how many of the 3-rated moments some pick is on.

How the fit works: starting from the current weights, each signal's weight is tried at 0, 0.25, 0.5, 0.75 and 1
with the others fixed, the best one is kept, and this is repeated until nothing improves (at most three rounds).
The picks are the windows the pipeline itself nominates without a judge (windows.pick_windows over the weighted
sum), so the numbers are selection only: what the AI judge is offered, not what it keeps.

What it will not do:
- fit with fewer than --min-rated rated moments on the tuning videos: it reports the signals and stops;
- write weights that do not beat the current ones on the tuning videos. Unrated picks count as misses here, which
  favours the current weights (their picks are the ones that were rated), so a fit that wins has won uphill;
- fit on a held-out video, or list its picks: held-out videos get totals only, with the weights already fixed.

--runs DIR writes the fitted picks of each tuning video as a run file. Add them to the sheet and rate them blind
(`label_moments.py add ... --job DIR/<vod>.fitted.json`), then fit again: until the new picks are rated, a
difference between two weightings is partly a difference in what has been rated.

--out writes {"<signal>": weight} for the SIGNAL_WEIGHTS setting (only the signals that changed). The weights are
ranking weights for nominating moments, never a probability of views.
"""
import argparse
import json
import sys
import tempfile
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from eval_clips import GOOD, GREAT, counts, match, parse_v2, verdicts  # noqa: E402

GRID = (0.0, 0.25, 0.5, 0.75, 1.0)
ROUNDS = 3
MIN_RELATIVE_SCORE = 0.2       # as pipeline.MIN_RELATIVE_SCORE: windows far weaker than the best one are not picks
NOT_FITTED = ("chat_motion",)  # needs a chat region per video: measured when one is given, never refitted here


class Stop(Exception):
    """Raised from on_signals: the series are all this script needs from the pipeline."""


def screen(video: Path, embedder):
    """The provider run_pipeline calls for the visual_action signal: builds the video's CLIP index here (nothing is
    stored) and scores it. `embedder`: the CLIP model (visual.FastembedClip); a model that cannot load raises, and
    the pipeline then goes on without the signal, which is reported as not measured."""
    from app.pipeline.ff import probe
    from app.pipeline.visual import action_values, build_visual_index

    def provider():
        info = probe(video)
        emb, step = build_visual_index(video, info, embedder)
        return action_values(emb, step, embedder, int(info.duration) + 1)
    return provider


def measure(video: Path, chat_region: str = "none", embedder=None) -> tuple[dict[str, np.ndarray], list[str]]:
    """Every signal's per-second series for one recording (as the pipeline scales them: typical peaks about 1), and
    the signals that could not be measured here. Runs the pipeline up to the point where the signals exist: no
    transcription, no AI, no rendering."""
    from app.pipeline import WEIGHTS, PipelineError, PipelineOptions, run_pipeline   # heavy: only this step needs it
    got: dict[str, np.ndarray] = {}

    def keep(series, base):
        got.update({name: np.asarray(vals, dtype=float) for name, vals in series.items()})
        raise Stop

    # Every weight above zero, so every signal is computed: the values only switch signals on, the series are raw.
    every = {name: (w if w > 0 else 0.01) for name, w in WEIGHTS.items()}
    if embedder is None:
        from app.pipeline.visual import FastembedClip
        embedder = FastembedClip()                    # loads on first use; without the model the signal is skipped
    with tempfile.TemporaryDirectory() as tmp:
        try:
            run_pipeline(video, PipelineOptions(duration="0-90", weights=every, chat_region=chat_region), Path(tmp),
                         on_signals=keep, visual_action=screen(video, embedder))
        except Stop:
            pass
        except PipelineError as e:
            raise SystemExit(f"{video}: {e.code}: {e.message}") from None
    return got, sorted(name for name in WEIGHTS if name not in got and name not in NOT_FITTED)


def load_series(path: Path) -> dict[str, np.ndarray]:
    with np.load(path) as z:
        return {name: np.asarray(z[name], dtype=float) for name in z.files}


def window_mean(vals: np.ndarray, start: float, end: float) -> float:
    a, b = max(0, int(start)), min(len(vals), max(int(start) + 1, int(end)))
    return float(vals[a:b].mean()) if b > a else 0.0


def auc(good: list[float], weak: list[float]) -> float | None:
    """The chance that a good moment's value is above a weak one's (a tie counts half). None without both."""
    if not good or not weak:
        return None
    wins = sum(1.0 if g > w else 0.5 if g == w else 0.0 for g in good for w in weak)
    return round(wins / (len(good) * len(weak)), 3)


def picks(series: dict[str, np.ndarray], weights: dict[str, float], length: int, count: int) -> list[dict]:
    """The windows the pipeline nominates without a judge for these weights, best first, as clips."""
    from app.pipeline.windows import pick_windows
    live = [(name, vals) for name, vals in series.items() if weights.get(name, 0) > 0]
    if not live:
        return []
    n = max(len(vals) for _, vals in live)
    total = np.zeros(n)
    for name, vals in live:
        total[:len(vals)] += weights[name] * vals
    found = pick_windows(total, length, count, float(n))
    top = max((m for _s, _e, m in found), default=0.0)
    if top <= 0:
        return []
    return [{"start": s, "end": e, "score": m, "rank": i + 1}
            for i, (s, e, m) in enumerate(w for w in found if w[2] / top >= MIN_RELATIVE_SCORE)]


def tally(vods: dict[str, dict], weights: dict[str, float], k: int, length: int, count: int) -> dict:
    """Pooled over videos: the counts among each video's k best picks, and the 3-rated moments some pick is on."""
    out = {"k": k, "n": 0, "hits": 0, "misses": 0, "repeats": 0, "unrated": 0, "great": 0, "great_found": 0}
    for v in vods.values():
        clips = picks(v["series"], weights, length, count)
        c = counts([kind for kind, _m in verdicts(v["rows"], clips)], k)
        for key in ("n", "hits", "misses", "repeats", "unrated"):
            out[key] += c[key]
        great = [r for r in v["rows"] if r["label"] == GREAT]
        found = {id(m) for m in (match(clip, v["rows"]) for clip in clips) if m is not None and m["label"] == GREAT}
        out["great"] += len(great)
        out["great_found"] += len(found)
    return out


def better(a: dict, b: dict) -> bool:
    """Whether tally `a` beats `b`: more hits among the k best, then more 3s found, then fewer misses."""
    return (a["hits"], a["great_found"], -a["misses"]) > (b["hits"], b["great_found"], -b["misses"])


def fit(vods: dict[str, dict], start: dict[str, float], names: list[str], k: int, length: int, count: int) -> dict:
    """Coordinate search from `start` over GRID for each of `names`. Returns the best weights found (a copy of
    `start` when nothing beats it)."""
    best, best_t = dict(start), tally(vods, start, k, length, count)
    for _ in range(ROUNDS):
        moved = False
        for name in names:
            for w in GRID:
                if w == best.get(name, 0.0):
                    continue
                trial = {**best, name: w}
                t = tally(vods, trial, k, length, count)
                if better(t, best_t):
                    best, best_t, moved = trial, t, True
        if not moved:
            break
    return best


def signal_report(vods: dict[str, dict], names: list[str], k: int, length: int, count: int) -> list[dict]:
    rows = []
    for name in names:
        good, weak, seconds, active = [], [], 0, 0
        for v in vods.values():
            vals = v["series"].get(name)
            if vals is None:
                continue
            seconds += len(vals)
            active += int((vals > 0).sum())
            for r in v["rows"]:
                (good if r["label"] >= GOOD else weak).append(window_mean(vals, r["start"], r["end"]))
        alone = tally({vod: v for vod, v in vods.items() if name in v["series"]}, {name: 1.0}, k, length, count)
        rows.append({"signal": name, "active_share": round(active / seconds, 3) if seconds else None,
                     "good": len(good), "weak": len(weak), "auc": auc(good, weak), "alone": alone})
    return rows


def fmt_tally(t: dict) -> str:
    return (f"@{t['k']}: {t['n']} picks · hits {t['hits']} · misses {t['misses']} · repeats {t['repeats']} · "
            f"unrated {t['unrated']} · 3s found {t['great_found']} of {t['great']}")


def run_file(clips: list[dict], source: str) -> dict:
    return {"source": source, "clips": [{"rank": c["rank"], "start_sec": c["start"], "end_sec": c["end"],
                                         "score": round(c["score"], 4)} for c in clips]}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("labels", type=Path)
    ap.add_argument("videos", nargs="+", metavar="<vod>=<video or series.npz>")
    ap.add_argument("--k", type=int, default=20)
    ap.add_argument("--min-rated", type=int, default=30)
    ap.add_argument("--length", type=int, default=45, help="window length in seconds (the 0-90 bucket nominates at 45)")
    ap.add_argument("--count", type=int, default=40, help="windows nominated per video")
    ap.add_argument("--cache", type=Path)
    ap.add_argument("--runs", type=Path)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--chat-region", default="none")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    from app.pipeline import WEIGHTS
    rows, errors = parse_v2(args.labels)
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 2
    rated = [r for r in rows if r["label"] is not None]
    vods: dict[str, dict] = {}
    missing: dict[str, list[str]] = {}
    for item in args.videos:
        vod, _, path = item.partition("=")
        if not vod or not path:
            ap.error(f"{item!r}: expected <vod>=<video or series.npz>")
        if not any(r["vod"] == vod for r in rows):
            ap.error(f"{vod!r} is not a video of {args.labels}")
        src, cached = Path(path).expanduser(), (args.cache / f"{vod}.npz" if args.cache else None)
        if src.suffix == ".npz":
            series = load_series(src)
        elif cached is not None and cached.exists():
            series = load_series(cached)
        else:
            print(f"measuring {vod} ...", file=sys.stderr)
            series, missing[vod] = measure(src, args.chat_region)
            if cached is not None:
                cached.parent.mkdir(parents=True, exist_ok=True)
                np.savez_compressed(cached, **series)
        mine = [r for r in rated if r["vod"] == vod]
        vods[vod] = {"series": series, "rows": mine, "held_out": any(r["held_out"] for r in rows if r["vod"] == vod)}

    tuning = {vod: v for vod, v in vods.items() if not v["held_out"]}
    held = {vod: v for vod, v in vods.items() if v["held_out"]}
    measured = sorted({name for v in tuning.values() for name in v["series"]})
    n_rated = sum(len(v["rows"]) for v in tuning.values())
    current = {name: float(WEIGHTS.get(name, 0.0)) for name in measured}
    signals = signal_report(tuning, measured, args.k, args.length, args.count)
    now = tally(tuning, current, args.k, args.length, args.count)
    out = {"k": args.k, "tuning_videos": sorted(tuning), "held_out_videos": sorted(held), "rated": n_rated,
           "not_measured": missing, "signals": signals, "current": {"weights": current, "tuning": now},
           "fitted": None, "written": False}

    fitted = None
    if n_rated >= args.min_rated:
        fitted = fit(tuning, current, [n for n in measured if n not in NOT_FITTED], args.k, args.length, args.count)
        then = tally(tuning, fitted, args.k, args.length, args.count)
        changed = {name: w for name, w in fitted.items() if w != current[name]}
        out["fitted"] = {"weights": fitted, "changed": changed, "tuning": then, "beats_current": better(then, now)}
        if held:      # totals only, with the weights already fixed
            out["current"]["held_out"] = tally(held, current, args.k, args.length, args.count)
            out["fitted"]["held_out"] = tally(held, fitted, args.k, args.length, args.count)
        if better(then, now):
            if args.out:
                args.out.write_text(json.dumps(changed, indent=1, sort_keys=True) + "\n")
                out["written"] = True
            if args.runs:
                args.runs.mkdir(parents=True, exist_ok=True)
                for vod, v in tuning.items():
                    (args.runs / f"{vod}.fitted.json").write_text(json.dumps(run_file(
                        picks(v["series"], fitted, args.length, args.count), "selection only, fitted signal weights")))

    if args.json:
        print(json.dumps(out, indent=1))
        return 0
    print(f"tuning videos: {', '.join(sorted(tuning)) or 'none'} · rated moments: {n_rated}"
          + (f" · held out: {', '.join(sorted(held))}" if held else ""))
    for vod, names in missing.items():
        if names:
            print(f"not measured on {vod} (detector not installed, or no chat region): {', '.join(names)}")
    print("\nsignal            active   good  weak   AUC    alone")
    for s in signals:
        share = "-" if s["active_share"] is None else f"{100 * s['active_share']:.0f}%"
        print(f"{s['signal']:<17} {share:>6}  {s['good']:>5} {s['weak']:>5}  {'-' if s['auc'] is None else s['auc']:<6} "
              f"hits {s['alone']['hits']} of {s['alone']['n']}, unrated {s['alone']['unrated']}")
    print(f"\ncurrent weights: {fmt_tally(now)}")
    if fitted is None:
        print(f"not fitted: {n_rated} rated moments on the tuning videos, {args.min_rated} are needed. "
              "Rate more of the sheet (eval/README.md).")
        return 0
    f = out["fitted"]
    print(f"fitted weights:  {fmt_tally(f['tuning'])}")
    if held:
        print(f"held out, current: {fmt_tally(out['current']['held_out'])}")
        print(f"held out, fitted:  {fmt_tally(f['held_out'])}")
    if not f["beats_current"]:
        print("the fit does not beat the current weights on the tuning videos: nothing is written, keep the current ones.")
        return 0
    print("changed: " + json.dumps(f["changed"], sort_keys=True))
    print("unrated picks count as misses above. Rate the fitted picks (--runs, then label_moments.py add) and fit again "
          "before setting SIGNAL_WEIGHTS.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
