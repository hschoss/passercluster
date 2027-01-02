"""Kubernetes adapters for the solar supervisor and independent watchdog.

Both modes default to dry-run. They must be deployed on separate nodes, with
separate service accounts and tightly scoped API permissions. A Kubernetes API
outage can prevent a stop and must be treated as an unresolved failure.
"""
import json
import logging
import os
import time
from datetime import datetime, timezone

import httpx
import psycopg
from psycopg.rows import dict_row
from kubernetes import client, config
from sonnen_power.surplus_policy import Observation
from sonnen_power.surplus_preview import SQL, WORKERS, cpu_util, read_cpu, read_nodes
from sonnen_power.surplus_supervisor import Supervisor
from sonnen_power.surplus_watchdog import watchdog_tick

LOG = logging.getLogger('solar-runtime')
WORKER_NAMES = tuple(WORKERS)
NAMESPACE = 'sonnen'


def parse_time(value):
    if not value:
        return None
    try:
        value = datetime.fromisoformat(value)
        return value if value.tzinfo is not None else None
    except (TypeError, ValueError):
        return None


class Backend:
    def __init__(self, core, apps, http, database_url=None):
        self.core, self.apps, self.http, self.database_url = core, apps, http, database_url

    def replicas(self, worker):
        if worker not in WORKERS:
            raise ValueError('unknown worker')
        s = self.apps.read_namespaced_deployment_scale(WORKERS[worker], 'folding', _request_timeout=5)
        replicas = s.spec.replicas if s.spec.replicas is not None else 0
        if isinstance(replicas, bool) or not isinstance(replicas, int) or replicas not in (0, 1):
            raise ValueError('unexpected replica count')
        return replicas

    def running_workers(self):
        return tuple(n for n in WORKER_NAMES if self.replicas(n) > 0)

    def set_running(self, worker, enabled):
        if worker not in WORKERS or not isinstance(enabled, bool):
            raise ValueError('invalid workload target')
        self.apps.patch_namespaced_deployment_scale(WORKERS[worker], 'folding',
            {'spec': {'replicas': int(enabled)}}, _request_timeout=5)

    def observation(self):
        if not self.database_url:
            raise ValueError('missing database configuration')
        with psycopg.connect(self.database_url, connect_timeout=5, row_factory=dict_row) as conn:
            row = conn.execute(SQL).fetchone()
        endpoints = read_nodes(self.core)
        first = read_cpu(self.http, endpoints)
        time.sleep(10)
        last = read_cpu(self.http, endpoints)
        util = {n: cpu_util(first[n], last[n]) for n in WORKER_NAMES}
        if not row or not row['valid'] or row['max_gap'] is None:
            return None
        return Observation(row['last'], row['first'], row['rsoc'], row['grid_feed_in_w'],
                           row['avg_grid'], util, row['n'], row['max_gap'])

    def data(self, name):
        obj = self.core.read_namespaced_config_map(name, NAMESPACE, _request_timeout=5)
        return obj.data or {}

    def patch_data(self, name, data):
        self.core.patch_namespaced_config_map(name, NAMESPACE, {'data': data}, _request_timeout=5)

    def control(self):
        data = self.data('sonnen-boinc-control')
        mode = data.get('mode', 'stop')
        raw = data.get('maxWorkers', '')
        if not isinstance(raw, str) or not raw.isdigit():
            return 'stop', 0
        return mode, int(raw)

    def watchdog_heartbeat(self):
        data = self.data('sonnen-boinc-watchdog')
        if data.get('armed') != 'true':
            return None
        return parse_time(data.get('heartbeat'))

    def publish(self, result, now):
        self.patch_data('sonnen-boinc-state', {
            'heartbeat': now.isoformat(),
            'decision': json.dumps({'workers': result.decision.workers, 'reason': result.decision.reason}),
            'lastIncrease': result.increased_at.isoformat() if result.increased_at else ''})


def watchdog_step(backend, now, enabled):
    """Publish watchdog health only if controller state and all stops succeeded."""
    try:
        read_ok = True
        try:
            controller = parse_time(backend.data('sonnen-boinc-state').get('heartbeat'))
        except Exception:
            controller = None
            read_ok = False
        failures = watchdog_tick(backend, WORKER_NAMES, now, controller, dry_run=not enabled)
        if failures:
            raise RuntimeError('failed to stop one or more workers')
        if not read_ok:
            raise RuntimeError('controller heartbeat could not be read')
        # For a real guard, verify all targets actually stopped if heartbeat stale.
        from sonnen_power.surplus_reconcile import watchdog_is_fresh
        if enabled and not watchdog_is_fresh(controller, now) and backend.running_workers():
            raise RuntimeError('worker stop not confirmed')
        backend.patch_data('sonnen-boinc-watchdog', {'heartbeat': now.isoformat(), 'armed': str(enabled).lower()})
    except Exception as exc:
        # No fresh armed heartbeat is published on failure; supervisor will stop.
        LOG.error('watchdog tick failed: %s', type(exc).__name__)
        raise


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    role = os.environ.get('SOLAR_ROLE', 'supervisor')
    if role not in ('supervisor', 'watchdog'):
        raise SystemExit('invalid role')
    # No automatic scaling unless explicitly enabled in each independent pod.
    enabled = os.environ.get('SOLAR_ACTIONS', 'false').lower() == 'true'
    config.load_incluster_config()
    with httpx.Client(trust_env=False) as http:
        backend = Backend(client.CoreV1Api(), client.AppsV1Api(), http, os.environ.get('DATABASE_URL'))
        supervisor = Supervisor(backend, WORKER_NAMES, datetime.now(timezone.utc), dry_run=not enabled)
        while True:
            try:
                now = datetime.now(timezone.utc)
                if role == 'watchdog':
                    watchdog_step(backend, now, enabled)
                else:
                    result = supervisor.step(now)
                    LOG.info('mode=%s workers=%s reason=%s', 'active' if enabled else 'dry-run', result.decision.workers, result.decision.reason)
            except Exception as exc:
                # Avoid logging API payloads or database credentials.
                LOG.error('control loop failed; stop required; error=%s', type(exc).__name__)
            time.sleep(15)


if __name__ == '__main__':
    main()
