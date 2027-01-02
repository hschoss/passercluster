"""State-machine for a future supervisor, kept separate from Kubernetes I/O.

The runtime and independent watchdog must be deployed and verified separately
before enabling any real scaling. This module by itself never runs a loop.
"""
from datetime import datetime
from typing import Protocol

from sonnen_power.surplus_policy import Observation
from sonnen_power.surplus_reconcile import ControlResult, reconcile, watchdog_is_fresh


class Backend(Protocol):
    def running_workers(self) -> tuple[str, ...]: ...
    def observation(self) -> Observation | None: ...
    def control(self) -> tuple[str, int | None]: ...
    def watchdog_heartbeat(self) -> datetime | None: ...
    def set_running(self, worker: str, enabled: bool) -> None: ...
    def publish(self, result: ControlResult, now: datetime) -> None: ...


class Supervisor:
    def __init__(self, backend: Backend, workers: tuple[str, ...], now: datetime, *, dry_run: bool = True):
        self.backend = backend
        self.workers = workers
        self.dry_run = dry_run
        self.armed = False
        # Restart always imposes a fresh cooldown; no volatile restart can
        # accidentally issue another start immediately.
        self.last_increase = now

    def _stop_all_best_effort(self) -> tuple[str, ...]:
        failures = []
        for node in self.workers:
            try:
                if not self.dry_run:
                    self.backend.set_running(node, False)
            except Exception:
                failures.append(node)
        return tuple(failures)

    def step(self, now: datetime) -> ControlResult:
        try:
            actual = self.backend.running_workers()
        except Exception:
            self.armed = False
            self._stop_all_best_effort()
            raise
        try:
            obs = self.backend.observation()
        except Exception:
            obs = None
        try:
            mode, cap = self.backend.control()
        except Exception:
            mode, cap = 'stop', 0
        try:
            heartbeat = self.backend.watchdog_heartbeat()
        except Exception:
            heartbeat = None
        try:
            result = reconcile(self.backend, obs, now, actual, self.workers,
                               self.last_increase, heartbeat, mode=mode,
                               armed=self.armed, max_workers=cap, dry_run=self.dry_run)
            if not self.dry_run:
                # Never refresh watchdog heartbeat if commands were not applied.
                if set(self.backend.running_workers()) != set(result.decision.workers):
                    raise RuntimeError('replica verification failed')
                self.backend.publish(result, now)
        except Exception:
            self.armed = False
            self._stop_all_best_effort()
            raise
        self.last_increase = result.increased_at
        # A fresh watchdog and an observed all-zero state are required before
        # the interlock can be armed; a subsequent iteration may make a plan.
        if not actual and watchdog_is_fresh(heartbeat, now):
            self.armed = True
        if not watchdog_is_fresh(heartbeat, now):
            self.armed = False
        return result
