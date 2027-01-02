"""Safety-first control loop primitives; not connected to the live engine yet."""
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from sonnen_power.surplus_policy import Observation, Result, decide


class Backend(Protocol):
    def set_running(self, worker: str, enabled: bool) -> None: ...


@dataclass(frozen=True)
class ControlResult:
    decision: Result
    increased_at: datetime | None


def watchdog_is_fresh(heartbeat: datetime | None, now: datetime,
                      max_age: timedelta = timedelta(seconds=90)) -> bool:
    if heartbeat is None or heartbeat.tzinfo is None or now.tzinfo is None:
        return False
    age = now - heartbeat
    return timedelta(0) <= age <= max_age


def reconcile(backend: Backend, observation: Observation | None, now: datetime,
              actual: tuple[str, ...], allowed: tuple[str, ...],
              last_increase: datetime | None, watchdog_heartbeat: datetime | None,
              *, mode: str = 'auto', armed: bool = False,
              max_workers: int | None = None, dry_run: bool = True) -> ControlResult:
    """Reconcile actual state each cycle, reducing before increasing.

    'stop' is the only override: it never overrides solar safety. An unknown
    mode or stale watchdog fails closed. Startup requires external restoration
    of the persisted cooldown and a separately functioning watchdog.
    """
    if not armed:
        result = Result((), 'startup interlock')
    elif max_workers is not None and (isinstance(max_workers, bool) or not isinstance(max_workers, int) or not 0 <= max_workers <= len(allowed)):
        result = Result((), 'invalid manual limit')
    elif mode not in ('auto', 'stop'):
        result = Result((), 'invalid override')
    elif mode == 'stop':
        result = Result((), 'manual stop')
    elif not watchdog_is_fresh(watchdog_heartbeat, now):
        result = Result((), 'watchdog unavailable')
    else:
        result = decide(observation, now, actual, last_increase, allowed)
        if max_workers is not None and len(result.workers) > max_workers:
            result = Result(result.workers[:max_workers], 'manual worker limit')

    if dry_run:
        return ControlResult(result, last_increase)
    # Any failed reduction raises and prevents all increases in this cycle.
    for node in allowed:
        if node in actual and node not in result.workers:
            backend.set_running(node, False)
    increased = False
    for node in allowed:
        if node in result.workers and node not in actual:
            backend.set_running(node, True)
            increased = True
    return ControlResult(result, now if increased else last_increase)
