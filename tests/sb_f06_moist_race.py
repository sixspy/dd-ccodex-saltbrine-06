"""saltbrine-06 · 争用红测：争用键「湿采锁」。

失败断言：湿采锁双会话皆落正式湿度——同一湿度采集窗口内，
两个独立会话并发采集时，只允许一个会话写进正式湿度栏，
另一个必须拿到 409 HUMIDITY_LOCKED；正式湿度计数不得为 2。

配套并发双请求脚本：race_sb_f06_humidity_cache.py（仓库根，可对在线服务跑）。
"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

from backend.humidity_flow import HumidityCollectionService, LOCK_KEY_HUMIDITY
from backend.mutex import ResourceMutex
from conftest import login_writer

HUM_COLLECT = "/api/humidity/humidity/collect".replace("humidity/humidity", "humidity")
LOCK_KEY = "湿采锁"
SENSOR_SN = "HUM-BEACH-220871"


def _formal_count(store) -> int:
    return store.fetch_one("SELECT COUNT(*) AS c FROM sb_humidity_formal")["c"]


def _session_collect(client, receipt: str, started: threading.Event, gate: threading.Event, results: list) -> None:
    """每个工作线程独立登录，拿到独立会话票，在同一闸口对齐后并发打写口。"""
    c, _store = client
    local = type(c)(c.app)
    r = local.post(
        "/api/auth/login",
        json={"username": "salter", "password": "brine-demo"},
    )
    assert r.status_code == 200
    local.headers.update({"X-Saltbrine-Token": r.json()["token"]})
    started.set()
    gate.wait(timeout=5)
    resp = local.post(
        HUM_COLLECT,
        json={"pool_code": "ZF-F06", "probe_receipt_code": receipt, "sieve_mesh": 40},
    )
    results.append({"status": resp.status_code, "body": resp.json() if resp.content else {}})


def _recover_probe(client, receipt: str) -> None:
    c, _store = client
    r = c.post(
        "/api/stubs/humidity/pair",
        json={"sensor_sn": SENSOR_SN, "probe_receipt_code": receipt},
    )
    assert r.status_code == 200, r.text


def test_f06_lock_key_is_named_shi_cai_suo(client):
    """红测争用①：采集闸口使用的争用键钉死为「湿采锁」。"""
    assert LOCK_KEY_HUMIDITY == LOCK_KEY
    c, store = client
    login_writer(c)
    _recover_probe(client, "RCP-RACE-01")

    resp = c.post(
        HUM_COLLECT,
        json={"pool_code": "ZF-F06", "probe_receipt_code": "RCP-RACE-01", "sieve_mesh": 40},
    )
    assert resp.status_code == 200
    status = c.get("/api/mutex/status/" + LOCK_KEY)
    assert status.status_code == 200
    # 采集结束即释放（无长期持锁），但锁键确实存在于服务端词表
    assert status.json()["resource_key"] == LOCK_KEY


def test_f06_second_session_blocked_while_lock_held(client):
    """红测争用②：湿采锁被持有时，第二会话直接落锁失败，不得写正式湿度。"""
    c, store = client
    login_writer(c)
    _recover_probe(client, "RCP-RACE-02")
    before = _formal_count(store)

    mutex = ResourceMutex(store)
    holder_a = "session-A"
    acquired = mutex.acquire(LOCK_KEY, holder_a, ttl_seconds=30)
    assert acquired is True
    try:
        blocked = c.post(
            HUM_COLLECT,
            json={"pool_code": "ZF-F06", "probe_receipt_code": "RCP-RACE-02", "sieve_mesh": 40},
        )
        assert blocked.status_code == 409
        assert blocked.json()["detail"]["code"] == "HUMIDITY_LOCKED"
        assert _formal_count(store) == before
    finally:
        assert mutex.release(LOCK_KEY, holder_a) is True

    # 释放后同一会话可正常采集，且只增一条
    ok = c.post(
        HUM_COLLECT,
        json={"pool_code": "ZF-F06", "probe_receipt_code": "RCP-RACE-02", "sieve_mesh": 40},
    )
    assert ok.status_code == 200
    assert _formal_count(store) == before + 1


def test_f06_concurrent_double_session_only_one_formal_write(client):
    """红测争用③：双会话并发同窗口采集，正式湿度栏只允许一条落库。"""
    c, store = client
    login_writer(c)
    _recover_probe(client, "RCP-RACE-03")
    before = _formal_count(store)

    started = threading.Event()
    gate = threading.Event()
    results: list[dict] = []

    def hold_critical() -> None:
        # 胜者持锁后，等到败者会话也已发起，再继续，保证锁内真实重叠
        gate.set()
        time.sleep(0.2)

    HumidityCollectionService.on_enter_critical = hold_critical
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            # 两会话同班、同探针回执；争用点必须落在湿采锁而非回执闸
            futs = [
                pool.submit(_session_collect, client, "RCP-RACE-03", started, gate, results),
                pool.submit(_session_collect, client, "RCP-RACE-03", started, gate, results),
            ]
            assert started.wait(timeout=5)
            # 等两个工作线程都登录并停在 gate 前
            time.sleep(0.2)
            gate.set()
            for f in futs:
                f.result()
    finally:
        HumidityCollectionService.on_enter_critical = None

    statuses = sorted(r["status"] for r in results)
    assert statuses == [200, 409], results
    loser = next(r for r in results if r["status"] == 409)
    assert loser["body"]["detail"]["code"] == "HUMIDITY_LOCKED"
    assert _formal_count(store) == before + 1
