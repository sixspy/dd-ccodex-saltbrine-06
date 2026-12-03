"""滩面湿度仪空桩 — 未接通不得使用缓存顶替。

saltbrine-06：增加探针健康态（木探针日晒开裂须换新）、
结霜成膜断桩原因、以及与探针回执同源的 live 读取。
硬件连接态留在本驱动；告警窗口、影子匣、正式栏一律入库审计。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional


@dataclass
class HumidityProbeState:
    paired: bool = False
    sensor_sn: str = ""
    battery_pct: int = 0
    cracked: bool = False
    last_receipt_code: str = ""


class BeachHumidityStub:
    def __init__(self) -> None:
        self.state = HumidityProbeState()
        self._last_pct: Optional[float] = None
        self._samples: List[Dict[str, Any]] = []

    def pair(self, sensor_sn: str, probe_receipt_code: str = "") -> Dict[str, Any]:
        if len(sensor_sn) < 6:
            return {"ok": False, "reason": "传感器序列号格式不符"}
        # 换新探针：新配对必然清除开裂态，并登记本班回执
        self.state = HumidityProbeState(
            paired=True,
            sensor_sn=sensor_sn,
            battery_pct=72,
            cracked=False,
            last_receipt_code=probe_receipt_code,
        )
        return {
            "ok": True,
            "paired": True,
            "sensor_sn": sensor_sn,
            "battery_pct": self.state.battery_pct,
            "probe_receipt_code": probe_receipt_code,
        }

    def unpair(self) -> None:
        self.state = HumidityProbeState()

    def mark_cracked(self) -> None:
        """木探针日晒开裂：标记后禁止采集，直到换新重新配对。"""
        self.state.cracked = True

    def read_surface_humidity(self, allow_stale: bool = False) -> Dict[str, Any]:
        if not self.state.paired:
            if allow_stale and self._last_pct is not None:
                return {
                    "ok": False,
                    "source": "stale_forbidden",
                    "reason": "湿度仪未接通，禁止使用陈旧缓存",
                }
            return {"ok": False, "source": "unpaired", "reason": "湿度仪未配对"}
        if self.state.cracked:
            return {
                "ok": False,
                "source": "probe_cracked",
                "reason": "木探针日晒开裂，须换新后再采",
            }
        value = 48.0 + (len(self._samples) % 5) * 1.2
        self._last_pct = value
        out = {
            "ok": True,
            "source": "live",
            "humidity_pct": round(value, 1),
            "sensor_sn": self.state.sensor_sn,
            "probe_receipt_code": self.state.last_receipt_code,
        }
        self._samples.append(out)
        return out

    def status(self) -> Dict[str, Any]:
        return {
            "paired": self.state.paired,
            "sensor_sn": self.state.sensor_sn,
            "battery_pct": self.state.battery_pct,
            "cracked": self.state.cracked,
            "last_receipt_code": self.state.last_receipt_code,
            "has_stale": self._last_pct is not None,
            "stale_usable": False,
        }

    def reset_for_tests(self) -> None:
        self.state = HumidityProbeState()
        self._last_pct = None
        self._samples.clear()


_GLOBAL_HUM = BeachHumidityStub()


def get_humidity_stub() -> BeachHumidityStub:
    return _GLOBAL_HUM
