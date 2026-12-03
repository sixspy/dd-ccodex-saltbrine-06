"""saltbrine-06 · 乙红测：假绿治理（空桩巡检页 + 蒸发采集页两处闸口）。

失败断言：蒸发采集页把断桩刷成可采假绿——断桩告警铃未消时，
采集写口（含前端按钮）必须保持灰态，绿灯必须跟探针回执同源。
假绿分属「滩面湿度空桩」与「蒸发采集页」两个面，本测覆盖 UI 面，
与 tests/sb_f06_moist_stub_jia.py 的落库面分开，禁止单点救齐。
"""
from __future__ import annotations

import re
from pathlib import Path

from conftest import login_writer

FRONTEND = Path(__file__).resolve().parent.parent / "frontend"

HUM_ALARM = "/api/stubs/humidity/alarm"
HUM_PAIR = "/api/stubs/humidity/pair"
HUM_INSPECT = "/api/stubs/humidity/inspect"
HUM_SHADOW_LIST = "/api/humidity/shadow"
EVAP_MANUAL = "/api/evap/readings/manual"
EVAP_LIVE = "/api/evap/readings/live"

SENSOR_SN = "HUM-BEACH-220871"


def _read_page(name: str) -> str:
    return (FRONTEND / name).read_text(encoding="utf-8")


def test_f06_evaporate_page_write_mouth_grey_during_outage(client):
    """红测乙①：断桩告警未消，蒸发采集页湿度写口返回不可采，不得刷假绿。"""
    c, _store = client
    login_writer(c)

    inspect = c.get(HUM_INSPECT)
    assert inspect.status_code == 200
    payload = inspect.json()
    # 闸口字段：collectable 必须跟探针回执同源，而不是前端自行点亮
    assert "collectable" in payload
    assert "green_light_source" in payload

    # 制造断桩：结霜成膜告警
    c.post(HUM_ALARM, json={"reason": "结霜成膜"})
    down = c.get(HUM_INSPECT).json()
    assert down["collectable"] is False
    assert down["alarm_active"] is True
    assert down["alarm_reason"] == "结霜成膜"
    assert down["green_light_source"] != "probe_receipt"

    # 服务端写口同样关闭：live 与手工夹带湿度都不能产出可采绿灯
    c.post("/api/stubs/refract/connect", json={"cable_id": "CBL-F06"})
    live = c.post(
        EVAP_LIVE,
        json={"pool_code": "ZF-F06", "include_humidity": True},
    )
    assert live.status_code == 409
    manual = c.post(
        EVAP_MANUAL,
        json={"pool_code": "ZF-F06", "brix_value": 21.0, "humidity_pct": 50.0},
    )
    assert manual.status_code == 200
    assert manual.json()["item"]["humidity_pct"] is None


def test_f06_evaporate_page_button_grey_markup_and_gating(client):
    """红测乙②：蒸发采集页存在灰态写口标记，且 app.js 依据闸口字段禁用按钮。"""
    html = _read_page("evaporate.html")
    js = _read_page("assets" + "/" + "app.js")

    # 页面上湿度采集钮带灰态锚点（默认 disabled，状态由巡检闸口驱动）
    btn = re.search(r'id="sb-humidity-collect-btn"[^>]*', html)
    assert btn is not None, "蒸发采集页缺少湿度采集钮 sb-humidity-collect-btn"
    assert "disabled" in btn.group(0), "断桩未确认前按钮必须默认灰态"

    # app.js 必须消费巡检闸口 collectable，而不是口头绿灯
    assert "collectable" in js
    assert "sb-humidity-collect-btn" in js
    # 禁止把陈旧/影子数据刷成绿灯
    assert re.search(r"green_light_source", js)


def test_f06_green_light_same_source_as_probe_receipt(client):
    """红测乙③：恢复后绿灯与探针回执同源；缺回执禁采，口头绿灯无效。"""
    c, _store = client
    login_writer(c)
    c.post(HUM_ALARM, json={"reason": "结霜成膜"})

    # 无回执的配对尝试必须失败
    no_receipt = c.post(HUM_PAIR, json={"sensor_sn": SENSOR_SN})
    assert no_receipt.status_code == 409
    assert no_receipt.json()["detail"]["code"] == "HUMIDITY_RECEIPT_REQUIRED"
    assert c.get(HUM_INSPECT).json()["collectable"] is False

    # 带本班探针回执配对 → 消警 → 绿灯与回执同源
    paired = c.post(
        HUM_PAIR,
        json={"sensor_sn": SENSOR_SN, "probe_receipt_code": "RCP-NIGHT-20261203-06"},
    )
    assert paired.status_code == 200
    gate = c.get(HUM_INSPECT).json()
    assert gate["collectable"] is True
    assert gate["alarm_active"] is False
    assert gate["green_light_source"] == "probe_receipt"
    assert gate["probe_receipt_code"] == "RCP-NIGHT-20261203-06"


def test_f06_stub_page_shadow_ids_same_window_no_overview_signoff(client):
    """红测乙④：影子湿度匣编号与空桩巡检页同窗对读；总览禁止代签。"""
    c, _store = client
    login_writer(c)
    c.post(HUM_ALARM, json={"reason": "结霜成膜"})
    c.post(
        EVAP_MANUAL,
        json={"pool_code": "ZF-F06", "brix_value": 21.0, "humidity_pct": 53.2},
    )

    inspect = c.get(HUM_INSPECT).json()
    shadows = c.get(HUM_SHADOW_LIST).json()["items"]
    assert shadows and "shadow_code" in shadows[0]
    # 巡检页同窗数据里必须能对读到同一影子匣编号
    inspect_codes = {row["shadow_code"] for row in inspect.get("shadow_window", [])}
    assert shadows[0]["shadow_code"] in inspect_codes

    # 探针回执条贴进空桩巡检页当日栏
    stubs_html = _read_page("stubs.html")
    assert "sb-stub-receipt-column" in stubs_html
    assert "sb-shadow-window" in stubs_html

    # 总览页不得有湿度采集/影子匣签核写口（禁总览代签）
    index_html = _read_page("index.html")
    assert "sb-humidity-collect-btn" not in index_html
    assert "shadow/promote" not in index_html


def test_f06_crystal_and_seal_pages_read_only_this_shot(client):
    """红测乙⑤：结晶分级页本枪不入主写口（仅末核销）；封存页只核对旁证条不串。"""
    c, _store = client
    login_writer(c)
    crystal_html = _read_page("crystal.html")
    seal_html = _read_page("seal.html")

    # 结晶分级页不得出现湿度主写口
    assert "sb-humidity-collect-btn" not in crystal_html
    # 末核销只读锚点存在
    assert "sb-crystal-humidity-reconcile" in crystal_html

    # 封存页只有湿度旁证条核对，不改封存态
    assert "sb-seal-humidity-evidence" in seal_html
    reconcile = c.get("/api/seal/humidity-evidence")
    assert reconcile.status_code == 200
    body = reconcile.json()
    assert body.get("seal_state_mutated") is False
    assert "mislinked" in body


def test_f06_manual_form_does_not_carry_neighbor_slip_back_to_evaporate(client):
    """红测乙⑥：邻池均值纸条撕毁入废篓——蒸发页表单与脚本不得回贴邻池均值。"""
    js = _read_page("assets" + "/" + "app.js")
    html = _read_page("evaporate.html")
    # 前端不得出现任何顶替来源字段/文案
    assert "humidity_substitute" not in js
    assert "neighbor_avg" not in js
    assert "last_month_avg" not in js
    assert "邻池" not in html
    assert "上月均值" not in html
