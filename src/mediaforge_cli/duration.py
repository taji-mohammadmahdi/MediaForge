"""Provenance-aware duration references and comparison policy.

Duration validation needs to know *what kind of value* it is comparing against.
A duration reported by a website for a whole media item is an approximate,
item-level claim: it is often an integer number of seconds, it may describe a
different rendition than the one actually downloaded, and it can differ from
every stream the site serves. A duration that describes the exact rendition
being validated (a caller-supplied exact or container reference) is an exact
claim.

MediaForge follows a download-first policy: a duration discrepancy alone is
never proof of corruption. Approximate references therefore never fail a
download by default, in either direction. Differences within tolerance are
ordinary matches, other differences are accepted metadata drift, and extreme
absolute differences are accepted with a prominent suspicious-drift warning.
Callers can opt into strict symmetric approximate validation with
``strict_duration_drift=True``, which also rejects a duration that cannot
be determined as unverifiable. Exact references retain their documented
symmetric strict comparison.

The module is dependency-free so it can be imported by validation, downloader,
and CLI code without cycles.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum

__all__ = [
    "DEFAULT_DURATION_TOLERANCE",
    "DEFAULT_METADATA_DRIFT_LIMIT",
    "DurationCheck",
    "DurationExactness",
    "DurationOutcome",
    "DurationReference",
    "DurationSource",
    "ContainerTimelineCheck",
    "ContainerTimelineOutcome",
    "StreamDurationCheck",
    "StreamDurationOutcome",
    "compare_durations",
]

DEFAULT_DURATION_TOLERANCE = 1.0
"""Default duration tolerance in seconds for output validation."""

DEFAULT_METADATA_DRIFT_LIMIT = 30.0
"""Default absolute difference limit in seconds for approximate references.

This is a policy threshold, not a multiplier and not a measured property of any
site: it separates ordinary metadata drift (accepted and recorded as
``ACCEPTED_METADATA_DRIFT``) from an unexplained extreme difference (accepted
and flagged as ``SUSPICIOUS_METADATA_DRIFT``). It applies to both shorter and
longer media by absolute magnitude and is configurable by callers. The limit
is absolute because observed site drift is an absolute error (integer seconds
plus a small fixed offset), not a proportion of the media duration. It affects
diagnostic severity only, never default success or publication.
"""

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
            drift, or describe a different rendition. Differences beyond the
            tolerance are accepted and reported by default in either
            direction; strict symmetric failure requires explicit opt-in.
    """

    EXACT = "exact"
    APPROXIMATE = "approximate"


class DurationOutcome(str, Enum):
    """Result of comparing a media duration against a reference.

    Attributes:
        MATCH: The duration agrees with the reference within tolerance.
        ACCEPTED_METADATA_DRIFT: The media duration differs from an
            approximate reference beyond the tolerance in either direction
            but within the configured absolute metadata drift limit. Accepted
            and reported because an approximate metadata discrepancy alone is
            not proof of corruption.
        SUSPICIOUS_METADATA_DRIFT: The absolute difference from an
            approximate reference exceeds the configured metadata drift
            limit. Accepted with a prominent warning because the available
            metadata cannot distinguish a wrong asset from a legitimately
            different rendition, but the discrepancy is too large to treat as
            ordinary drift.
        MISMATCH: The duration disagrees in a way that requires failure under
            an explicit exact reference or strict duration-drift mode.
        UNVERIFIABLE: The media duration could not be determined. Accepted
            as an uncertainty diagnostic by default; strict duration mode may
            reject it as unverifiable.
    """

    MATCH = "match"
    ACCEPTED_METADATA_DRIFT = "accepted_metadata_drift"
    SUSPICIOUS_METADATA_DRIFT = "suspicious_metadata_drift"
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
        drift_limit: Approximate-reference absolute drift limit that was
            applied, or ``None`` for an exact reference. An absolute
            difference above this limit is classified as
            :attr:`DurationOutcome.SUSPICIOUS_METADATA_DRIFT`.
    """

    expected: float
    actual: float | None
    source: DurationSource
    exactness: DurationExactness
    difference: float | None
    tolerance: float
    outcome: DurationOutcome
    drift_limit: float | None = None

    def __post_init__(self) -> None:
        if self.drift_limit is not None:
            value = self.drift_limit
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError("duration drift limit must be a non-negative number or None")
            try:
                number = float(value)
            except OverflowError:
                raise ValueError(
                    "duration drift limit must be a non-negative finite number"
                ) from None
            if not math.isfinite(number) or number < 0:
                raise ValueError("duration drift limit must be a non-negative finite number")
            object.__setattr__(self, "drift_limit", number)

    @property
    def accepted(self) -> bool:
        """Whether the outcome permits publication under the default policy."""
        return self.outcome in (
            DurationOutcome.MATCH,
            DurationOutcome.ACCEPTED_METADATA_DRIFT,
            DurationOutcome.SUSPICIOUS_METADATA_DRIFT,
            DurationOutcome.UNVERIFIABLE,
        )

    @property
    def drifted(self) -> bool:
        """Whether the media was accepted despite a metadata difference."""
        return self.outcome in (
            DurationOutcome.ACCEPTED_METADATA_DRIFT,
            DurationOutcome.SUSPICIOUS_METADATA_DRIFT,
        )

    @property
    def suspicious(self) -> bool:
        """Whether an approximate reference showed an extreme difference."""
        return self.outcome is DurationOutcome.SUSPICIOUS_METADATA_DRIFT

    @property
    def unverifiable(self) -> bool:
        """Whether the measured duration was unavailable."""
        return self.outcome is DurationOutcome.UNVERIFIABLE


class StreamDurationOutcome(str, Enum):
    """Result of comparing a media file's video and audio durations.

    Attributes:
        MATCH: The video and selected audio durations agree within the
            configured stream-duration tolerance.
        DIFFERENT: The video and selected audio durations differ beyond the
            tolerance. This is a diagnostic, not by itself proof of
            corruption: legitimate audio tails, commentary tracks, and
            intentionally merged sources can differ.
        UNVERIFIABLE: Both video and audio streams exist, but FFprobe did not
            report enough per-stream duration evidence to perform the
            comparison (for example Matroska/WebM outputs). Accepted as a
            diagnostic by default; strict stream validation rejects it as
            unverifiable rather than silently treating it as a match.
    """

    MATCH = "match"
    DIFFERENT = "different"
    UNVERIFIABLE = "unverifiable"


@dataclass(frozen=True, slots=True)
class StreamDurationCheck:
    """Diagnostic comparison of a media file's video and audio durations.

    The video stream is compared with the longest available audio stream, so
    a short leading commentary track does not stand in for the main audio.
    This check is separate from container/stream timeline reconciliation and
    from any external duration reference.

    Attributes:
        video_duration: Duration of the primary video stream in seconds, or
            ``None`` when FFprobe did not report it.
        audio_duration: Duration of the longest audio stream in seconds, or
            ``None`` when no audio duration was reported.
        audio_stream_count: Total number of audio streams in the file.
        difference: Absolute difference between the two durations in seconds,
            or ``None`` when the comparison could not be performed.
        tolerance: Stream-duration tolerance applied.
        outcome: Classification of the comparison.
        audio_durations: All reported audio stream durations in stream
            order. Empty for checks constructed directly without this
            optional field; populated by validation so a short secondary or
            commentary track is not hidden behind the longest track.
    """

    video_duration: float | None
    audio_duration: float | None
    audio_stream_count: int
    difference: float | None
    tolerance: float
    outcome: StreamDurationOutcome
    audio_durations: tuple[float, ...] = ()

    def __post_init__(self) -> None:
        outcome = StreamDurationOutcome(self.outcome)
        for name in ("video_duration", "audio_duration"):
            value = getattr(self, name)
            if value is None:
                if outcome is not StreamDurationOutcome.UNVERIFIABLE:
                    raise TypeError(f"{name} must be a positive number")
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError(f"{name} must be a positive number")
            if not math.isfinite(float(value)) or value <= 0:
                raise ValueError(f"{name} must be a positive finite number")
        if isinstance(self.audio_stream_count, bool) or not isinstance(
            self.audio_stream_count, int
        ):
            raise TypeError("audio_stream_count must be a positive integer")
        if self.audio_stream_count <= 0:
            raise ValueError("audio_stream_count must be a positive integer")
        if self.difference is None:
            if outcome is not StreamDurationOutcome.UNVERIFIABLE:
                raise TypeError("difference must be a non-negative number")
        else:
            if isinstance(self.difference, bool) or not isinstance(self.difference, (int, float)):
                raise TypeError("difference must be a non-negative number")
            if not math.isfinite(float(self.difference)) or self.difference < 0:
                raise ValueError("difference must be a non-negative finite number")
        if isinstance(self.tolerance, bool) or not isinstance(self.tolerance, (int, float)):
            raise TypeError("tolerance must be a non-negative number")
        if not math.isfinite(float(self.tolerance)) or self.tolerance < 0:
            raise ValueError("tolerance must be a non-negative finite number")
        if not isinstance(self.audio_durations, tuple):
            raise TypeError("audio_durations must be a tuple of durations")
        for duration in self.audio_durations:
            if isinstance(duration, bool) or not isinstance(duration, (int, float)):
                raise TypeError("audio_durations must contain positive numbers")
            if not math.isfinite(float(duration)) or duration <= 0:
                raise ValueError("audio_durations must contain positive finite numbers")
        object.__setattr__(self, "outcome", outcome)

    @property
    def differs(self) -> bool:
        """Whether the video and audio durations differ beyond tolerance."""
        return self.outcome is StreamDurationOutcome.DIFFERENT

    @property
    def unverifiable(self) -> bool:
        """Whether stream-duration evidence was unavailable."""
        return self.outcome is StreamDurationOutcome.UNVERIFIABLE

    @property
    def audio_duration_min(self) -> float | None:
        """Shortest reported audio duration, if track durations are stored."""
        return min(self.audio_durations) if self.audio_durations else None

    @property
    def audio_duration_max(self) -> float | None:
        """Longest reported audio duration, if track durations are stored."""
        return max(self.audio_durations) if self.audio_durations else None


class ContainerTimelineOutcome(str, Enum):
    """Result of comparing container duration with the stream timeline.

    Attributes:
        MATCH: The container duration and the playable stream span agree
            within the timeline tolerance.
        DIFFERENT: They differ beyond the tolerance. This is a diagnostic of
            duration/timestamp representation, not by itself proof of
            corruption.
    """

    MATCH = "match"
    DIFFERENT = "different"


@dataclass(frozen=True, slots=True)
class ContainerTimelineCheck:
    """Diagnostic comparison of container duration and stream timeline span.

    This is a duration-representation diagnostic, separate from audio/video
    duration agreement and from external duration references. It is recorded
    by default and does not reject usable media merely because the container
    and stream timestamps represent the duration differently.

    Attributes:
        container_duration: Container duration reported by FFprobe in seconds.
        timeline_span: Playable span implied by stream start times and
            durations, in seconds.
        difference: Signed difference ``container_duration - timeline_span``.
        tolerance: Timeline tolerance applied.
        outcome: Classification of the comparison.
    """

    container_duration: float
    timeline_span: float
    difference: float
    tolerance: float
    outcome: ContainerTimelineOutcome

    def __post_init__(self) -> None:
        for name in ("container_duration", "timeline_span"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError(f"{name} must be a positive number")
            if not math.isfinite(float(value)) or value <= 0:
                raise ValueError(f"{name} must be a positive finite number")
        if isinstance(self.difference, bool) or not isinstance(self.difference, (int, float)):
            raise TypeError("difference must be a finite number")
        if not math.isfinite(float(self.difference)):
            raise ValueError("difference must be a finite number")
        if isinstance(self.tolerance, bool) or not isinstance(self.tolerance, (int, float)):
            raise TypeError("tolerance must be a non-negative number")
        if not math.isfinite(float(self.tolerance)) or self.tolerance < 0:
            raise ValueError("tolerance must be a non-negative finite number")
        object.__setattr__(self, "outcome", ContainerTimelineOutcome(self.outcome))

    @property
    def differs(self) -> bool:
        """Whether container duration and stream span differ beyond tolerance."""
        return self.outcome is ContainerTimelineOutcome.DIFFERENT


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
    metadata_drift_limit: float = DEFAULT_METADATA_DRIFT_LIMIT,
    strict_duration_drift: bool = False,
) -> DurationCheck:
    """Compare a measured duration against a reference with its provenance.

    Exact references are validated symmetrically: a media duration that is
    materially shorter or materially longer than the reference is a mismatch.
    Approximate references are non-fatal by default in both directions: a
    difference within tolerance is an ordinary match, a larger difference is
    accepted metadata drift, and an absolute difference beyond the configured
    ``metadata_drift_limit`` is accepted with a prominent
    :attr:`DurationOutcome.SUSPICIOUS_METADATA_DRIFT` classification. When
    ``strict_duration_drift`` is true, an approximate difference beyond the
    tolerance is a :attr:`DurationOutcome.MISMATCH` in either direction.
    Exact references retain their documented symmetric strict comparison
    regardless of ``strict_duration_drift``.

    Args:
        reference: Expected duration and its provenance.
        actual: Measured media duration in seconds, or ``None`` when unknown.
        tolerance: Configured tolerance in seconds. Zero is allowed. Under
            the default policy it classifies match versus drift; under
            strict approximate validation it is the failure boundary.
        frame_interval: Optional duration of one video frame in seconds, used
            to widen the tolerance to at least two frames.
        metadata_drift_limit: Non-negative absolute difference limit in
            seconds for approximate references. Absolute differences above
            this limit are classified as suspicious rather than ordinary
            metadata drift; it affects diagnostic severity only.
        strict_duration_drift: When true, approximate duration differences
            beyond the tolerance become mismatches in both directions.

    Returns:
        A :class:`DurationCheck` describing the comparison.

    Raises:
        TypeError: If an argument has an invalid type.
        ValueError: If ``tolerance`` or ``metadata_drift_limit`` is negative
            or non-finite, or ``frame_interval`` is not a positive finite
            number.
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
    if isinstance(metadata_drift_limit, bool) or not isinstance(metadata_drift_limit, (int, float)):
        raise TypeError("metadata_drift_limit must be a non-negative number")
    try:
        drift_limit = float(metadata_drift_limit)
    except OverflowError:
        raise ValueError("metadata_drift_limit must be a non-negative finite number") from None
    if not math.isfinite(drift_limit) or drift_limit < 0:
        raise ValueError("metadata_drift_limit must be a non-negative finite number")
    if not isinstance(strict_duration_drift, bool):
        raise TypeError("strict_duration_drift must be a boolean")

    effective = _effective_tolerance(configured, frame_interval)
    effective_drift_limit = drift_limit if reference.is_approximate else None

    if actual is None:
        return DurationCheck(
            expected=reference.seconds,
            actual=None,
            source=reference.source,
            exactness=reference.exactness,
            difference=None,
            tolerance=effective,
            outcome=DurationOutcome.UNVERIFIABLE,
            drift_limit=effective_drift_limit,
        )

    if isinstance(actual, bool) or not isinstance(actual, (int, float)):
        raise TypeError("actual duration must be a positive number or None")
    measured = float(actual)
    if not math.isfinite(measured) or measured <= 0:
        raise ValueError("actual duration must be a positive finite number or None")

    difference = measured - reference.seconds
    within = abs(difference) <= effective + _COMPARISON_EPSILON

    if reference.is_approximate:
        if within:
            outcome = DurationOutcome.MATCH
        elif strict_duration_drift:
            outcome = DurationOutcome.MISMATCH
        elif abs(difference) > drift_limit + _COMPARISON_EPSILON:
            outcome = DurationOutcome.SUSPICIOUS_METADATA_DRIFT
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
        drift_limit=effective_drift_limit,
    )
