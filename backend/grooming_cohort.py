"""Which assigned documents the grooming scan flags for an entity (D-64). Pure functions."""

from __future__ import annotations

from bisect import bisect_left
from statistics import median

# Below this a "bottom N%" or a median of the cohort says nothing.
_MIN_COHORT = 10
# A clear outlier lies more than 3.5 robust standard deviations (1.4826 * MAD) under
# the median (Iglewicz & Hoaglin's modified z-score) ...
_OUTLIER_MADS = 3.5
_MAD_TO_SIGMA = 1.4826
# ... and at least this far in score points: in a very tight cohort the MAD is near 0.
_MIN_OUTLIER_GAP = 0.05


def compute_cohort_percentiles(scores: dict[int, float]) -> dict[int, float]:
    """Percentile rank per document (0 = weakest, 100 = best; equal scores share one).

    Returns {} for cohorts too small for a bottom-N% rule.
    """
    if len(scores) < _MIN_COHORT:
        return {}
    ordered = sorted(scores.values())
    return {d: 100.0 * bisect_left(ordered, s) / (len(ordered) - 1) for d, s in scores.items()}


def cohort_outliers(scores: dict[int, float]) -> set[int]:
    """Documents that score clearly below the rest of their cohort."""
    if len(scores) < _MIN_COHORT:
        return set()
    middle = median(scores.values())
    mad = median(abs(s - middle) for s in scores.values())
    gap = max(_OUTLIER_MADS * _MAD_TO_SIGMA * mad, _MIN_OUTLIER_GAP)
    return {d for d, s in scores.items() if middle - s > gap}


def cohort_mismatches(
    doc_scores: dict[int, float],
    assigned_doc_ids: set[int],
    *,
    rank_cohort: bool,
    remove_threshold: float,
    remove_percentile: int,
) -> list[tuple[int, float, float | None, str]]:
    """``(document_id, score, percentile, reason)`` of each assigned document that does not fit.

    A document without a score is unknown: not flagged and not part of the cohort.
    ``rank_cohort`` off (or ``remove_percentile`` 0) leaves the absolute threshold only.
    """
    scores = {d: doc_scores[d] for d in sorted(assigned_doc_ids) if d in doc_scores}
    percentiles = compute_cohort_percentiles(scores) if rank_cohort else {}
    outliers = cohort_outliers(scores) if percentiles and remove_percentile > 0 else set()

    mismatches: list[tuple[int, float, float | None, str]] = []
    for doc_id, score in scores.items():
        percentile = percentiles.get(doc_id)
        if score < remove_threshold:
            reason = "low_score"
        elif doc_id in outliers and percentile is not None and percentile <= remove_percentile:
            reason = "cohort_bottom"
        else:
            continue
        rounded = None if percentile is None else round(percentile, 1)
        mismatches.append((doc_id, score, rounded, reason))
    return mismatches
