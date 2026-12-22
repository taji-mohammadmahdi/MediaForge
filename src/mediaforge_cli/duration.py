"""Provenance-aware duration references and comparison policy.

Duration validation needs to know *what kind of value* it is comparing against.
A duration reported by a website for a whole media item is an approximate,
item-level claim: it is often an integer number of seconds, it may describe a
different rendition than the one actually downloaded, and it can differ from
every stream the site serves. A duration that describes the exact rendition
being validated (a per-format or manifest duration) is an exact claim.

Comparing both kinds with the same symmetric absolute-difference rule rejects
valid media whenever the site's number is smaller than the media it serves.
This module separates the two: exact references keep symmetric validation,
while approximate references only fail when the media is *shorter* than the
claim by more than the tolerance, which is the direction that can indicate
missing content.

The module is dependency-free so it can be imported by validation, downloader,
and CLI code without cycles.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum

__all__ = [
    "DEFAULT_DURATION_TOLERANCE",
    "DurationCheck",
    "DurationExactness",
    "DurationOutcome",
    "DurationReference",
    "DurationSource",
    "compare_durations",
]

DEFAULT_DURATION_TOLERANCE = 1.0
"""Default duration tolerance in seconds for output validation."""

_COMPARISON_EPSILON = 1e-9


class DurationSource(str, Enum):
    """Where an expected duration came from.

    Attributes:
        FORMAT: Duration reported for the selected format itself.
        WEBPAGE: Duration reported for the whole media item by the site or
            extractor, independent of the selected format.
        CONTAINER: Duration measured from the validated file's own container.
        CALLER: Duration supplied directly by the caller as a number, with no
            further provenance.
    """

    FORMAT = "format"
    WEBPAGE = "webpage"
    CONTAINER = "container"
    CALLER = "caller"


class DurationExactness(str, Enum):
    """How precisely a reference describes the media being validated.

    Attributes:
        EXACT: The reference describes this rendition, so both short and long
            deviations are suspicious.
        APPROXIMATE: The reference is an item-level claim that may round,
            drift, or describe a different rendition, so only a shortfall
            beyond the tolerance is treated as a failure.
    """

    EXACT = "exact"
    APPROXIMATE = "approximate"


class DurationOutcome(str, Enum):
    """Result of comparing a media duration against a reference.

    Attributes:
        MATCH: The duration agrees with the reference within tolerance.
        ACCEPTED_METADATA_DRIFT: The media is longer than an approximate
            reference by more than the tolerance. Accepted because a surplus
            cannot indicate missing content, but recorded so the drift is
            visible.
        MISMATCH: The duration disagrees in a way that indicates missing or
            unexpected content.
        UNVERIFIABLE: The media duration could not be determined, so
            duration-based completeness cannot be established.
    """

    MATCH = "match"
    ACCEPTED_METADATA_DRIFT = "accepted_metadata_drift"
    MISMATCH = "mismatch"
    UNVERIFIABLE = "unverifiable"


@dataclass(frozen=True, slots=True)
class DurationReference:
    """An expected media duration together with its provenance.

    Attributes:
        seconds: Expected duration in seconds; a positive finite number.
        source: Where the value came from.
        exactness: Whether the value describes the validated rendition itself
            or the media item as a whole.
    """

    seconds: float
    source: DurationSource = DurationSource.CALLER
    exactness: DurationExactness = DurationExactness.EXACT

    def __post_init__(self) -> None:
        seconds = self.seconds
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
            raise TypeError("duration reference seconds must be a positive number")
        try:
            value = float(seconds)
        except OverflowError:
            raise ValueError(
                "duration reference seconds must be a positive finite number"
            ) from None
        if not math.isfinite(value) or value <= 0:
            raise ValueError("duration reference seconds must be a positive finite number")
        object.__setattr__(self, "seconds", value)
        object.__setattr__(self, "source", DurationSource(self.source))
        object.__setattr__(self, "exactness", DurationExactness(self.exactness))

    @property
    def is_approximate(self) -> bool:
        """Whether the reference is an approximate, item-level duration."""
        return self.exactness is DurationExactness.APPROXIMATE


@dataclass(frozen=True, slots=True)
class DurationCheck:
    """Outcome of comparing a media duration against a duration reference.

    Attributes:
        expected: Reference duration in seconds.
        actual: Measured media duration in seconds, or ``None`` when it could
            not be determined.
        source: Provenance of the reference duration.
        exactness: How precisely the reference describes the media.
        difference: Signed difference ``actual - expected`` in seconds, or
            ``None`` when no actual duration is available. A positive value
            means the media is longer than the reference.
        tolerance: Tolerance actually applied, including any frame-aware
            widening.
        outcome: Classification of the comparison.
    """

    expected: float
    actual: float | None
    source: DurationSource
    exactness: DurationExactness
    difference: float | None
    tolerance: float
    outcome: DurationOutcome

    @property
    def accepted(self) -> bool:
        """Whether the outcome permits publication."""
        return self.outcome in (
            DurationOutcome.MATCH,
            DurationOutcome.ACCEPTED_METADATA_DRIFT,
        )

    @property
    def drifted(self) -> bool:
        """Whether the media was accepted despite a metadata difference."""
        return self.outcome is DurationOutcome.ACCEPTED_METADATA_DRIFT


def _effective_tolerance(tolerance: float, frame_interval: float | None) -> float:
    """Widen a tolerance so it can never fall below two frame intervals."""
    effective = tolerance
    if frame_interval is not None and frame_interval > 0:
        effective = max(effective, 2 * frame_interval)
    return effective


def compare_durations(
    reference: DurationReference,
    actual: float | None,
    *,
    tolerance: float = DEFAULT_DURATION_TOLERANCE,
    frame_interval: float | None = None,
) -> DurationCheck:
    """Compare a measured duration against a reference with its provenance.

    Exact references are validated symmetrically: a media duration that is
    materially shorter or materially longer than the reference is a mismatch.
    Approximate references are validated directionally: only a shortfall
    beyond the tolerance is a mismatch, because a site-level claim that is
    smaller than the media it serves cannot mean the media lost content,
    while a media file shorter than the claim can.

    Args:
        reference: Expected duration and its provenance.
        actual: Measured media duration in seconds, or ``None`` when unknown.
        tolerance: Configured tolerance in seconds. Zero is allowed.
        frame_interval: Optional duration of one video frame in seconds, used
            to widen the tolerance to at least two frames.

    Returns:
        A :class:`DurationCheck` describing the comparison.

    Raises:
        TypeError: If an argument has an invalid type.
        ValueError: If ``tolerance`` is negative or non-finite, or
            ``frame_interval`` is not a positive finite number.
    """
    if not isinstance(reference, DurationReference):
        raise TypeError("duration reference must be a DurationReference instance")
    if isinstance(tolerance, bool) or not isinstance(tolerance, (int, float)):
        raise TypeError("duration tolerance must be a non-negative number")
    try:
        configured = float(tolerance)
    except OverflowError:
        raise ValueError("duration tolerance must be a non-negative finite number") from None
    if not math.isfinite(configured) or configured < 0:
        raise ValueError("duration tolerance must be a non-negative finite number")
    if frame_interval is not None:
        if isinstance(frame_interval, bool) or not isinstance(frame_interval, (int, float)):
            raise TypeError("frame_interval must be a positive number or None")
        if not math.isfinite(float(frame_interval)) or frame_interval <= 0:
            raise ValueError("frame_interval must be a positive finite number or None")

    effective = _effective_tolerance(configured, frame_interval)

    if actual is None:
        return DurationCheck(
            expected=reference.seconds,
            actual=None,
            source=reference.source,
            exactness=reference.exactness,
            difference=None,
            tolerance=effective,
            outcome=DurationOutcome.UNVERIFIABLE,
        )

    if isinstance(actual, bool) or not isinstance(actual, (int, float)):
        raise TypeError("actual duration must be a positive number or None")
    measured = float(actual)
    if not math.isfinite(measured) or measured <= 0:
        raise ValueError("actual duration must be a positive finite number or None")

    difference = measured - reference.seconds
    within = abs(difference) <= effective + _COMPARISON_EPSILON

    if reference.is_approximate:
        if difference < 0 and not within:
            outcome = DurationOutcome.MISMATCH
        elif within:
            outcome = DurationOutcome.MATCH
        else:
            outcome = DurationOutcome.ACCEPTED_METADATA_DRIFT
    else:
        outcome = DurationOutcome.MATCH if within else DurationOutcome.MISMATCH

    return DurationCheck(
        expected=reference.seconds,
        actual=measured,
        source=reference.source,
        exactness=reference.exactness,
        difference=difference,
        tolerance=effective,
        outcome=outcome,
    )
