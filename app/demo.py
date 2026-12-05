"""标准演示剧本：对开、单线争用、旧回执重交。

网页的“一键演示”按钮在浏览器里逐拍调用同一套 HTTP API 以呈现动画；
这里的剧本供自测脚本、curl 冒烟与 ``POST /api/demo/<name>`` 复用，
所有步骤都经过 RailwayService 的真实占用核对，不做任何旁路。
"""
from __future__ import annotations

from typing import Any, Callable

from .railway import ConflictError, RailwayService


def _record(steps: list[dict[str, Any]], name: str, fn: Callable[[], Any]) -> Any:
    try:
        data = fn()
        steps.append({"name": name, "ok": True, "data": _brief(data)})
        return data
    except ConflictError as exc:
        steps.append({
            "name": name, "ok": False, "reason": exc.reason,
            "message": str(exc), "blockers": exc.blockers,
        })
        return None
    except Exception as exc:  # 剧本中任何意外都记录为步骤失败，便于演示排障
        steps.append({"name": name, "ok": False, "message": f"{type(exc).__name__}: {exc}"})
        return None


def _brief(data: Any) -> Any:
    if isinstance(data, dict) and "token_no" in data:
        return {"token_no": data["token_no"], "receipt_no": data.get("receipt_no"),
                "status": data.get("status"), "route_text": data.get("route_text")}
    if isinstance(data, dict) and "receipt" in data:
        return {"changed": data.get("changed"), "idempotent": data.get("idempotent"),
                "receipt": data.get("receipt")}
    return data


def run_opposing(svc: RailwayService) -> dict[str, Any]:
    """对开全流程：两端各发会让段牌 → 到达 M1/M2 会让 → 换领对向段 → 交换终点。"""
    svc.reset()
    steps: list[dict[str, Any]] = []

    a1 = _record(steps, "① 西端 T01 领牌：W1 → 西单线 → 会让一股 M1",
                 lambda: svc.issue_token("T01", "M1"))
    b1 = _record(steps, "② 东端 T03 同时领牌核对：E1 → 东单线 → 会让二股 M2",
                 lambda: svc.issue_token("T03", "M2"))
    if a1:
        _record(steps, "③ T01 凭当前牌确认整车到达 M1，腾出 W1 与西单线",
                lambda: svc.confirm_arrival(a1["token_no"]))
    if b1:
        _record(steps, "④ T03 凭当前牌确认整车到达 M2，腾出 E1 与东单线（两车在两股会让）",
                lambda: svc.confirm_arrival(b1["token_no"]))
    a2 = _record(steps, "⑤ T01 在 M1 换领：M1 → 东单线 → 东端二股 E2",
                 lambda: svc.issue_token("T01", "E2"))
    b2 = _record(steps, "⑥ T03 在 M2 换领：M2 → 西单线 → 西端一股 W1",
                 lambda: svc.issue_token("T03", "W1"))
    if a2:
        _record(steps, "⑦ T01 确认到达 E2，停靠位成为下一程起点",
                lambda: svc.confirm_arrival(a2["token_no"]))
    if b2:
        _record(steps, "⑧ T03 确认到达 W1，完成两端对开换端",
                lambda: svc.confirm_arrival(b2["token_no"]))

    return {"name": "opposing", "title": "两端对开 + 会让站换领",
            "steps": steps, "final_snapshot": svc.snapshot()}


def run_contention(svc: RailwayService) -> dict[str, Any]:
    """争用单线/会让股：第一张牌占用 SW 后，第二张同方向牌必须被提示等待。"""
    svc.reset()
    steps: list[dict[str, Any]] = []

    first = _record(steps, "① T01（W1）领牌 W1→M1，锁定 W1/西单线 SW/M1",
                    lambda: svc.issue_token("T01", "M1"))
    _record(steps, "② T02（W2）领牌 W2→M2：与①争用西单线 SW，应拒绝并提示等待",
            lambda: svc.issue_token("T02", "M2"))
    _record(steps, "③ T03（E1）领牌 E1→M1：与①争用会让一股 M1，应拒绝并提示等待",
            lambda: svc.issue_token("T03", "M1"))
    if first:
        _record(steps, "④ T01 确认到达 M1 腾轨后，T02 再领 W2→M2 应成功",
                lambda: svc.confirm_arrival(first["token_no"]))
        _record(steps, "⑤ 腾轨后 T02 重新领牌 W2→M2 成功",
                lambda: svc.issue_token("T02", "M2"))

    return {"name": "contention", "title": "单线争用与等待提示",
            "steps": steps, "final_snapshot": svc.snapshot()}


def run_receipt(svc: RailwayService) -> dict[str, Any]:
    """旧回执重交：完成一程后多次重交回执/牌号、重复确认，车位占用始终照旧。"""
    svc.reset()
    steps: list[dict[str, Any]] = []

    tok = _record(steps, "① T01 领牌 W1→M1", lambda: svc.issue_token("T01", "M1"))
    arrived = None
    if tok:
        arrived = _record(steps, "② 凭当前牌确认整车到达 M1，取得到达回执",
                          lambda: svc.confirm_arrival(tok["token_no"]))
    snap_after_arrival = svc.snapshot()
    receipt_no = arrived["receipt"]["receipt_no"] if arrived else None

    if receipt_no:
        _record(steps, f"③ 重交旧回执 {receipt_no}（第 1 次）",
               lambda: svc.resubmit_receipt(receipt_no))
        _record(steps, f"④ 重交旧回执 {receipt_no}（第 2 次）",
               lambda: svc.resubmit_receipt(receipt_no))
        _record(steps, f"⑤ 用旧通行牌号 {tok['token_no']} 重交核对",
               lambda: svc.resubmit_receipt(tok["token_no"]))
        _record(steps, "⑥ 对同一牌再次提交到达确认（幂等）",
               lambda: svc.confirm_arrival(tok["token_no"]))

    snap_after = svc.snapshot()
    unchanged = snap_after_arrival == snap_after
    steps.append({
        "name": "⑦ 核对重交前后车位与占用快照",
        "ok": unchanged,
        "data": {"before": snap_after_arrival, "after": snap_after},
    })
    return {"name": "receipt", "title": "旧回执重交幂等核对",
            "steps": steps, "unchanged": unchanged,
            "snapshot_before": snap_after_arrival, "snapshot_after": snap_after}
