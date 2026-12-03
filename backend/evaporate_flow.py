"""蒸发池卤度采集。

saltbrine-06 双闸口（滩面湿度空桩 + 本服务）：
- 手工录入夹带湿度时，若湿度空桩未接通/告警未消，湿度只进影子匣，
  蒸发正式栏 humidity_pct 保持 NULL，绝不旁路增正式湿度；
- live 采集湿度必须经 HumidityCollectionService 的湿采锁与回执闸口；
- 邻池均值/上月均值等顶替来源一律 409 作废。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from backend.humidity_flow import HumidityCollectionService
from backend.humidity_stub import get_humidity_stub
from backend.identity import OperatorProfile
from backend.policy import BrinePolicy, PolicyViolation
from backend.refract_stub import get_refract_stub
from backend.bindings import StoreBindingMixin
from backend.store import SaltbrineStore


class EvaporateReadingFlow(StoreBindingMixin):
    def __init__(self, store: Optional[SaltbrineStore] = None, policy: Optional[BrinePolicy] = None) -> None:
        super().__init__(store)
        self._policy_override = policy

    @property
    def policy(self) -> BrinePolicy:
        if self._policy_override is not None:
            return self._policy_override
        return BrinePolicy(self.store)

    @property
    def humidity(self) -> HumidityCollectionService:
        return HumidityCollectionService(self.store)

    def list_readings(self, pool_code: Optional[str] = None, limit: int = 80) -> List[Dict[str, Any]]:
        if pool_code:
            return self.store.fetch_all(
                """
                SELECT e.*, t.pond_code AS tide_pond
                FROM sb_evap_reading e
                LEFT JOIN sb_tide_ledger t ON t.id=e.tide_ledger_id
                WHERE e.pool_code LIKE ?
                ORDER BY e.sampled_at DESC LIMIT ?
                """,
                (f"{pool_code}%", limit),
            )
        return self.store.fetch_all(
            """
            SELECT e.*, t.pond_code AS tide_pond
            FROM sb_evap_reading e
            LEFT JOIN sb_tide_ledger t ON t.id=e.tide_ledger_id
            ORDER BY e.sampled_at DESC LIMIT ?
            """,
            (limit,),
        )

    def get_reading(self, reading_id: int) -> Optional[Dict[str, Any]]:
        return self.store.fetch_one(
            """
            SELECT e.*, t.pond_code AS tide_pond
            FROM sb_evap_reading e
            LEFT JOIN sb_tide_ledger t ON t.id=e.tide_ledger_id
            WHERE e.id=?
            """,
            (reading_id,),
        )

    def sample_manual(
        self,
        actor: OperatorProfile,
        pool_code: str,
        brix_value: float,
        surface_temp_c: float,
        humidity_pct: Optional[float],
        tide_ledger_id: Optional[int],
        humidity_substitute: Optional[str] = None,
    ) -> Dict[str, Any]:
        # 闸口：邻池均值/上月均值/缓存/纳潮账顶替一律作废
        self.humidity.guard_substitute(humidity_substitute)
        self.policy.evap_brix_range(brix_value)
        self.policy.link_tide_to_evap(tide_ledger_id, pool_code)
        pool_norm = pool_code.strip().upper()
        sampled = self.store.now_iso()

        # 湿度闸口：空桩未接通/告警未消时，正式湿度栏零改
        gate = self.humidity.inspect()
        online_collectable = bool(humidity_pct is not None and gate["collectable"])
        humidity_source = "none"
        if humidity_pct is not None:
            humidity_source = "manual_live" if online_collectable else "shadow_pending"

        rid = self.store.execute(
            """
            INSERT INTO sb_evap_reading(
                pool_code, sampled_at, brix_value, surface_temp_c, humidity_pct,
                refract_source, operator_name, tide_ledger_id, humidity_source, humidity_shadow_id
            ) VALUES (?,?,?,?,?,'manual',?,?,?,NULL)
            """,
            (
                pool_norm,
                sampled,
                brix_value,
                surface_temp_c,
                float(humidity_pct) if online_collectable else None,
                actor.display_name,
                tide_ledger_id,
                humidity_source,
            ),
        )
        if humidity_pct is not None:
            if online_collectable:
                # 桩在线 + 回执同源：手工实测同样持湿采锁进正式湿度表
                self.humidity.record_formal_manual(actor, pool_norm, float(humidity_pct), rid)
            else:
                # 断桩期：湿度只落影子匣 pending，正式栏零改
                shadow = self.humidity.record_shadow(
                    actor,
                    pool_norm,
                    float(humidity_pct),
                    rid,
                    note="断桩期手工实测，待桩恢复原子升正",
                )
                self.store.execute(
                    "UPDATE sb_evap_reading SET humidity_shadow_id=? WHERE id=?",
                    (shadow["id"], rid),
                )
        self.store.audit(
            "evap_manual",
            "evap_reading",
            rid,
            actor.username,
            {"pool_code": pool_code, "brix": brix_value, "humidity_routed": humidity_source},
        )
        return self.get_reading(rid) or {}

    def sample_from_refract_live(
        self,
        actor: OperatorProfile,
        pool_code: str,
        surface_temp_c: float,
        tide_ledger_id: Optional[int],
        include_humidity: bool = False,
        probe_receipt_code: str = "",
        weather: str = "clear",
    ) -> Dict[str, Any]:
        stub = get_refract_stub()
        live = stub.read_live_brix(allow_cache=False)
        if not live.get("ok"):
            raise PolicyViolation("REFRACT_OFF", live.get("reason", "折光仪读数失败"))
        brix = float(live["brix"])
        humidity_pct = None
        humidity_source = "none"
        if include_humidity:
            # 第二道闸口：断桩告警/开裂/缺回执在此统一拒绝，杜绝假绿
            formal = self.humidity.collect_formal(
                actor,
                pool_code.strip().upper(),
                probe_receipt_code,
                weather=weather,
            )
            humidity_pct = float(formal["humidity_pct"])
            humidity_source = "live"
        self.policy.evap_brix_range(brix)
        self.policy.link_tide_to_evap(tide_ledger_id, pool_code)
        sampled = self.store.now_iso()
        rid = self.store.execute(
            """
            INSERT INTO sb_evap_reading(
                pool_code, sampled_at, brix_value, surface_temp_c, humidity_pct,
                refract_source, operator_name, tide_ledger_id, humidity_source
            ) VALUES (?,?,?,?,?,?,?,?,?)
            """,
            (
                pool_code.strip().upper(),
                sampled,
                brix,
                surface_temp_c,
                humidity_pct,
                "refract_live",
                actor.display_name,
                tide_ledger_id,
                humidity_source,
            ),
        )
        if humidity_pct is not None:
            self.store.execute(
                "UPDATE sb_humidity_formal SET evap_reading_id=? WHERE id=(SELECT id FROM sb_humidity_formal WHERE evap_reading_id IS NULL AND pool_code=? ORDER BY id DESC LIMIT 1)",
                (rid, pool_code.strip().upper()),
            )
        self.store.audit(
            "evap_refract_live",
            "evap_reading",
            rid,
            actor.username,
            {"pool_code": pool_code, "brix": brix, "humidity": humidity_pct},
        )
        return self.get_reading(rid) or {}

    def pools_without_seal(self) -> List[Dict[str, Any]]:
        return self.store.fetch_all(
            """
            SELECT e.*
            FROM sb_evap_reading e
            LEFT JOIN sb_brine_seal s ON s.evap_reading_id=e.id AND s.status='sealed'
            WHERE s.id IS NULL
            ORDER BY e.sampled_at DESC
            LIMIT 40
            """
        )
