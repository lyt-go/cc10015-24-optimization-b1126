"""数据质控领域服务：管理质控流程，接受水文测量模块触发的质控任务。

退回重测不再只是改状态：会开立复测受理凭据，测量组凭该凭据在已退回的
水文剖面上继续办理复测。凭据状态机保证：
- 没有退回的报告开不出凭据，也就开启不了该轮复测；
- 退回动作失败重试时复用已开立的凭据，不重复联动；
- 本轮重测通过后，同一轮退回不能再次把报告强制改异常；
- 旧报告的原剖面、原异常和最初退回原因只读保留，复测值不回写旧依据。
"""
from __future__ import annotations

from typing import Any

from app.services import recheck
from app.services.base import BaseModuleService
from app.store import store


class DataQcService(BaseModuleService):
    MODULE = "data_qc"
    ENTITY = "质控记录"
    OPERATION_TERM = "开始质控"
    LIST_FIELDS = ["数据来源", "质控标准", "异常值个数", "质控结论", "修正措施", "质控人", "质控日期", "备注说明"]
    REQUIRED_FIELDS = ["数据来源", "质控标准", "异常值个数"]
    STATUS_ORDER = ["待质控", "质控中", "已签发", "需重测"]
    ACTION_RULES = {"开始质控": "质控中", "签发报告": "已签发", "退回重测": "需重测"}
    NEGATIVE_ACTIONS = ["退回重测"]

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

        if action == "退回重测":
            return self._return_for_recheck(entry, remark, values or {})
        if action == "更正退回原因":
            return self._correct_return_reason(entry, remark, values or {})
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
        """开始质控 / 签发报告：保持原有幂等流转。"""
        target = self.ACTION_RULES.get(action)
        if target is None or action == "退回重测":
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        idempotent_key = f"{self.MODULE}:{entry['id']}:{action}"
        if store.is_idempotent(idempotent_key):
            return None, f"动作「{action}」已执行，请勿重复操作"

        entry["status"] = target
        entry["pending"] = target in ("待质控", "质控中")
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS

        store.mark_idempotent(idempotent_key)

        # 复测单签发 -> 闭环本轮凭据，登记重测通过
        if action == "签发报告":
            self._close_recheck_round(entry)

        return entry, f"{self.ENTITY}已{action}"

    def _return_for_recheck(
        self,
        entry: dict[str, Any],
        remark: str | None,
        values: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, str]:
        """退回重测：开立复测受理凭据并联动源数据模块标记异常。"""
        existing = recheck.voucher_issued_by(int(entry["id"]))
        if existing is not None:
            if existing["status"] == recheck.VOUCHER_CLOSED:
                return None, (
                    f"该报告第{existing['round']}轮复测已重测通过，"
                    f"不能再次凭同一轮退回强制改异常"
                )
            # 失败恢复：凭据已开立，重复退回直接返回当前凭据，不重复联动、不覆盖退回原因
            return entry, (
                f"退回凭据{existing['凭据号']}已开立（{existing['status']}），"
                f"测量组可凭该凭据继续办理第{existing['round']}轮复测"
            )

        reason = str(values.get("退回原因") or remark or entry.get("修正措施") or "").strip()
        items = (
            recheck.normalize_items(values.get("检查项"))
            or recheck.parse_check_items(reason)
            or ["温度", "盐度"]
        )
        parent = recheck.find_voucher(entry.get("voucher_id")) if entry.get("voucher_id") else None
        round_no = int(parent["round"]) + 1 if parent else 1

        voucher = recheck.issue_voucher(
            qc_entry=entry,
            hydro_entry_id=entry.get("source_entry_id"),
            reason=reason,
            items=items,
            round_no=round_no,
            parent_voucher=parent,
        )

        entry["status"] = "需重测"
        entry["pending"] = False
        entry["abnormal"] = True
        # 最初退回原因：每张单只在这里写一次，后续更正记录在凭据上
        entry["退回原因"] = reason
        entry["return_voucher_id"] = voucher["凭据号"]

        store.mark_idempotent(f"{self.MODULE}:{entry['id']}:退回重测")

        # 联动源数据模块：已重测通过的报告不再被同一轮退回强制改异常
        if entry.get("triggered_by") in ("hydro_measure", "hydro_measure_recheck"):
            source_id = entry.get("source_entry_id")
            hydro_entry = store.find("hydro_measure", int(source_id)) if source_id else None
            if hydro_entry is not None and hydro_entry.get("qc_result") != "重测通过":
                hydro_entry["status"] = "数据异常"
                hydro_entry["pending"] = False
                hydro_entry["abnormal"] = True
                hydro_entry["qc_result"] = "需重测"
                hydro_entry["open_voucher_id"] = voucher["凭据号"]

        return entry, (
            f"{self.ENTITY}已退回重测，复测受理凭据{voucher['凭据号']}"
            f"（第{voucher['round']}轮，待补测：{'、'.join(items)}）"
        )

    def _correct_return_reason(
        self,
        entry: dict[str, Any],
        remark: str | None,
        values: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, str]:
        """更正退回原因/追加检查项：与复测上传共用凭据锁，双方查到一致结论。"""
        voucher = recheck.voucher_issued_by(int(entry["id"]))
        if voucher is None:
            return None, f"{self.ENTITY} {entry['id']} 尚未退回重测，没有可更正的退回凭据"

        new_reason = str(values.get("退回原因") or remark or "").strip()
        extra = recheck.normalize_items(values.get("追加检查项"))
        if not extra and new_reason:
            extra = recheck.parse_check_items(new_reason)

        ok, message = recheck.correct_return_reason(voucher, new_reason, extra)
        if not ok:
            return None, message
        # 原单保留最初退回原因，更正内容另记，不复写旧依据
        entry["退回原因更正"] = voucher.get("return_reason", "")
        return entry, message

    def _close_recheck_round(self, entry: dict[str, Any]) -> None:
        """复测单签发后闭环凭据：本轮重测通过。"""
        voucher_id = entry.get("voucher_id")
        if not voucher_id or not entry.get("recheck_of"):
            return
        voucher = recheck.find_voucher(voucher_id)
        if voucher is not None:
            recheck.close_voucher(voucher, entry)
