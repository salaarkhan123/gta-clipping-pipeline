"""The score a clip shows: the AI's own 0-100 rating of that clip, placed on a fixed 56 to 99 scale.

A pure function, no database and no web code (docs/CONTRACTS.md, "Displayed score"). Nothing here is stored: the
display score is worked out each time clips are read. The raw numbers are untouched.

The scale is fixed, the same for every job: shown = 56 + 0.43 x raw. The owner's rule (2026-12-05): no clip shows
55 or less. So a raw 0 shows 56, a raw 50 (an ordinary clip) shows 78, a raw 100 shows 99.

Until 2026-12 the numbers were stretched per job instead, so that every job's best clip showed 90 to 99 whatever
the AI had said: a job whose best moment the AI rated 43 showed 90. That is gone. A clip's number now depends only
on its own rating, so a weak job looks weaker than a strong one, and deleting a clip moves nothing.
"""
import math
from typing import Sequence

LOW, HIGH = 56, 99             # the range of a shown score: a raw 0 and a raw 100


def display_scores(raw: Sequence[int | float | None]) -> list[int | None]:
    """One job's raw AI scores in, the score each clip shows out, in the same order. None stays None.

    Each rated clip shows LOW + (HIGH - LOW) x raw / 100, rounded to a whole number (halves round up), with raw kept
    inside 0 to 100 first. A clip's number does not depend on the other clips of the job. A higher raw score never
    shows a lower number and equal raw scores show the same number; two raw scores a point or two apart can show
    the same number, because 101 raw values share 44 shown ones.
    """
    def one(s: int | float) -> int:
        r = min(100.0, max(0.0, float(s)))
        return int(math.floor(LOW + (HIGH - LOW) * r / 100.0 + 0.5))
    return [None if s is None else one(s) for s in raw]
