#!/usr/bin/env python3
"""Synthetic benchmark for DEPLOY_UPLOAD_CONCURRENCY (issue #34).

Simulates a fixed per-function upload latency and measures phase-1 wall time
for different pool sizes — no network, no Scaleway calls, fully deterministic.

Run:  python3 tests/bench_upload_pool.py
"""

import os
import sys
import tempfile
import time
from types import SimpleNamespace

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

N_FUNCS = 10
UPLOAD_S = 0.4  # simulated upload latency per function (zip_size / bandwidth)
BENCH_MIN_SPEEDUP = 2.0  # pool=4 must at least double phase-1 throughput

YML = (
    "service: ns-bench\n"
    "provider:\n"
    "  name: scaleway\n"
    "  runtime: python314\n"
    "  scwRegion: fr-par\n"
    "functions:\n"
    + "".join(f"  fct-{i}:\n    handler: h/handler.handle\n" for i in range(N_FUNCS))
)


def _import_deploy_with_bench_yml():
    """Point deploy at the bench yml via its DEPLOY_YML/DEPLOY_ROOT interface
    (review issue 12) — previously this benchmark overwrote deploy.YML,
    coupling it to an implementation detail. deploy reads both at import
    time, so they must be set before the import. The scratch ROOT contains
    the declared handler files so the handler-in-zip check passes."""
    root = tempfile.mkdtemp(prefix="bench-root-")
    fd, yml = tempfile.mkstemp(suffix=".yml", prefix="bench-serverless-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(YML)
    os.makedirs(os.path.join(root, "h"), exist_ok=True)
    with open(os.path.join(root, "h", "handler.py"), "w", encoding="utf-8") as f:
        f.write("def handle(event, context):\n    return {}\n")
    os.environ["DEPLOY_YML"] = yml
    os.environ["DEPLOY_ROOT"] = root
    sys.path.insert(0, os.path.join(_ROOT, "scripts"))
    import deploy

    return deploy, yml, root


class BenchApi:
    def __init__(self):
        self.calls = []

    def _rec(self, m, **kw):
        self.calls.append(m)

    def list_function_runtimes(self, **kw):
        self._rec("list_function_runtimes", **kw)
        return SimpleNamespace(runtimes=[SimpleNamespace(name="python314")])

    def list_namespaces(self, **kw):
        self._rec("list_namespaces", **kw)
        return SimpleNamespace(namespaces=[SimpleNamespace(id="ns-1", name="ns-bench")])

    def list_functions(self, **kw):
        self._rec("list_functions", **kw)
        return SimpleNamespace(functions=[], total_count=0)

    def create_function(self, **kw):
        self._rec("create_function", **kw)
        return SimpleNamespace(id=f"id-{kw['name']}")

    def update_function(self, **kw):
        self._rec("update_function", **kw)
        return SimpleNamespace(id=kw["function_id"])

    def get_function_upload_url(self, **kw):
        self._rec("get_function_upload_url", **kw)
        return SimpleNamespace(url="https://b.scw.cloud/x", headers={})

    def get_function(self, **kw):
        self._rec("get_function", **kw)
        return SimpleNamespace(id=kw["function_id"], status="ready")

    def delete_function(self, **kw):
        self._rec("delete_function", **kw)


def run_pool(deploy, pool):
    os.environ["DEPLOY_UPLOAD_CONCURRENCY"] = str(pool)

    def slow_put_zip(upload_url, secret_key, zip_path, size):
        time.sleep(UPLOAD_S)  # simulated upload time

    api = BenchApi()
    client = SimpleNamespace(secret_key="sk-bench")
    t0 = time.monotonic()
    deploy.deploy(api=api, client=client, put_zip=slow_put_zip)
    dt = time.monotonic() - t0
    uploads = api.calls.count("get_function_upload_url")
    assert uploads == N_FUNCS
    return dt


def main():
    deploy, yml, root = _import_deploy_with_bench_yml()
    try:
        print(f"benchmark: {N_FUNCS} functions, {UPLOAD_S}s simulated upload each")
        print(f"{'pool':>6} {'phase-1 wall time':>20} {'speedup vs serial':>20}")
        serial = run_pool(deploy, 1)
        speedups = {}
        for pool in (1, 2, 4, 8, 16):
            dt = serial if pool == 1 else run_pool(deploy, pool)
            speedups[pool] = serial / dt
            print(f"{pool:>6} {dt:>18.2f}s {serial / dt:>19.2f}x")
        # review round 4: threshold warning for the nightly CI job — if the
        # pool stops delivering parallelism, phase 1 quietly degrades toward
        # serial wall time
        if speedups.get(4, 0) < BENCH_MIN_SPEEDUP:
            print(
                f"::warning::upload pool benchmark degraded: pool=4 speedup "
                f"{speedups[4]:.2f}x < {BENCH_MIN_SPEEDUP}x — check thread pool "
                "contention or regressions in _deploy_one"
            )
    finally:
        os.unlink(yml)
        import shutil

        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
