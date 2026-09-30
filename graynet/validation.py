"""Evidence-based case admission, independent of any agent's answer."""

import math
import statistics
from dataclasses import dataclass
from typing import Sequence

from graynet.case import ValidationSpec


@dataclass(frozen=True)
class ValidationReport:
    valid: bool
    reasons: tuple[str, ...]
    baseline_median: float | None
    incident_median: float | None
    recovery_median: float | None
    baseline_cv: float | None
    relative_change: float | None
    affected_fraction: float | None
    recovery_deviation: float | None


def _report(reasons: list[str], **measurements: float | None) -> ValidationReport:
    return ValidationReport(
        valid=not reasons,
        reasons=tuple(reasons),
        baseline_median=measurements.get("baseline_median"),
        incident_median=measurements.get("incident_median"),
        recovery_median=measurements.get("recovery_median"),
        baseline_cv=measurements.get("baseline_cv"),
        relative_change=measurements.get("relative_change"),
        affected_fraction=measurements.get("affected_fraction"),
        recovery_deviation=measurements.get("recovery_deviation"),
    )


def validate_sustained_case(
    spec: ValidationSpec,
    baseline: Sequence[float],
    incident: Sequence[float],
    recovery: Sequence[float] | None = None,
) -> ValidationReport:
    """Check a sustained effect against repeated healthy and recovered samples.

    This validator deliberately does not admit bursty or gradual cases. Those
    need time-window-aware validators rather than a median over the full run.
    """
    phases = {"baseline": baseline, "incident": incident}
    if recovery is not None:
        phases["recovery"] = recovery
    reasons: list[str] = []
    for phase, samples in phases.items():
        if len(samples) < spec.min_samples:
            reasons.append(f"insufficient_{phase}_samples")
        if any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) or x < 0 for x in samples):
            reasons.append(f"invalid_{phase}_samples")
    if reasons:
        return _report(reasons)

    baseline_median = statistics.median(baseline)
    incident_median = statistics.median(incident)
    recovery_median = statistics.median(recovery) if recovery is not None else None
    if baseline_median <= 0:
        return _report(["nonpositive_baseline"], baseline_median=baseline_median,
                       incident_median=incident_median, recovery_median=recovery_median)

    baseline_cv = statistics.pstdev(baseline) / statistics.mean(baseline)
    if baseline_cv > spec.max_baseline_cv:
        reasons.append("unstable_baseline")

    if spec.effect == "degraded":
        if spec.direction == "decrease":
            changes = [(baseline_median - value) / baseline_median for value in incident]
        else:
            changes = [(value - baseline_median) / baseline_median for value in incident]
        relative_change = statistics.median(changes)
        affected_fraction = sum(value >= spec.threshold for value in changes) / len(changes)
        if relative_change < spec.threshold or affected_fraction < spec.min_affected_fraction:
            reasons.append("no_repeatable_degradation")
    else:
        changes = [abs(value - baseline_median) / baseline_median for value in incident]
        relative_change = statistics.median(changes)
        affected_fraction = None
        if relative_change > spec.threshold:
            reasons.append("unexpected_degradation")

    recovery_deviation = None
    if recovery_median is not None:
        recovery_deviation = abs(recovery_median - baseline_median) / baseline_median
        if recovery_deviation > spec.recovery_tolerance:
            reasons.append("recovery_not_healthy")

    return _report(
        reasons,
        baseline_median=baseline_median,
        incident_median=incident_median,
        recovery_median=recovery_median,
        baseline_cv=baseline_cv,
        relative_change=relative_change,
        affected_fraction=affected_fraction,
        recovery_deviation=recovery_deviation,
    )
