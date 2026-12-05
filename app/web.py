"""HTTP 路由：调度台页面、牌面打印页与 JSON API。"""
from __future__ import annotations

from flask import Blueprint, current_app, jsonify, render_template, request

from . import demo as demo_scripts
from .railway import (
    ConflictError,
    RailwayNotFound,
    RailwayService,
    ValidationError,
)

bp = Blueprint("main", __name__)

DEMO_FUNCS = {
    "opposing": demo_scripts.run_opposing,
    "contention": demo_scripts.run_contention,
    "receipt": demo_scripts.run_receipt,
}


def svc() -> RailwayService:
    return current_app.extensions["railway_service"]


# ---------------------------------------------------------------------------
# 页面
# ---------------------------------------------------------------------------

@bp.get("/")
def index():
    return render_template("index.html")


@bp.get("/plate/<token_no>")
def plate(token_no: str):
    token = svc().get_token(token_no)
    if token is None:
        return render_template("plate.html", token=None, token_no=token_no), 404
    return render_template("plate.html", token=token, token_no=token_no)


@bp.get("/healthz")
def healthz():
    return jsonify({"ok": True, "service": "miniature-railway-token"})


# ---------------------------------------------------------------------------
# JSON API
# ---------------------------------------------------------------------------

@bp.get("/api/state")
def api_state():
    return jsonify(svc().board())


@bp.post("/api/tokens")
def api_issue_token():
    data = request.get_json(silent=True) or {}
    train_code = (data.get("train_code") or "").strip()
    destination_code = (data.get("destination_code") or "").strip()
    meeting_code = (data.get("meeting_code") or "").strip() or None
    try:
        token = svc().issue_token(train_code, destination_code, meeting_code)
    except ValidationError as exc:
        return jsonify({"ok": False, "error": "invalid", "message": str(exc)}), 400
    except RailwayNotFound as exc:
        return jsonify({"ok": False, "error": "not_found", "message": str(exc)}), 404
    except ConflictError as exc:
        return jsonify({
            "ok": False,
            "error": "conflict",
            "reason": exc.reason,
            "message": str(exc),
            "blockers": exc.blockers,
        }), 409
    return jsonify({
        "ok": True,
        "token": token,
        "message": f"已发牌 {token['token_no']}：{token['train_name']} "
                   f"{token['route_text']}。发牌后起点、所经轨道与停靠位已锁定留存。",
    }), 201


@bp.post("/api/tokens/<token_no>/arrive")
def api_arrive(token_no: str):
    try:
        result = svc().confirm_arrival(token_no)
    except RailwayNotFound as exc:
        return jsonify({"ok": False, "error": "not_found", "message": str(exc)}), 404
    except ValidationError as exc:
        return jsonify({"ok": False, "error": "invalid", "message": str(exc)}), 400
    return jsonify({"ok": True, **result})


@bp.post("/api/receipts/resubmit")
def api_resubmit_receipt():
    data = request.get_json(silent=True) or {}
    key = (data.get("key") or data.get("receipt_no") or "").strip()
    try:
        result = svc().resubmit_receipt(key)
    except ValidationError as exc:
        return jsonify({"ok": False, "error": "invalid", "message": str(exc)}), 400
    except RailwayNotFound as exc:
        return jsonify({"ok": False, "error": "not_found", "message": str(exc)}), 404
    return jsonify(result)


@bp.post("/api/admin/reset")
def api_reset():
    info = svc().reset()
    return jsonify({"ok": True, "reset": info, "board": svc().board()})


@bp.post("/api/demo/<name>")
def api_demo(name: str):
    func = DEMO_FUNCS.get(name)
    if func is None:
        return jsonify({"ok": False, "error": "unknown_demo",
                        "message": f"未知演示剧本：{name}"}), 404
    result = func(svc())
    return jsonify({"ok": True, "demo": name, "result": result})
