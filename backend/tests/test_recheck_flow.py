# -*- coding: utf-8 -*-
"""质控退回重测-复测受理凭据链路测试。

场景主线：首轮测得 2 个异常 -> 退回先要求查盐度 -> 上传复测时追加温度检查
-> 重新打开质控原单和复测单分别检查来源及待办 -> 重送上传确认检查事项数量。
"""
from __future__ import annotations

import threading

import pytest

from app.services import recheck
from app.store import store


@pytest.fixture(autouse=True)
def reset_store():
    """每个测试前重置store到初始种子状态。"""
    store.reset()


def _services():
    from app.services.data_qc import DataQcService
    from app.services.hydro_measure import HydroMeasureService
    return HydroMeasureService(), DataQcService()


def _prepare_returned(reason: str = "盐度剖面异常，需复测盐度"):
    """首轮测得 2 个异常并退回（要求查盐度）。

    返回 (hydro_svc, qc_svc, hydro_entry, qc_entry, voucher)。
    """
    hydro_svc, qc_svc = _services()

    station = store.rows("station_deploy")[0]
    station["站位编号"] = "STAT-RC-01"

    hydro = store.rows("hydro_measure")[0]
    hydro["测量站位"] = "STAT-RC-01"
    hydro["status"] = "待测量"

    entry, msg = hydro_svc.run_action(hydro["id"], "开始测量")
    assert entry is not None, msg
    entry, msg = hydro_svc.run_action(hydro["id"], "上传剖面")
    assert entry is not None, msg

    qc = store.find_one_by("data_qc", "triggered_by", "hydro_measure")
    assert qc is not None, "上传剖面应自动触发质控记录"
    # 首轮测得 2 个异常
    qc["异常值个数"] = "2"
    qc["质控结论"] = "2项异常"

    entry, msg = qc_svc.run_action(qc["id"], "开始质控")
    assert entry is not None, msg
    entry, msg = qc_svc.run_action(qc["id"], "退回重测", values={"退回原因": reason})
    assert entry is not None, msg

    voucher = recheck.voucher_issued_by(qc["id"])
    assert voucher is not None, "退回重测应开立复测受理凭据"
    return hydro_svc, qc_svc, hydro, qc, voucher


def _recheck_orders(voucher_id: str) -> list:
    return [r for r in store.rows("data_qc") if r.get("voucher_id") == voucher_id]


# ============================================================
# 主线：退回 -> 追加检查项 -> 复测上传 -> 双方待办 -> 重发幂等 -> 签发闭环
# ============================================================
def test_recheck_round_trip():
    hydro_svc, qc_svc, hydro, qc, voucher = _prepare_returned()

    # 退回先要求查盐度
    assert [i["名称"] for i in voucher["check_items"]] == ["盐度"]
    assert voucher["check_items"][0]["状态"] == "待补测"
    assert voucher["round"] == 1
    assert qc["status"] == "需重测"
    assert qc["退回原因"] == "盐度剖面异常，需复测盐度"
    assert hydro["status"] == "数据异常"
    assert hydro["qc_result"] == "需重测"

    # 质控员更正退回原因，追加温度检查
    entry, msg = qc_svc.run_action(
        qc["id"], "更正退回原因",
        values={"退回原因": "盐度剖面异常，需复测盐度", "追加检查项": "温度"})
    assert entry is not None, msg
    assert qc["退回原因"] == "盐度剖面异常，需复测盐度", "原单保留最初退回原因"
    assert [i["名称"] for i in voucher["check_items"]] == ["盐度", "温度"]

    # 测量组凭复测受理凭据交回同轮复测
    entry, msg = hydro_svc.run_action(hydro["id"], "复测上传", values={
        "凭据号": voucher["凭据号"],
        "温度剖面": "T2:18.5/17.9/16.2",
        "盐度剖面": "S2:34.1/34.3/34.6",
        "测量时间": "2026-11-28",
    })
    assert entry is not None, msg
    new_profile = entry
    assert new_profile["id"] != hydro["id"]
    assert new_profile["温度剖面"] == "T2:18.5/17.9/16.2"
    assert new_profile["盐度剖面"] == "S2:34.1/34.3/34.6"
    assert new_profile["recheck_of"] == hydro["id"]
    assert new_profile["voucher_id"] == voucher["凭据号"]
    assert "回执" in msg

    # 本次复测消解了盐度、温度两项，无待补测
    view = recheck.voucher_view(voucher)
    assert sorted(view["已消解"]) == ["温度", "盐度"]
    assert view["待补测"] == []

    # 重新打开质控原单：来源及待办保持原依据
    origin = store.find("data_qc", qc["id"])
    assert origin["source_entry_id"] == hydro["id"], "原单保留原剖面"
    assert origin["异常值个数"] == "2", "原单保留原异常"
    assert origin["退回原因"] == "盐度剖面异常，需复测盐度", "原单保留最初退回原因"
    assert origin["数据来源"] == "水文测量-STAT-RC-01"
    assert origin["status"] == "需重测"
    assert origin.get("recheck_entry_id") is not None
    assert "温度剖面" not in origin, "复测值不能回写到旧依据"

    # 重新打开复测单：来源是新剖面，待办来自核销快照
    followup = store.find("data_qc", origin["recheck_entry_id"])
    assert followup is not None
    assert followup["recheck_of"] == qc["id"]
    assert followup["source_entry_id"] == new_profile["id"]
    assert followup["voucher_id"] == voucher["凭据号"]
    assert followup["status"] == "待质控"
    assert {i["名称"] for i in followup["check_items"]} == {"盐度", "温度"}
    assert all(i["状态"] == "已消解" for i in followup["check_items"])

    # 双方查询同一份消解/待补测结论
    assert recheck.voucher_for_qc(qc["id"])["凭据号"] == voucher["凭据号"]
    assert recheck.voucher_for_qc(followup["id"])["凭据号"] == voucher["凭据号"]
    assert recheck.voucher_for_hydro(hydro["id"])["凭据号"] == voucher["凭据号"]
    assert recheck.voucher_for_hydro(new_profile["id"])["凭据号"] == voucher["凭据号"]

    # 回执丢失重发：只受理一份新检查事项，检查事项数量不变
    assert len(_recheck_orders(voucher["凭据号"])) == 1
    dup, msg = hydro_svc.run_action(hydro["id"], "复测上传", values={
        "凭据号": voucher["凭据号"],
        "温度剖面": "T3:19.0",
        "盐度剖面": "S3:34.9",
    })
    assert dup is None, "重复上传应被拒绝"
    assert "已受理" in msg and "重复" in msg
    assert len(_recheck_orders(voucher["凭据号"])) == 1, "质控只受理一份新检查事项"
    assert len(store.find("data_qc", followup["id"])["check_items"]) == 2
    assert len(store.rows("hydro_measure")) == 4, "重发不应再生成复测剖面"

    # 复测单签发 -> 本轮重测通过
    entry, msg = qc_svc.run_action(followup["id"], "签发报告")
    assert entry is not None, msg
    assert voucher["status"] == "已关闭"
    assert voucher["recheck_result"] == "重测通过"
    assert store.find("data_qc", qc["id"])["recheck_result"] == "重测通过"
    assert store.find("hydro_measure", hydro["id"])["qc_result"] == "重测通过"

    # 已重测通过的报告不能再次凭同一轮退回强制改异常（模拟失败恢复重试退回）
    store.clear_idempotent_key(f"data_qc:{qc['id']}:退回重测")
    entry, msg = qc_svc.run_action(qc["id"], "退回重测", values={"退回原因": "再次退回"})
    assert entry is None, "已重测通过的报告应拒绝再次凭同一轮退回"
    assert "重测通过" in msg
    assert store.find("hydro_measure", hydro["id"])["qc_result"] == "重测通过"
    assert len(store.vouchers()) == 1, "不应新开凭据"


# ============================================================
# 没有退回的报告不能开启该轮复测
# ============================================================
def test_recheck_upload_requires_return():
    hydro_svc, _ = _services()
    hydro = store.rows("hydro_measure")[0]

    # 完全不带凭据
    entry, msg = hydro_svc.run_action(hydro["id"], "复测上传")
    assert entry is None
    assert "凭据" in msg

    # 捏造凭据号
    entry, msg = hydro_svc.run_action(hydro["id"], "复测上传", values={"凭据号": "RC-9999"})
    assert entry is None
    assert "不能开启" in msg
    assert len(store.vouchers()) == 0


def test_voucher_bound_to_returned_profile():
    hydro_svc, qc_svc, hydro, qc, voucher = _prepare_returned()

    # 凭据属于被退回的剖面，其他剖面不能凭它办理复测
    other = store.rows("hydro_measure")[1]
    entry, msg = hydro_svc.run_action(other["id"], "复测上传", values={"凭据号": voucher["凭据号"]})
    assert entry is None
    assert "不属于" in msg
    assert voucher["status"] == "待复测"


# ============================================================
# 回执丢失重发：拒绝时仍保留待补测资格
# ============================================================
def test_duplicate_upload_keeps_pending_items():
    hydro_svc, qc_svc, hydro, qc, voucher = _prepare_returned()

    # 追加一个剖面字段覆盖不到的检查项，复测后仍待补测
    entry, msg = qc_svc.run_action(qc["id"], "更正退回原因", values={"追加检查项": "现场比对"})
    assert entry is not None, msg

    entry, msg = hydro_svc.run_action(hydro["id"], "复测上传", values={
        "凭据号": voucher["凭据号"],
        "盐度剖面": "S2:34.1/34.3",
    })
    assert entry is not None, msg
    view = recheck.voucher_view(voucher)
    assert view["已消解"] == ["盐度"]
    assert view["待补测"] == ["现场比对"]

    # 回执丢失重发 -> 只读拒绝，待补测资格保留
    dup, msg = hydro_svc.run_action(hydro["id"], "复测上传", values={
        "凭据号": voucher["凭据号"],
        "盐度剖面": "S3:35.0",
    })
    assert dup is None
    assert "重复" in msg
    view = recheck.voucher_view(voucher)
    assert view["待补测"] == ["现场比对"], "拒绝重复上传不能改变待补测状态"
    assert voucher["status"] == "已受理"
    assert len(_recheck_orders(voucher["凭据号"])) == 1

    # 复测单上的检查事项数量也不变
    followup = store.find("data_qc", voucher["recheck_qc_id"])
    assert len(followup["check_items"]) == 2


# ============================================================
# 质控员更正退回原因与测量组交回复测并发：双方查到一致结论
# ============================================================
def test_concurrent_correction_and_upload_consistent():
    hydro_svc, qc_svc, hydro, qc, voucher = _prepare_returned()
    errors: list[Exception] = []

    def correct():
        try:
            qc_svc.run_action(qc["id"], "更正退回原因", values={"追加检查项": "温度"})
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    def upload():
        try:
            hydro_svc.run_action(hydro["id"], "复测上传", values={
                "凭据号": voucher["凭据号"],
                "温度剖面": "T2:18.5",
                "盐度剖面": "S2:34.1",
            })
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=correct), threading.Thread(target=upload)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, f"并发操作不应抛异常: {errors}"
    assert voucher["status"] == "已受理"
    assert len(_recheck_orders(voucher["凭据号"])) == 1, "并发下也只受理一份复测单"

    # 内部一致：温度要么进入核销快照被消解，要么作为待补测同步到复测单
    voucher_items = {i["名称"]: i["状态"] for i in voucher["check_items"]}
    followup = store.find("data_qc", voucher["recheck_qc_id"])
    followup_items = {i["名称"]: i["状态"] for i in followup["check_items"]}
    assert voucher_items["盐度"] == "已消解"
    assert "温度" in voucher_items and "温度" in followup_items
    assert voucher_items["温度"] == followup_items["温度"], "双方查到的温度项状态必须一致"

    # 双方查询同一份结论
    view_qc = recheck.voucher_view(recheck.voucher_for_qc(qc["id"]))
    view_hydro = recheck.voucher_view(recheck.voucher_for_hydro(hydro["id"]))
    assert view_qc["已消解"] == view_hydro["已消解"]
    assert view_qc["待补测"] == view_hydro["待补测"]


# ============================================================
# 退回动作失败恢复：重试复用已开立凭据
# ============================================================
def test_return_retry_recovers_same_voucher():
    hydro_svc, qc_svc, hydro, qc, voucher = _prepare_returned()

    # 模拟退回动作失败恢复：清除幂等键后重试
    store.clear_idempotent_key(f"data_qc:{qc['id']}:退回重测")
    entry, msg = qc_svc.run_action(qc["id"], "退回重测", values={"退回原因": "另一个原因"})
    assert entry is not None, "失败恢复重试应返回已开立的凭据"
    assert voucher["凭据号"] in msg
    assert len(store.vouchers()) == 1, "重试不应重复开立凭据"
    assert qc["退回原因"] == "盐度剖面异常，需复测盐度", "最初退回原因不被重试覆盖"
    assert [i["名称"] for i in voucher["check_items"]] == ["盐度"]


# ============================================================
# 第二轮复测：复测单再退回开新轮次
# ============================================================
def test_second_round_recheck():
    hydro_svc, qc_svc, hydro, qc, voucher = _prepare_returned()

    entry, msg = hydro_svc.run_action(hydro["id"], "复测上传", values={
        "凭据号": voucher["凭据号"],
        "盐度剖面": "S2:34.1",
    })
    assert entry is not None, msg
    followup = store.find("data_qc", voucher["recheck_qc_id"])

    # 复测单再退回 -> 第二轮凭据，源剖面是复测剖面
    entry, msg = qc_svc.run_action(followup["id"], "退回重测", values={"退回原因": "温度仍异常"})
    assert entry is not None, msg
    voucher2 = recheck.voucher_issued_by(followup["id"])
    assert voucher2 is not None
    assert voucher2["round"] == 2
    assert voucher2["凭据号"] != voucher["凭据号"]
    assert voucher2["hydro_entry_id"] == followup["source_entry_id"]
    assert [i["名称"] for i in voucher2["check_items"]] == ["温度"]

    recheck_profile = store.find("hydro_measure", followup["source_entry_id"])
    assert recheck_profile["status"] == "数据异常"

    # 第二轮复测上传
    entry, msg = hydro_svc.run_action(recheck_profile["id"], "复测上传", values={
        "凭据号": voucher2["凭据号"],
        "温度剖面": "T3:17.0",
    })
    assert entry is not None, msg
    assert recheck.voucher_view(voucher2)["已消解"] == ["温度"]
    assert len(store.vouchers()) == 2


# ============================================================
# 旧报告只读：复测值不回写旧依据
# ============================================================
def test_old_report_basis_not_rewritten():
    hydro_svc, qc_svc, hydro, qc, voucher = _prepare_returned()
    origin_snapshot = dict(store.find("data_qc", qc["id"]))

    entry, msg = hydro_svc.run_action(hydro["id"], "复测上传", values={
        "凭据号": voucher["凭据号"],
        "温度剖面": "T2:18.5",
        "盐度剖面": "S2:34.1",
    })
    assert entry is not None, msg

    origin = store.find("data_qc", qc["id"])
    for field in ("数据来源", "异常值个数", "质控结论", "退回原因", "source_entry_id", "status"):
        assert origin[field] == origin_snapshot[field], f"旧报告字段 {field} 不应被复测改写"

    old_profile = store.find("hydro_measure", hydro["id"])
    assert old_profile["温度剖面"] != "T2:18.5", "旧剖面数据保持原样"
    assert old_profile["status"] == "数据异常", "旧剖面保留异常结论"
