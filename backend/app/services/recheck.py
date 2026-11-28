"""复测受理凭据领域逻辑：质控退回重测后开立凭据，测量组凭据办理复测。

凭据状态机：待复测 -> 已受理 -> 已关闭（重测通过）。
检查项状态：待补测 -> 已消解。

一致性约定：
- 更正退回原因与复测上传核销都走同一把凭据锁，任一时刻双方读到的
  都是同一份内部一致的剖面 + 检查项集合；
- 复测核销只受理一份新检查事项（复测单），重复上传只读拒绝，
  不改变凭据与待补测状态；
- 旧质控报告的原剖面、原异常和最初退回原因只读保留，复测值只落在
  新生成的复测剖面与复测单上。
"""
from __future__ import annotations

import re
import time
from typing import Any

from app.store import store

# 检查项 -> 水文剖面字段映射：复测剖面中对应字段非空，即视为该项被本次复测消解
CHECK_ITEM_FIELDS: dict[str, str] = {
    "温度": "温度剖面",
    "盐度": "盐度剖面",
    "溶解氧": "溶解氧",
    "叶绿素": "叶绿素浓度",
}

VOUCHER_OPEN = "待复测"
VOUCHER_ACCEPTED = "已受理"
VOUCHER_CLOSED = "已关闭"

ITEM_PENDING = "待补测"
ITEM_RESOLVED = "已消解"

# 复测剖面可从上传请求携带的新测量结果
PROFILE_FIELDS = ["温度剖面", "盐度剖面", "溶解氧", "叶绿素浓度", "测量时间", "仪器型号"]


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _lock_key(voucher_id: str) -> str:
    return f"qc_recheck:{voucher_id}"


def normalize_items(raw: Any) -> list[str]:
    """把逗号/顿号分隔字符串或列表规整为去重后的检查项名称列表。"""
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = re.split(r"[,，、;；\s]+", raw)
    elif isinstance(raw, (list, tuple, set)):
        parts = [str(p) for p in raw]
    else:
        parts = [str(raw)]
    names: list[str] = []
    for part in parts:
        name = part.strip()
        if name and name not in names:
            names.append(name)
    return names


def parse_check_items(text: str) -> list[str]:
    """从退回原因文本中解析已知检查项（温度/盐度/溶解氧/叶绿素）。"""
    return [name for name in CHECK_ITEM_FIELDS if name in (text or "")]


def find_voucher(voucher_id: str | None) -> dict[str, Any] | None:
    return store.find_voucher(voucher_id)


def voucher_issued_by(qc_entry_id: int) -> dict[str, Any] | None:
    """该质控记录执行退回重测时开立的凭据（一张单至多一张）。"""
    for voucher in store.vouchers():
        if voucher.get("qc_entry_id") == qc_entry_id:
            return voucher
    return None


def voucher_for_qc(qc_entry_id: int) -> dict[str, Any] | None:
    """质控记录（原单或复测单）最近一轮关联的凭据，供质控侧查询。"""
    candidates = [
        v for v in store.vouchers()
        if v.get("qc_entry_id") == qc_entry_id or v.get("recheck_qc_id") == qc_entry_id
    ]
    return max(candidates, key=lambda v: int(v.get("round", 0)), default=None)


def voucher_for_hydro(hydro_entry_id: int) -> dict[str, Any] | None:
    """水文剖面（原剖面或复测剖面）最近一轮关联的凭据，供测量侧查询。"""
    candidates = [
        v for v in store.vouchers()
        if v.get("hydro_entry_id") == hydro_entry_id or v.get("recheck_hydro_id") == hydro_entry_id
    ]
    return max(candidates, key=lambda v: int(v.get("round", 0)), default=None)


def issue_voucher(
    *,
    qc_entry: dict[str, Any],
    hydro_entry_id: Any,
    reason: str,
    items: list[str],
    round_no: int,
    parent_voucher: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """退回重测时开立复测受理凭据。"""
    voucher = {
        "凭据号": "",  # 由 store.append_voucher 统一分配
        "qc_entry_id": qc_entry.get("id"),
        "hydro_entry_id": hydro_entry_id,
        "round": round_no,
        "status": VOUCHER_OPEN,
        "initial_return_reason": reason,
        "return_reason": reason,
        "check_items": [
            {"名称": name, "状态": ITEM_PENDING, "消解依据": ""} for name in items
        ],
        "parent_voucher": (parent_voucher or {}).get("凭据号"),
        "recheck_qc_id": None,
        "recheck_hydro_id": None,
        "receipt": None,
        "recheck_result": None,
        "created_at": _now(),
        "updated_at": _now(),
    }
    return store.append_voucher(voucher)


def correct_return_reason(
    voucher: dict[str, Any],
    new_reason: str,
    extra_items: list[str],
) -> tuple[bool, str]:
    """质控员更正退回原因/追加检查项。

    与复测上传共用凭据锁：追加发生在核销前则进入本次核销快照，
    发生在核销后则作为仍待补测事项同步到已受理的复测单。
    """
    voucher_id = voucher["凭据号"]
    with store.lock_for(_lock_key(voucher_id)):
        if voucher["status"] == VOUCHER_CLOSED:
            return False, f"凭据{voucher_id}已闭环（重测通过），不能再更正退回原因"
        if new_reason:
            voucher["return_reason"] = new_reason
        appended: list[str] = []
        existing = {item["名称"] for item in voucher["check_items"]}
        for name in extra_items:
            if name not in existing:
                voucher["check_items"].append(
                    {"名称": name, "状态": ITEM_PENDING, "消解依据": ""})
                existing.add(name)
                appended.append(name)
        # 复测单已受理的，同步追加待办，保证双方查到同一份待补测集合
        recheck_qc_id = voucher.get("recheck_qc_id")
        if recheck_qc_id and appended:
            followup = store.find("data_qc", int(recheck_qc_id))
            if followup is not None:
                followup_items = followup.setdefault("check_items", [])
                followup_names = {i.get("名称") for i in followup_items}
                for name in appended:
                    if name not in followup_names:
                        followup_items.append(
                            {"名称": name, "状态": ITEM_PENDING, "消解依据": ""})
        voucher["updated_at"] = _now()
    pending = [i["名称"] for i in voucher["check_items"] if i["状态"] != ITEM_RESOLVED]
    message = f"凭据{voucher_id}退回原因已更正"
    if appended:
        message += f"，追加检查项：{'、'.join(appended)}"
    message += f"；仍待补测：{'、'.join(pending) or '无'}"
    return True, message


def _profile_value(new_values: dict[str, Any], source: dict[str, Any], field: str) -> Any:
    """复测剖面字段取值：上传请求携带新测量结果优先，缺省继承原剖面。"""
    value = new_values.get(field)
    if value is not None and str(value).strip():
        return value
    return source.get(field, "")


def accept_recheck(
    voucher: dict[str, Any],
    hydro_entry: dict[str, Any],
    new_values: dict[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str | None]:
    """复测核销：在凭据锁内用一份内部一致的剖面 + 检查项集合完成核销。

    成功返回 (复测剖面, 复测单, None)；重复/越权上传返回 (None, None, 拒绝原因)，
    拒绝为只读操作，不改变凭据与待补测状态。
    """
    voucher_id = voucher["凭据号"]
    with store.lock_for(_lock_key(voucher_id)):
        if voucher["status"] == VOUCHER_ACCEPTED:
            return None, None, (
                f"凭据{voucher_id}本轮复测已受理"
                f"（复测单#{voucher.get('recheck_qc_id')}，回执{voucher.get('receipt')}），"
                f"重复上传不予受理"
            )
        if voucher["status"] == VOUCHER_CLOSED:
            return None, None, (
                f"凭据{voucher_id}本轮已重测通过并闭环，不能再次凭同一轮退回改异常"
            )

        # 内部一致的检查项集合快照：核销期间不受并发更正影响
        items = [dict(item) for item in voucher["check_items"]]

        # 复测值只写入新剖面，不回写旧依据
        profile = store.append_with_id("hydro_measure", {
            "测量站位": hydro_entry.get("测量站位", ""),
            **{field: _profile_value(new_values, hydro_entry, field) for field in PROFILE_FIELDS},
            "备注说明": f"第{voucher['round']}轮复测剖面，凭据{voucher_id}",
            "status": "已上传",
            "pending": False,
            "abnormal": False,
            "recheck_of": hydro_entry.get("id"),
            "voucher_id": voucher_id,
            "recheck_round": voucher["round"],
            "qc_result": "待评估",
        })

        for item in items:
            field = CHECK_ITEM_FIELDS.get(item["名称"])
            if field and str(profile.get(field) or "").strip():
                item["状态"] = ITEM_RESOLVED
                item["消解依据"] = f"复测剖面#{profile['id']}"

        origin_qc = store.find("data_qc", int(voucher["qc_entry_id"]))
        followup = store.append_with_id("data_qc", {
            "数据来源": f"水文测量-{profile.get('测量站位', '')}-第{voucher['round']}轮复测",
            "质控标准": (origin_qc or {}).get("质控标准") or "CTD剖面标准质控",
            "异常值个数": "0",
            "质控结论": "待评估",
            "修正措施": "",
            "质控人": "",
            "质控日期": profile.get("测量时间", ""),
            "备注说明": (
                f"凭据{voucher_id}复测单，源自质控记录#{voucher['qc_entry_id']}，"
                f"关联复测剖面#{profile['id']}"
            ),
            "status": "待质控",
            "pending": True,
            "abnormal": False,
            "triggered_by": "hydro_measure_recheck",
            "source_entry_id": profile["id"],
            "recheck_of": voucher["qc_entry_id"],
            "voucher_id": voucher_id,
            "recheck_round": voucher["round"],
            "check_items": [dict(item) for item in items],
        })

        receipt = f"RCPT-{voucher_id}"
        voucher.update({
            "status": VOUCHER_ACCEPTED,
            "check_items": items,
            "recheck_qc_id": followup["id"],
            "recheck_hydro_id": profile["id"],
            "receipt": receipt,
            "updated_at": _now(),
        })
        # 旧报告只登记复测单指针，原剖面、原异常和最初退回原因保持不动
        if origin_qc is not None:
            origin_qc["recheck_entry_id"] = followup["id"]
        hydro_entry["recheck_entry_id"] = profile["id"]
        return profile, followup, None


def close_voucher(voucher: dict[str, Any], qc_entry: dict[str, Any]) -> None:
    """复测单签发后闭环凭据：本轮重测通过，同一轮退回不能再强制改异常。"""
    voucher_id = voucher["凭据号"]
    with store.lock_for(_lock_key(voucher_id)):
        if voucher["status"] == VOUCHER_CLOSED:
            return
        voucher["status"] = VOUCHER_CLOSED
        voucher["recheck_result"] = "重测通过"
        voucher["closed_by"] = qc_entry.get("id")
        voucher["updated_at"] = _now()
        origin_qc = store.find("data_qc", int(voucher["qc_entry_id"]))
        if origin_qc is not None:
            origin_qc["recheck_result"] = "重测通过"
            origin_qc["recheck_passed_round"] = voucher["round"]
        for hydro_id in (voucher.get("hydro_entry_id"), voucher.get("recheck_hydro_id")):
            if hydro_id is None:
                continue
            hydro = store.find("hydro_measure", int(hydro_id))
            if hydro is not None:
                hydro["qc_result"] = "重测通过"
                hydro["recheck_passed_round"] = voucher["round"]


def voucher_view(voucher: dict[str, Any]) -> dict[str, Any]:
    """凭据查询视图：质控与测量双方看到同一份消解/待补测结论。"""
    items = voucher.get("check_items", [])
    return {
        "凭据号": voucher.get("凭据号"),
        "round": voucher.get("round"),
        "status": voucher.get("status"),
        "最初退回原因": voucher.get("initial_return_reason"),
        "当前退回原因": voucher.get("return_reason"),
        "原单id": voucher.get("qc_entry_id"),
        "复测单id": voucher.get("recheck_qc_id"),
        "原剖面id": voucher.get("hydro_entry_id"),
        "复测剖面id": voucher.get("recheck_hydro_id"),
        "check_items": [dict(item) for item in items],
        "已消解": [i["名称"] for i in items if i.get("状态") == ITEM_RESOLVED],
        "待补测": [i["名称"] for i in items if i.get("状态") != ITEM_RESOLVED],
        "回执": voucher.get("receipt"),
        "复测结论": voucher.get("recheck_result"),
    }
