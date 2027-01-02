"""Pure, fail-closed solar policy; no Kubernetes or database side effects.

This policy is not wired into the live controller until the actuator and
independent watchdog are implemented and tested.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isfinite


@dataclass(frozen=True)
class Observation:
    last_sample_at: datetime
    window_start_at: datetime
    soc_percent: float
    grid_w: float  # positive export, negative import
    mean_grid_w: float  # time-window mean, positive export
    node_cpu_percent: dict[str, float]
    sample_count: int
    max_gap_seconds: float


@dataclass(frozen=True)
class Result:
    workers: tuple[str, ...]
    reason: str


def decide(obs: Observation | None, now: datetime, active: tuple[str, ...],
           last_increase: datetime | None, allowed: tuple[str, ...],
           *, max_age: timedelta = timedelta(seconds=60),
           min_window: timedelta = timedelta(minutes=5),
           increase_interval: timedelta = timedelta(minutes=30),
           start_soc: float = 70, stop_soc: float = 65,
           start_export: float = 500, stop_export: float = 200,
           max_cpu: float = 80) -> Result:
    """Return desired workers; safety reductions override increase cooldown.

    Node observations must cover every allowed worker. Insufficient history,
    inconsistent values, an invalid clock, or stale data always yields zero.
    Caller must independently reconcile this output and arrange a watchdog.
    """
    def stop(reason: str) -> Result:
        return Result((), reason)

    if obs is None or now.tzinfo is None:
        return stop('missing observation or timezone')
    if obs.last_sample_at.tzinfo is None or obs.window_start_at.tzinfo is None:
        return stop('missing sample timezone')
    age = now - obs.last_sample_at
    if age < timedelta(0) or age > max_age:
        return stop('stale or future sample')
    if obs.last_sample_at - obs.window_start_at < min_window:
        return stop('insufficient measurement history')
    def valid_number(x: object) -> bool:
        return not isinstance(x, bool) and isinstance(x, (int, float)) and isfinite(x)
    if not isinstance(obs.sample_count, int) or isinstance(obs.sample_count, bool) or obs.sample_count < 10:
        return stop('insufficient sample count')
    if not valid_number(obs.max_gap_seconds) or not 0 <= obs.max_gap_seconds <= max_age.total_seconds():
        return stop('gap in measurement history')
    if not all(valid_number(x) for x in (obs.soc_percent, obs.grid_w, obs.mean_grid_w)):
        return stop('invalid measurement')
    if not 0 <= obs.soc_percent <= 100:
        return stop('invalid state of charge')
    if abs(obs.grid_w) > 50000 or abs(obs.mean_grid_w) > 50000:
        return stop('implausible grid power')
    if set(obs.node_cpu_percent) != set(allowed) or len(set(allowed)) != len(allowed):
        return stop('incomplete worker metrics')
    if any(not valid_number(v) or not 0 <= v <= 100 for v in obs.node_cpu_percent.values()):
        return stop('invalid worker metrics')
    if set(active) - set(allowed) or len(set(active)) != len(active):
        return stop('unexpected active workers')
    if obs.grid_w < 0:
        return stop('grid import detected')
    if obs.soc_percent < stop_soc or obs.mean_grid_w < stop_export:
        return stop('battery or export below stop threshold')
    # Never keep load on an overloaded worker; node load includes existing BOINC.
    safe = tuple(n for n in active if obs.node_cpu_percent[n] < max_cpu)
    if safe != active:
        return Result(safe, 'worker CPU at or above target')
    if obs.soc_percent <= start_soc or obs.mean_grid_w < start_export:
        return Result(active, 'within hysteresis band')
    if last_increase is not None:
        if last_increase.tzinfo is None or last_increase > now:
            return stop('invalid increase timestamp')
        if now - last_increase < increase_interval:
            return Result(active, 'increase cooldown')
    candidates = [n for n in allowed if n not in active and obs.node_cpu_percent[n] < max_cpu]
    if not candidates:
        return Result(active, 'no eligible worker')
    return Result(active + (min(candidates, key=lambda n: obs.node_cpu_percent[n]),), 'sustained export; add one worker')
