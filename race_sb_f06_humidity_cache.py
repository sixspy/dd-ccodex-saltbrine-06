#!/usr/bin/env python3
"""saltbrine-06 · 湿采锁并发双请求脚本。

争用键：湿采锁。两个独立会话在同一采集窗口并发提交正式湿度，
正确行为：恰好一个 200 落正式湿度栏，另一个 409 HUMIDITY_LOCKED，
正式湿度计数只增 1。

两种用法：
  1) 对在线服务（先 uvicorn 起栈）：
       BASE_URL=http://127.0.0.1:13140 python race_sb_f06_humidity_cache.py
  2) 进程内自检（不依赖外部服务，临时库 + TestClient）：
       python race_sb_f06_humidity_cache.py --in-process
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

_REPO_ROOT = os.path.dirname(os.path.abspath(__file__))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

LOCK_KEY = "湿采锁"
SENSOR_SN = "HUM-BEACH-220871"
RECEIPT = "RCP-RACE-SCRIPT-01"
POOL = "ZF-F06"


def _post(client, path: str, payload: dict, token: str | None = None) -> tuple[int, dict]:
    headers = {"X-Saltbrine-Token": token} if token else {}
    resp = client.post(path, json=payload, headers=headers)
    try:
        body = resp.json()
    except Exception:
        body = {}
    return resp.status_code, body


def run_against_live(base_url: str) -> int:
    import httpx

    barrier = threading.Barrier(2)
    outcomes: list[dict] = []

    def session(seed: int) -> None:
        with httpx.Client(base_url=base_url, timeout=10) as cli:
            login = cli.post(
                "/api/auth/login",
                json={"username": "salter", "password": "brine-demo"},
            )
            login.raise_for_status()
            token = login.json()["token"]
            barrier.wait()
            r = cli.post(
                "/api/humidity/collect",
                json={
                    "pool_code": POOL,
                    "probe_receipt_code": RECEIPT,
                    "sieve_mesh": 40,
                },
                headers={"X-Saltbrine-Token": token},
            )
            outcomes.append({"seed": seed, "status": r.status_code, "body": r.json()})

    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = [pool.submit(session, 1), pool.submit(session, 2)]
        for f in futs:
            f.result()
    return _judge(outcomes, formal_count_live(base_url))


def formal_count_live(base_url: str) -> int:
    import httpx

    with httpx.Client(base_url=base_url, timeout=10) as cli:
        login = cli.post(
            "/api/auth/login",
            json={"username": "salter", "password": "brine-demo"},
        )
        token = login.json()["token"]
        r = cli.get("/api/humidity/formal", headers={"X-Saltbrine-Token": token})
        return len(r.json()["items"])


def run_in_process() -> int:
    import tempfile
    from pathlib import Path

    from fastapi.testclient import TestClient

    from backend.humidity_flow import HumidityCollectionService
    from backend.humidity_stub import get_humidity_stub
    from backend.identity import IdentityService
    from backend.refract_stub import get_refract_stub
    from backend.store import SaltbrineStore, set_store
    import app as app_module

    tmpdir = tempfile.mkdtemp(prefix="sb_f06_race_")
    db_path = str(Path(tmpdir) / "race.db")
    os.environ["SALTBRINE_DB"] = db_path
    store = SaltbrineStore(db_path)
    store.load_seed_file(Path(__file__).resolve().parent / "fixtures" / "seed.json")
    set_store(store)
    get_refract_stub().reset_for_tests()
    get_humidity_stub().reset_for_tests()
    IdentityService(store).clear_sessions_for_tests()

    with TestClient(app_module.app) as client:
        st, body = _post(client, "/api/auth/login", {"username": "salter", "password": "brine-demo"})
        assert st == 200, body
        token = body["token"]
        # 桩恢复：带本班回执配对消警
        st, body = _post(
            client,
            "/api/stubs/humidity/pair",
            {"sensor_sn": SENSOR_SN, "probe_receipt_code": RECEIPT},
            token,
        )
        assert st == 200, body

        before = store.fetch_one("SELECT COUNT(*) AS c FROM sb_humidity_formal")["c"]

        gate = threading.Event()
        outcomes: list[dict] = []

        def hold_critical() -> None:
            gate.set()
            time.sleep(0.2)

        def worker() -> None:
            local = TestClient(app_module.app)
            lr = local.post(
                "/api/auth/login",
                json={"username": "salter", "password": "brine-demo"},
            )
            local.headers.update({"X-Saltbrine-Token": lr.json()["token"]})
            gate.wait(timeout=5)
            r = local.post(
                "/api/humidity/collect",
                json={"pool_code": POOL, "probe_receipt_code": RECEIPT, "sieve_mesh": 40},
            )
            outcomes.append({"status": r.status_code, "body": r.json()})

        HumidityCollectionService.on_enter_critical = hold_critical
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                futs = [pool.submit(worker), pool.submit(worker)]
                time.sleep(0.2)
                gate.set()
                for f in futs:
                    f.result()
        finally:
            HumidityCollectionService.on_enter_critical = None

        after = store.fetch_one("SELECT COUNT(*) AS c FROM sb_humidity_formal")["c"]
        return _judge(outcomes, after, formal_delta=after - before)


def _judge(outcomes: list[dict], formal_count: int, formal_delta: int | None = None) -> int:
    print(json.dumps({"lock_key": LOCK_KEY, "outcomes": outcomes}, ensure_ascii=False, indent=2))
    statuses = sorted(o["status"] for o in outcomes)
    ok_status = statuses == [200, 409]
    loser = next((o for o in outcomes if o["status"] == 409), None)
    ok_code = bool(loser) and loser["body"].get("detail", {}).get("code") == "HUMIDITY_LOCKED"
    ok_delta = True if formal_delta is None else formal_delta == 1
    if ok_status and ok_code and ok_delta:
        print(f"PASS: 一胜一负，败者 HUMIDITY_LOCKED，正式湿度栏增量=1（当前 {formal_count} 条）")
        return 0
    print("FAIL: 湿采锁未串行化双会话，存在双落正式湿度风险")
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description="saltbrine-06 湿采锁并发双请求")
    parser.add_argument("--in-process", action="store_true", help="进程内自检，不依赖在线服务")
    parser.add_argument("--base-url", default=os.environ.get("BASE_URL", "http://127.0.0.1:13140"))
    args = parser.parse_args()
    if args.in_process:
        return run_in_process()
    return run_against_live(args.base_url.rstrip("/"))


if __name__ == "__main__":
    sys.exit(main())
