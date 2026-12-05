"""The score a clip shows: the AI's own 0-100 rating of that clip, as a whole number.

A pure function, no database and no web code (docs/CONTRACTS.md, "Displayed score"). Nothing here is stored: the
display score is worked out each time clips are read. The raw numbers are untouched.

Until 2026-12 this stretched every job's ratings so that its best clip always showed 90 to 99 and no clip showed
under 55, whatever the AI had said: a job whose best moment the AI rated 43 showed 90. That hid weak results from
the user and from us. A clip now shows what the AI rated it. A different scale may come back only as a calibration
measured against the owner's labels (eval/), never as a stretch per job.
"""
import math
from typing import Sequence

LOW, HIGH = 0, 100             # the range of a shown score, as of the AI's rating


def display_scores(raw: Sequence[int | float | None]) -> list[int | None]:
    """One job's raw AI scores in, the score each clip shows out, in the same order. None stays None.

    Each rated clip shows its own raw score, rounded to a whole number (halves round up) and kept inside 0 to 100.
    A clip's number does not depend on the other clips of the job, so deleting a clip changes nothing for the rest,
    a higher raw score never shows a lower number, and equal raw scores show the same number.
    """
    return [None if s is None else int(min(HIGH, max(LOW, math.floor(float(s) + 0.5)))) for s in raw]
