"""Read-only in-cluster solar control preview; never scales workloads."""
import json
import logging
import os
import time
import traceback
from datetime import datetime, timezone

import httpx
import psycopg
from psycopg.rows import dict_row
from kubernetes import client, config
from sonnen_power.surplus_policy import Observation, decide

LOG = logging.getLogger('solar-preview')
WORKERS = {'passer-w-01': 'folding-w01', 'passer-w-02': 'folding-w02', 'passer-w-03': 'folding'}
SQL = '''WITH samples AS (
 SELECT collected_at, rsoc, grid_feed_in_w, lag(collected_at) OVER (ORDER BY collected_at) prev
 FROM sonnen.status WHERE collected_at >= now() - interval '15 minutes'
), agg AS (
 SELECT min(collected_at) first, max(collected_at) last, count(*) n,
 avg(grid_feed_in_w)::float avg_grid, max(extract(epoch from (collected_at-prev)))::float max_gap,
 bool_and(rsoc IS NOT NULL AND rsoc BETWEEN 0 AND 100 AND grid_feed_in_w IS NOT NULL) valid FROM samples
), latest AS (SELECT rsoc, grid_feed_in_w FROM samples ORDER BY collected_at DESC LIMIT 1)
SELECT agg.*, latest.rsoc, latest.grid_feed_in_w::float AS grid_feed_in_w FROM agg CROSS JOIN latest'''


def cpu_util(first: list[int], last: list[int]) -> float:
    if len(first) != 8 or len(last) != 8 or any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in first+last):
        raise ValueError('invalid CPU counters')
    if any(y < x for x, y in zip(first, last)):
        raise ValueError('CPU counters moved backwards')
    total = sum(last)-sum(first)
    idle = sum(last[3:5])-sum(first[3:5])
    if total <= 0 or idle < 0 or idle > total:
        raise ValueError('invalid CPU interval')
    return round(100*(total-idle)/total, 1)


def read_nodes(core):
    pods = core.list_namespaced_pod('sonnen', label_selector='app=sonnen-node-metrics', _request_timeout=5).items
    result = {}
    for pod in pods:
        node = pod.spec.node_name
        ready = any(c.type == 'Ready' and c.status == 'True' for c in (pod.status.conditions or []))
        if node in WORKERS and ready and pod.status.pod_ip:
            if node in result:
                raise ValueError('duplicate metric endpoint')
            result[node] = pod.status.pod_ip
    if set(result) != set(WORKERS):
        raise ValueError('worker metrics missing')
    return result


def read_cpu(http, endpoints):
    result = {}
    for node, ip in endpoints.items():
        response = http.get(f'http://{ip}:9827/cpu', timeout=3)
        response.raise_for_status()
        payload = response.json()
        if payload['node'] != node:
            raise ValueError('metric identity mismatch')
        result[node] = payload['cpu']
    return result


def preview_once(core, apps, database_url, http, delay=time.sleep):
    with psycopg.connect(database_url, connect_timeout=5, row_factory=dict_row) as conn:
        row = conn.execute(SQL).fetchone()
    endpoints = read_nodes(core)
    start = read_cpu(http, endpoints)
    delay(10)
    end = read_cpu(http, endpoints)
    now = datetime.now(timezone.utc)
    utilization = {n: cpu_util(start[n], end[n]) for n in WORKERS}
    active_list = []
    for node, name in WORKERS.items():
        scale = apps.read_namespaced_deployment_scale(name, 'folding', _request_timeout=5)
        replicas = scale.spec.replicas if scale.spec.replicas is not None else 0
        if isinstance(replicas, bool) or not isinstance(replicas, int) or replicas < 0:
            raise ValueError('invalid desired replica count')
        if replicas > 0:
            active_list.append(node)
    active = tuple(active_list)
    obs = None
    if row and row['valid'] and row['max_gap'] is not None:
        obs = Observation(row['last'], row['first'], row['rsoc'], row['grid_feed_in_w'],
                          row['avg_grid'], utilization, row['n'], row['max_gap'])
    # Increase timestamp cannot safely be inferred from running replicas.
    result = decide(obs, now, active, now if active else None, tuple(WORKERS))
    return {'mode':'read-only preview', 'observed_at':now.isoformat(), 'workers_cpu':utilization,
            'active':active, 'proposed':result.workers, 'reason':result.reason,
            'solar': {'rsoc': row['rsoc'], 'grid_w': row['grid_feed_in_w'], 'mean_grid_w': row['avg_grid']} if row else None}


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    config.load_incluster_config()
    core, apps = client.CoreV1Api(), client.AppsV1Api()
    with httpx.Client(trust_env=False) as http:
        while True:
            try:
                result = preview_once(core, apps, os.environ['DATABASE_URL'], http)
                LOG.info('%s', json.dumps(result))
            except Exception as exc:
                LOG.error('preview unavailable; safe proposal is zero workers; error=%s locations=%s', type(exc).__name__, [(os.path.basename(x.filename), x.lineno) for x in traceback.extract_tb(exc.__traceback__)])
            time.sleep(20)


if __name__ == '__main__':
    main()
