"""saltbrine-06 · 甲红测：落库正确性（乙路径：影子湿度匣 + 服务端原子升正）。

事故夹具「空桩仍写湿度」：滩面湿度空桩未接通/断桩告警未消时，
任何湿度读数都不得旁路写进正式湿度栏，只能落入影子湿度匣（pending），
桩恢复且探针回执核验后由服务端原子升正（promoted）。

主链路铁律：湿度仪空桩未接通禁顶替；邻池均值贴单一律作废；
纳潮池账仅作旁证，不得替湿度空桩放行正式栏。
"""
from __future__ import annotations

from conftest import login_writer

HUM_COLLECT = "/api/humidity/collect"
HUM_SHADOW_LIST = "/api/humidity/shadow"
HUM_PROMOTE = "/api/humidity/shadow/promote"
HUM_ALARM = "/api/stubs/humidity/alarm"
HUM_PAIR = "/api/stubs/humidity/pair"
EVAP_MANUAL = "/api/evap/readings/manual"
EVAP_LIVE = "/api/evap/readings/live"
CHRON_HUMIDITY = "/api/chronicle/humidity"
MUTEX_STATUS = "/api/mutex/status/" + "湿采锁"

SENSOR_SN = "HUM-BEACH-220871"
RECEIPT_CODE = "RCP-NIGHT-20261203-06"


def formal_humidity_count(store) -> int:
    """正式湿度栏口径：只认 sb_humidity_formal（升正后才存在）。"""
    return store.fetch_one("SELECT COUNT(*) AS c FROM sb_humidity_formal")["c"]


def open_frost_alarm(client) -> None:
    """夹具：结霜成膜断桩，告警铃未消。"""
    c, _store = client
    r = c.post(HUM_ALARM, json={"reason": "结霜成膜"})
    assert r.status_code in (200, 201)


def pair_with_receipt(client, receipt_code: str = RECEIPT_CODE, sensor_sn: str = SENSOR_SN) -> None:
    """桩恢复：换新探针 + 本班探针回执，方可配对并消警。"""
    c, _store = client
    r = c.post(
        HUM_PAIR,
        json={"sensor_sn": sensor_sn, "probe_receipt_code": receipt_code},
    )
    assert r.status_code == 200, r.text
    assert r.json()["paired"] is True


def test_f06_fixture_empty_stub_still_writes_humidity_is_blocked(client):
    """红测甲①：夹具「空桩仍写湿度」——空桩下手工夹带湿度，禁止旁路增正式湿度。"""
    c, store = client
    login_writer(c)
    before = formal_humidity_count(store)

    # 事故复现：空桩（未配对）仍尝试把湿度写进蒸发采集
    resp = c.post(
        EVAP_MANUAL,
        json={
            "pool_code": "ZF-F06",
            "brix_value": 21.0,
            "surface_temp_c": 27.0,
            "humidity_pct": 55.5,
        },
    )
    assert resp.status_code == 200
    row = resp.json()["item"]

    # 正式湿度栏零增、零改
    assert formal_humidity_count(store) == before
    assert row["humidity_pct"] is None
    # 读数进了影子湿度匣且处于 pending，绝未升正
    shadow = c.get(HUM_SHADOW_LIST).json()["items"]
    assert len(shadow) == 1
    assert shadow[0]["status"] == "pending"
    assert float(shadow[0]["humidity_pct"]) == 55.5
    assert shadow[0]["evap_reading_id"] == row["id"]


def test_f06_neighbor_pool_slip_and_stale_ledgers_are_rejected(client):
    """红测甲②：邻池均值/上月均值顶替一律作废，禁止入正式湿度栏。"""
    c, store = client
    login_writer(c)
    open_frost_alarm(client)
    before = formal_humidity_count(store)

    for substitute in ("neighbor_avg", "last_month_avg"):
        resp = c.post(
            EVAP_MANUAL,
            json={
                "pool_code": "ZF-F06",
                "brix_value": 21.2,
                "surface_temp_c": 27.0,
                "humidity_pct": 51.0,
                "humidity_substitute": substitute,
            },
        )
        assert resp.status_code == 409
        assert resp.json()["detail"]["code"] == "HUMIDITY_SUBSTITUTE_FORBIDDEN"
    assert formal_humidity_count(store) == before


def test_f06_tide_ledger_is_only_circumstantial_evidence(client):
    """红测甲③：纳潮池账服务仅作旁证——关联有效纳潮账也不得放行正式湿度。"""
    c, store = client
    login_writer(c)
    open_frost_alarm(client)

    tide = c.post(
        "/api/tide/ledgers",
        json={
            "pond_code": "NC-F6",
            "tide_date": "2026-12-03",
            "inflow_cubic": 600.0,
            "salinity_start": 2.4,
            "salinity_end": 3.1,
        },
    )
    assert tide.status_code == 200
    tide_id = tide.json()["item"]["id"]
    before = formal_humidity_count(store)

    resp = c.post(
        EVAP_MANUAL,
        json={
            "pool_code": "NC-F6-EV",
            "brix_value": 20.8,
            "surface_temp_c": 28.0,
            "humidity_pct": 49.5,
            "tide_ledger_id": tide_id,
        },
    )
    assert resp.status_code == 200
    assert formal_humidity_count(store) == before
    shadow = c.get(HUM_SHADOW_LIST).json()["items"]
    assert all(s["status"] == "pending" for s in shadow)


def test_f06_live_collect_rejected_while_alarm_bell_uncleared(client):
    """红测甲④：断桩告警铃未消，蒸发采集页 live 湿度请求被服务端闸口拒绝。"""
    c, store = client
    login_writer(c)
    open_frost_alarm(client)
    before = formal_humidity_count(store)

    # 即便折光仪在线、include_humidity=true，湿度闸口也必须拦
    c.post("/api/stubs/refract/connect", json={"cable_id": "CBL-F06"})
    resp = c.post(
        EVAP_LIVE,
        json={"pool_code": "ZF-F06", "surface_temp_c": 28.0, "include_humidity": True},
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "HUMIDITY_STUB_DOWN"
    assert formal_humidity_count(store) == before


def test_f06_shadow_promoted_atomically_after_probe_recovery(client):
    """红测甲⑤：桩恢复+本班回执后，服务端原子升正；升正前后正式栏只增一次。"""
    c, store = client
    login_writer(c)
    open_frost_alarm(client)

    shadow_resp = c.post(
        EVAP_MANUAL,
        json={
            "pool_code": "ZF-F06",
            "brix_value": 21.0,
            "surface_temp_c": 27.0,
            "humidity_pct": 55.5,
        },
    )
    assert shadow_resp.status_code == 200
    evap_id = shadow_resp.json()["item"]["id"]
    assert formal_humidity_count(store) == 0

    # 未恢复前禁止升正
    bad = c.post(HUM_PROMOTE, json={"shadow_id": 1})
    assert bad.status_code == 409
    assert formal_humidity_count(store) == 0

    pair_with_receipt(client)
    ok = c.post(HUM_PROMOTE, json={"shadow_id": 1})
    assert ok.status_code == 200
    promoted = ok.json()["item"]
    assert promoted["status"] == "promoted"
    assert promoted["evap_reading_id"] == evap_id

    # 正式湿度栏恰好增一条；同一影子匣禁止重复升正
    assert formal_humidity_count(store) == 1
    again = c.post(HUM_PROMOTE, json={"shadow_id": 1})
    assert again.status_code == 409
    assert formal_humidity_count(store) == 1

    # 升正原子落到蒸发正式栏，来源标明 shadow_promoted
    reading = c.get(f"/api/evap/readings?pool_code=ZF-F06").json()["items"][0]
    assert float(reading["humidity_pct"]) == 55.5
    assert reading["humidity_source"] == "shadow_promoted"


def test_f06_chronicle_records_outage_window_and_probe_replacement(client):
    """红测甲⑥：编年审计必须留下断桩时段与换针时刻，缺审计不得收工。"""
    c, _store = client
    login_writer(c)
    open_frost_alarm(client)
    pair_with_receipt(client, receipt_code="RCP-NIGHT-20261203-07")

    timeline = c.get(CHRON_HUMIDITY).json()["items"]
    actions = {row["action"] for row in timeline}
    assert "humidity_alarm_open" in actions
    assert "humidity_alarm_close" in actions
    assert "humidity_probe_replaced" in actions

    health = c.get("/api/chronicle/humidity/closure-health").json()
    assert health["all_outages_closed"] is True
    assert health["open_outage_count"] == 0

    # 换针时刻与探针编号入编年
    replace_rows = [r for r in timeline if r["action"] == "humidity_probe_replaced"]
    assert replace_rows and replace_rows[0]["detail"]["sensor_sn"] == SENSOR_SN
    assert replace_rows[0]["detail"]["probe_receipt_code"] == "RCP-NIGHT-20261203-07"


def test_f06_rainfog_needs_double_reading_and_cracked_probe_blocked(client):
    """红测甲⑦：雨雾天单次读数不得入正式；木探针开裂换新前禁采。"""
    c, store = client
    login_writer(c)
    pair_with_receipt(client)
    before = formal_humidity_count(store)

    # 雨雾天只给一次读数 → 拒
    once = c.post(
        HUM_COLLECT,
        json={
            "pool_code": "ZF-F06",
            "weather": "rain_fog",
            "probe_receipt_code": RECEIPT_CODE,
            "sieve_mesh": 40,
        },
    )
    assert once.status_code == 409
    assert once.json()["detail"]["code"] == "HUMIDITY_RAIN_FOG_DOUBLE"
    assert formal_humidity_count(store) == before

    # 探针开裂 → 禁采，直到换新（重新配对带新回执）
    c.post("/api/stubs/humidity/probe-crack", json={"reason": "木探针日晒开裂"})
    cracked = c.post(
        HUM_COLLECT,
        json={"pool_code": "ZF-F06", "probe_receipt_code": RECEIPT_CODE, "sieve_mesh": 40},
    )
    assert cracked.status_code == 409
    assert cracked.json()["detail"]["code"] == "HUMIDITY_PROBE_CRACKED"
    assert formal_humidity_count(store) == before

    pair_with_receipt(client, receipt_code="RCP-NIGHT-20261203-08")
    fixed = c.post(
        HUM_COLLECT,
        json={"pool_code": "ZF-F06", "probe_receipt_code": "RCP-NIGHT-20261203-08", "sieve_mesh": 40},
    )
    assert fixed.status_code == 200
    assert formal_humidity_count(store) == before + 1


def test_f06_sticky_salt_requires_sieve_mesh_matching_shift_report(client):
    """红测甲⑧：湿盐粒黏连须分筛后重测，筛网目数须与班报一致，不符重筛。"""
    c, store = client
    login_writer(c)
    pair_with_receipt(client)
    before = formal_humidity_count(store)

    bad_mesh = c.post(
        HUM_COLLECT,
        json={
            "pool_code": "ZF-F06",
            "sticky_salt": True,
            "sieve_mesh": 30,
            "shift_report_mesh": 40,
            "probe_receipt_code": RECEIPT_CODE,
        },
    )
    assert bad_mesh.status_code == 409
    assert bad_mesh.json()["detail"]["code"] == "HUMIDITY_SIEVE_MESH"
    assert formal_humidity_count(store) == before

    ok = c.post(
        HUM_COLLECT,
        json={
            "pool_code": "ZF-F06",
            "sticky_salt": True,
            "sieve_mesh": 40,
            "shift_report_mesh": 40,
            "probe_receipt_code": RECEIPT_CODE,
        },
    )
    assert ok.status_code == 200
    assert formal_humidity_count(store) == before + 1
