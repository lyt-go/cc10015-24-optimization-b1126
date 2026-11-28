"""水文测量领域服务：上传水文剖面后自动触发数据质控流程。

质控退回重测后，测量组凭复测受理凭据在已退回的剖面上办理复测上传：
- 上传请求必须关联有效凭据，没有退回的报告不能开启该轮复测；
- 复测值只写入新生成的复测剖面，旧剖面与旧质控依据保持原样；
- 回执丢失重发时只受理一份复测单，重复上传只读拒绝。
"""
from __future__ import annotations

from typing import Any

from app.services import recheck
from app.services.base import BaseModuleService
from app.store import store


class HydroMeasureService(BaseModuleService):
    MODULE = "hydro_measure"
    ENTITY = "水文剖面"
    OPERATION_TERM = "开始测量"
    LIST_FIELDS = ["测量站位", "温度剖面", "盐度剖面", "溶解氧", "叶绿素浓度", "测量时间", "仪器型号", "备注说明"]
    REQUIRED_FIELDS = ["测量站位", "温度剖面", "盐度剖面"]
    STATUS_ORDER = ["待测量", "已测量", "已上传", "数据异常"]
    ACTION_RULES = {"开始测量": "已测量", "上传剖面": "已上传", "标记异常": "数据异常"}
    NEGATIVE_ACTIONS = ["标记异常"]

    def run_action(
        self,
        entry_id: int,
        action: str,
        remark: str | None = None,
        values: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        if action == "复测上传":
            return self._recheck_upload(entry, remark, values or {})
        return self._run_standard(entry, action)

    def run_action_payload(
        self,
        entry_id: int,
        action: str,
        remark: str | None = None,
        values: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        return self.run_action(entry_id, action, remark=remark, values=values)

    def _run_standard(self, entry: dict[str, Any], action: str) -> tuple[dict[str, Any] | None, str]:
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        # 幂等检查
        idempotent_key = f"{self.MODULE}:{entry['id']}:{action}"
        if store.is_idempotent(idempotent_key):
            return None, f"动作「{action}」已执行，请勿重复操作"

        # 测量前置：确认站位已布设
        if action == "开始测量":
            station_id = entry.get("测量站位", "")
            station_rows = store.find_by("station_deploy", "站位编号", station_id)
            if not station_rows:
                return None, f"测量站位「{station_id}」未在站位布设中登记"

        entry["status"] = target
        entry["pending"] = target in ("待测量", "已测量")
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS

        store.mark_idempotent(idempotent_key)

        # 上传剖面后触发数据质控流程
        if action == "上传剖面":
            self._trigger_qc(entry)

        return entry, f"{self.ENTITY}已{action}"

    def _recheck_upload(
        self,
        entry: dict[str, Any],
        remark: str | None,
        values: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, str]:
        """复测上传：关联复测受理凭据，提交新测量结果并触发复测单。"""
        voucher_id = str(
            values.get("凭据号")
            or values.get("voucher_id")
            or remark
            or entry.get("open_voucher_id")
            or ""
        ).strip()
        if not voucher_id:
            return None, "复测上传必须关联复测受理凭据；未退回的报告不能开启该轮复测"

        voucher = recheck.find_voucher(voucher_id)
        if voucher is None:
            return None, f"复测受理凭据「{voucher_id}」不存在；未退回的报告不能开启该轮复测"
        if int(voucher.get("hydro_entry_id") or 0) != int(entry.get("id") or 0):
            return None, f"凭据{voucher_id}不属于水文剖面{entry.get('id')}，不能在该记录上办理复测"

        profile, followup, error = recheck.accept_recheck(voucher, entry, values)
        if error is not None:
            # 重复/越权上传为只读拒绝，凭据与待补测状态保持不变
            return None, error

        view = recheck.voucher_view(voucher)
        assert profile is not None and followup is not None
        return profile, (
            f"复测上传已受理，回执{voucher['receipt']}；生成复测单#{followup['id']}；"
            f"本次复测消解：{'、'.join(view['已消解']) or '无'}；"
            f"仍待补测：{'、'.join(view['待补测']) or '无'}"
        )

    def _trigger_qc(self, entry: dict[str, Any]) -> None:
        """上传水文剖面后自动创建质控记录。"""
        store.append_with_id("data_qc", {
            "数据来源": f"水文测量-{entry.get('测量站位', '')}",
            "质控标准": "CTD剖面标准质控",
            "异常值个数": "0",
            "质控结论": "待评估",
            "修正措施": "",
            "质控人": "",
            "质控日期": entry.get("测量时间", ""),
            "备注说明": f"由水文剖面{entry.get('id')}上传自动触发",
            "status": "待质控",
            "pending": True,
            "abnormal": False,
            "triggered_by": "hydro_measure",
            "source_entry_id": entry.get("id"),
        })
