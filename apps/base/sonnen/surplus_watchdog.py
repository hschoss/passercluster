"""Independent fail-closed watchdog primitives, separate from the policy loop."""
from datetime import datetime
from typing import Protocol
from sonnen_power.surplus_reconcile import watchdog_is_fresh


class Backend(Protocol):
    def replicas(self, worker: str) -> int: ...
    def set_running(self, worker: str, enabled: bool) -> None: ...


def watchdog_tick(backend: Backend, workers: tuple[str, ...], now: datetime,
                  controller_heartbeat: datetime | None, *, dry_run: bool = True) -> tuple[str, ...]:
    """Stop all three worker deployments if controller heartbeat is not fresh.

    Attempt each stop even if another node fails. Return all failures to allow
    alerting and retries. The caller must persist heartbeats and run separately.
    """
    if watchdog_is_fresh(controller_heartbeat, now):
        return ()
    failures = []
    for node in workers:
        try:
            replicas = backend.replicas(node)
        except Exception:
            # Even without a readable state, make a best-effort stop request.
            if not dry_run:
                try:
                    backend.set_running(node, False)
                except Exception:
                    pass
            failures.append(node)
            continue
        try:
            if replicas != 0 and not dry_run:
                backend.set_running(node, False)
        except Exception:
            failures.append(node)
    return tuple(failures)
