"""微缩铁路展通行牌领域服务。

物理布局（8 条轨道资源，每条容量 1）::

    西端停车轨 W1/W2 ┐
                     ├─ 西单线 SW ──┬─ 会让一股 M1 ─┐
    西端停车轨 W1/W2 ┘             └─ 会让二股 M2 ─┴─ 东单线 SE ─┬─ 东端停车轨 E1
                                                                 └─ 东端停车轨 E2

* 停车轨 W1/W2/E1/E2 是列车车位；M1/M2 是会让站两股，也可作为换领段的停靠位。
* SW / SE 是两段单线区间，同一时间各只允许一张牌占用。
* 一张牌锁定径路上的全部资源（起点 + 所经轨道 + 停靠位），在途期间持续有效。
* 凭当前牌确认整车到达后：起点与沿途轨道释放；停靠位写入 ``trains.position``，
  成为下一程的起点。旧回执重复提交只做核对，不产生任何车位/占用变更。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from .db import connect

# ---------------------------------------------------------------------------
# 轨道目录
# ---------------------------------------------------------------------------

TRACK_ORDER = ["W1", "W2", "SW", "M1", "M2", "SE", "E1", "E2"]

CATALOG: dict[str, dict[str, str]] = {
    "W1": {"name": "西端一股停车轨", "kind": "parking", "end": "west", "short": "西一"},
    "W2": {"name": "西端二股停车轨", "kind": "parking", "end": "west", "short": "西二"},
    "SW": {"name": "西单线区间", "kind": "single", "end": "west", "short": "西单线"},
    "M1": {"name": "会让站一股", "kind": "passing", "end": "middle", "short": "会一"},
    "M2": {"name": "会让站二股", "kind": "passing", "end": "middle", "short": "会二"},
    "SE": {"name": "东单线区间", "kind": "single", "end": "east", "short": "东单线"},
    "E1": {"name": "东端一股停车轨", "kind": "parking", "end": "east", "short": "东一"},
    "E2": {"name": "东端二股停车轨", "kind": "parking", "end": "east", "short": "东二"},
}

WEST_PARK = ("W1", "W2")
EAST_PARK = ("E1", "E2")
MIDDLE_TRACKS = ("M1", "M2")

MODE_LABELS = {
    "WM": "西端 → 会让站（换领段）",
    "EM": "东端 → 会让站（换领段）",
    "MW": "会让站 → 西端（换领段）",
    "ME": "会让站 → 东端（换领段）",
    "WE": "西端 → 东端（直达牌）",
    "EW": "东端 → 西端（直达牌）",
}

# 牌簿归档窗口：已到达的牌只展示最近确认的 100 张（在途牌不受此限）。
ARRIVED_WINDOW = 100


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------

class RailwayError(Exception):
    """领域错误基类。"""


class ValidationError(RailwayError):
    """请求参数/径路不合法（HTTP 400）。"""


class RailwayNotFound(RailwayError):
    """牌/回执/列车不存在（HTTP 404）。"""


class ConflictError(RailwayError):
    """占用冲突或同车已有在途牌（HTTP 409，提示等待）。"""

    def __init__(self, message: str, blockers: list[dict[str, Any]] | None = None,
                 reason: str = "RESOURCE_CONFLICT"):
        super().__init__(message)
        self.blockers = blockers or []
        self.reason = reason


# ---------------------------------------------------------------------------
# 径路规划
# ---------------------------------------------------------------------------

class RouteError(ValueError):
    pass


def _route(mode: str, direction: str, codes: list[str], destination: str,
           meeting: str | None) -> dict[str, Any]:
    return {
        "mode": mode,                 # direct | leg
        "direction": direction,       # WE/EW/WM/MW/EM/ME
        "mode_label": MODE_LABELS[direction],
        "codes": codes,
        "origin": codes[0],
        "destination": destination,
        "meeting": meeting,
    }


def plan_route(origin: str, destination: str, meeting: str | None = None) -> dict[str, Any]:
    """按固定拓扑计算一程的有序轨道编码。

    直达程需要指定（或由调用方尝试分配）会让股 ``meeting``；
    换领段的会让股就是其起点或终点 M1/M2。
    """
    if origin not in CATALOG or destination not in CATALOG:
        raise RouteError("轨道编码不在线路目录中")
    if origin == destination:
        raise RouteError("起点与终点是同一股道，无需领牌")

    if origin in WEST_PARK and destination in MIDDLE_TRACKS:
        return _route("leg", "WM", [origin, "SW", destination], destination, destination)
    if origin in EAST_PARK and destination in MIDDLE_TRACKS:
        return _route("leg", "EM", [origin, "SE", destination], destination, destination)
    if origin in MIDDLE_TRACKS and destination in WEST_PARK:
        return _route("leg", "MW", [origin, "SW", destination], destination, origin)
    if origin in MIDDLE_TRACKS and destination in EAST_PARK:
        return _route("leg", "ME", [origin, "SE", destination], destination, origin)

    if origin in WEST_PARK and destination in EAST_PARK:
        m = meeting or "M1"
        if m not in MIDDLE_TRACKS:
            raise RouteError("直达程必须指定会让站一股或二股")
        return _route("direct", "WE", [origin, "SW", m, "SE", destination], destination, m)
    if origin in EAST_PARK and destination in WEST_PARK:
        m = meeting or "M1"
        if m not in MIDDLE_TRACKS:
            raise RouteError("直达程必须指定会让站一股或二股")
        return _route("direct", "EW", [origin, "SE", m, "SW", destination], destination, m)

    raise RouteError(
        f"径路不通：{CATALOG[origin]['name']} 与 {CATALOG[destination]['name']} 之间"
        "需经停车轨—单线—会让站—单线—停车轨的固定连接"
    )


def route_options(position: str) -> list[dict[str, str]]:
    """给定列车当前车位，列出可领牌的全部终点（换领段 + 直达）。"""
    if position in WEST_PARK:
        pairs = [("M1", "leg"), ("M2", "leg"), ("E1", "direct"), ("E2", "direct")]
    elif position in EAST_PARK:
        pairs = [("M1", "leg"), ("M2", "leg"), ("W1", "direct"), ("W2", "direct")]
    elif position in MIDDLE_TRACKS:
        pairs = [("W1", "leg"), ("W2", "leg"), ("E1", "leg"), ("E2", "leg")]
    else:  # pragma: no cover - 数据约束保证不会发生
        return []
    return [{"destination_code": d, "kind_hint": k} for d, k in pairs]


def route_text(codes: list[str], destination: str) -> str:
    return " → ".join(CATALOG[c]["name"] for c in codes) + f"；停靠：{CATALOG[destination]['name']}"


# ---------------------------------------------------------------------------
# 占用核对
# ---------------------------------------------------------------------------

def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def occupancy_map(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """汇总当前资源占用：列车在位（trains.position）+ 在途牌锁定。

    同一资源若两者同时指向同一列车（发牌瞬间的起点），以在途牌信息覆盖，
    但保留 ``train_code`` 供“本车自身起点不算冲突”判断。
    """
    occ: dict[str, dict[str, Any]] = {}
    for t in conn.execute("SELECT code, name, position FROM trains"):
        occ[t["position"]] = {
            "holder_type": "train",
            "holder_code": t["code"],
            "holder_label": f"{t['name']} 停在{CATALOG[t['position']]['name']}",
            "train_code": t["code"],
        }
    for tk in conn.execute("SELECT token_no, train_code, resources_json FROM tokens WHERE status='active'"):
        for code in json.loads(tk["resources_json"]):
            occ[code] = {
                "holder_type": "token",
                "holder_code": tk["token_no"],
                "holder_label": f"通行牌 {tk['token_no']}（{tk['train_code']}）在途锁定",
                "token_no": tk["token_no"],
                "train_code": tk["train_code"],
            }
    return occ


def find_blockers(codes: list[str], occ: dict[str, dict[str, Any]],
                  train_code: str) -> list[dict[str, Any]]:
    """返回径路中被“别的列车/牌”占用的资源清单。本车当前车位（起点）放行。"""
    blockers: list[dict[str, Any]] = []
    for code in codes:
        holder = occ.get(code)
        if holder is None or holder.get("train_code") == train_code:
            continue
        item: dict[str, Any] = {
            "code": code,
            "name": CATALOG[code]["name"],
            "kind": CATALOG[code]["kind"],
            "end": CATALOG[code]["end"],
        }
        for key in ("holder_type", "holder_code", "holder_label", "token_no", "train_code"):
            if key in holder:
                item[key] = holder[key]
        blockers.append(item)
    return blockers


def build_conflict_message(blockers: list[dict[str, Any]]) -> str:
    detail = "；".join(f"「{b['name']}」{b['holder_label']}" for b in blockers)
    single_conflict = any(b["kind"] == "single" for b in blockers)
    if single_conflict:
        tail = "单线区间同一时间只放行一列车，请提示展台人员等待在途牌到达、腾出单线后再领牌。"
    else:
        tail = "请等待相关在途牌确认整车到达、或停靠位腾空后再领牌。"
    return f"占用核对未通过，本程暂不能发牌：{detail}。{tail}"


def add_event(conn: sqlite3.Connection, action: str, token_no: str | None = None,
              train_code: str | None = None, detail: dict[str, Any] | None = None) -> None:
    conn.execute(
        "INSERT INTO events(action, token_no, train_code, detail_json) VALUES (?,?,?,?)",
        (action, token_no, train_code,
         json.dumps(detail or {}, ensure_ascii=False)),
    )


def token_dict(row: sqlite3.Row) -> dict[str, Any]:
    """把 tokens 联表行序列化为前端/API 使用的牌面字典。"""
    codes = json.loads(row["route_json"])
    return {
        "id": row["id"],
        "token_no": row["token_no"],
        "receipt_no": row["receipt_no"],
        "train_code": row["train_code"],
        "train_name": row["train_name"] if "train_name" in row.keys() else row["train_code"],
        "mode": row["mode"],
        "leg_dir": row["leg_dir"],
        "mode_label": row["mode_label"],
        "origin_code": row["origin_code"],
        "origin_name": row["origin_name"] if "origin_name" in row.keys() else CATALOG[row["origin_code"]]["name"],
        "destination_code": row["destination_code"],
        "destination_name": row["destination_name"] if "destination_name" in row.keys() else CATALOG[row["destination_code"]]["name"],
        "meeting_code": row["meeting_code"],
        "meeting_name": CATALOG[row["meeting_code"]]["name"] if row["meeting_code"] else None,
        "route": codes,
        "route_names": [CATALOG[c]["name"] for c in codes],
        "route_text": route_text(codes, row["destination_code"]),
        "resources": json.loads(row["resources_json"]),
        "status": row["status"],
        "status_label": "在途" if row["status"] == "active" else "已到达（回执已归档）",
        "issued_at": row["issued_at"],
        "arrived_at": row["arrived_at"],
        "arrived_seq": row["arrived_seq"] if "arrived_seq" in row.keys() else None,
    }


TOKEN_SELECT = """
SELECT tk.*, tr.name AS train_name,
       o.name AS origin_name, d.name AS destination_name, m.name AS meeting_name
FROM tokens tk
JOIN trains tr ON tr.code = tk.train_code
JOIN tracks o ON o.code = tk.origin_code
JOIN tracks d ON d.code = tk.destination_code
LEFT JOIN tracks m ON m.code = tk.meeting_code
"""


# ---------------------------------------------------------------------------
# 服务
# ---------------------------------------------------------------------------

class RailwayService:
    """通行牌业务服务；所有方法都通过 SQLite 短事务完成。"""

    def __init__(self, db_path: str):
        self.db_path = str(db_path)

    # ----- 读模型 -----------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        """车位与占用快照（旧回执重交前后对比用）。"""
        conn = connect(self.db_path)
        try:
            positions = {r["code"]: r["position"]
                         for r in conn.execute("SELECT code, position FROM trains ORDER BY code")}
            active = [token_dict(r) for r in conn.execute(
                TOKEN_SELECT + " WHERE tk.status='active' ORDER BY tk.id")]
            resources = sorted({c for t in active for c in t["resources"]})
            return {
                "positions": positions,
                "active_token_nos": [t["token_no"] for t in active],
                "active_resources": resources,
            }
        finally:
            conn.close()

    def board(self) -> dict[str, Any]:
        """调度台读模型：牌簿、车位、轨道占用来自**同一条读事务快照**。

        SQLite 默认的 deferred 读事务在第一次读时取得快照；WAL 模式下整段读取
        看到同一版本的数据，因此刚确认到达的牌不会出现“牌簿已归档、车位仍是起点”
        或“同一张牌既在途又在归档”的撕裂画面。
        """
        conn = connect(self.db_path)
        try:
            # 显式读事务：固定快照，期间其他连接的到达确认/发牌不会插入读取间隙
            conn.execute("BEGIN")
            occ = occupancy_map(conn)
            tracks = []
            for code in TRACK_ORDER:
                meta = CATALOG[code]
                tracks.append({
                    "code": code,
                    "name": meta["name"],
                    "short": meta["short"],
                    "kind": meta["kind"],
                    "end": meta["end"],
                    "occupant": occ.get(code),
                })

            trains = []
            for r in conn.execute("SELECT * FROM trains ORDER BY code"):
                trains.append({
                    "code": r["code"],
                    "name": r["name"],
                    "position": r["position"],
                    "position_name": CATALOG[r["position"]]["name"],
                })

            # 在途牌全部显示；已到达的归档只显示最近确认的 100 张，
            # 最新确认在前，同一秒也按确认次序（arrived_seq，旧数据按 id 回填）排序。
            # 排序键用 COALESCE 兼容极旧库中尚未回填的行。
            tokens = [token_dict(r) for r in conn.execute(
                TOKEN_SELECT + """
                WHERE tk.status='active'
                   OR tk.id IN (
                       SELECT a.id FROM tokens a
                       WHERE a.status='arrived'
                       ORDER BY COALESCE(a.arrived_seq, a.id) DESC, a.id DESC
                       LIMIT 100)
                ORDER BY CASE tk.status WHEN 'active' THEN 0 ELSE 1 END,
                         COALESCE(tk.arrived_seq, tk.id) DESC, tk.id DESC
                """)]

            events = []
            for r in conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT 30"):
                events.append({
                    "id": r["id"], "ts": r["ts"], "action": r["action"],
                    "token_no": r["token_no"], "train_code": r["train_code"],
                    "detail": json.loads(r["detail_json"] or "{}"),
                })

            choices: dict[str, list[dict[str, Any]]] = {}
            for t in trains:
                choices[t["code"]] = self._choices_for(conn, t["position"], occ)

            conn.commit()
            return {
                "ok": True,
                "now": now_str(),
                "tracks": tracks,
                "trains": trains,
                "tokens": tokens,
                "token_counts": {
                    "listed": len(tokens),
                    "active": sum(1 for t in tokens if t["status"] == "active"),
                    "arrived_listed": sum(1 for t in tokens if t["status"] == "arrived"),
                    "arrived_limit": ARRIVED_WINDOW,
                },
                "events": events,
                "choices": choices,
            }
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _choices_for(self, conn: sqlite3.Connection, position: str,
                      occ: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        result = []
        for opt in route_options(position):
            dest = opt["destination_code"]
            if position in WEST_PARK and dest in EAST_PARK:
                candidates = [plan_route(position, dest, m) for m in MIDDLE_TRACKS]
            elif position in EAST_PARK and dest in WEST_PARK:
                candidates = [plan_route(position, dest, m) for m in MIDDLE_TRACKS]
            else:
                candidates = [plan_route(position, dest)]

            evaluated = [(r, find_blockers(r["codes"], occ, _train_code_at(conn, position)))
                         for r in candidates]
            free = [(r, bl) for r, bl in evaluated if not bl]
            if free:
                route, blockers = free[0]
                preview_blockers: list[dict[str, Any]] = []
            else:
                route = candidates[0]
                seen: set[str] = set()
                preview_blockers = []
                for _, bl in evaluated:
                    for b in bl:
                        if b["code"] not in seen:
                            seen.add(b["code"])
                            preview_blockers.append(b)
            result.append({
                "destination_code": dest,
                "destination_name": CATALOG[dest]["name"],
                "mode": route["mode"],
                "direction": route["direction"],
                "mode_label": route["mode_label"],
                "route": route["codes"],
                "route_names": route["route_names"] if "route_names" in route else [CATALOG[c]["name"] for c in route["codes"]],
                "route_text": route_text(route["codes"], dest),
                "meeting_code": route["meeting"],
                "blockers": preview_blockers,
                "available": not preview_blockers,
            })
        return result

    # ----- 写模型 -----------------------------------------------------------

    def issue_token(self, train_code: str, destination_code: str,
                    meeting_code: str | None = None) -> dict[str, Any]:
        """领牌：核对同车在途牌与全部资源占用，通过后发牌并锁定径路。"""
        conn = connect(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            train = conn.execute("SELECT * FROM trains WHERE code=?", (train_code,)).fetchone()
            if train is None:
                raise RailwayNotFound(f"列车 {train_code} 不在展位列车名册中")

            active = conn.execute(
                "SELECT token_no FROM tokens WHERE train_code=? AND status='active'",
                (train_code,),
            ).fetchone()
            if active is not None:
                raise ConflictError(
                    f"{train['name']} 已有在途牌 {active['token_no']}：同一列车只能有一张在途牌。"
                    "请凭当前牌确认整车到达，或先在牌簿中处理该牌。",
                    blockers=[{
                        "code": train["position"],
                        "name": CATALOG[train["position"]]["name"],
                        "kind": CATALOG[train["position"]]["kind"],
                        "end": CATALOG[train["position"]]["end"],
                        "holder_type": "token",
                        "holder_code": active["token_no"],
                        "holder_label": f"在途牌 {active['token_no']} 尚未销牌",
                        "token_no": active["token_no"],
                        "train_code": train_code,
                    }],
                    reason="TRAIN_HAS_ACTIVE_TOKEN",
                )

            origin = train["position"]
            if destination_code not in CATALOG:
                raise ValidationError(f"终点轨道编码 {destination_code} 不存在")
            if destination_code == origin:
                raise ValidationError("终点与列车当前车位相同，请选择另一股道")

            # 构造候选径路（直达可在 M1/M2 中尝试分配）
            if (origin in WEST_PARK and destination_code in EAST_PARK) or \
               (origin in EAST_PARK and destination_code in WEST_PARK):
                meetings = [meeting_code] if meeting_code else list(MIDDLE_TRACKS)
                if meeting_code is not None and meeting_code not in MIDDLE_TRACKS:
                    raise ValidationError("直达程的会让股只能是 M1（会让站一股）或 M2（会让站二股）")
                candidates = [plan_route(origin, destination_code, m) for m in meetings]
            else:
                if meeting_code is not None:
                    raise ValidationError("换领段的会让股由终点/起点决定，无需另行指定")
                candidates = [plan_route(origin, destination_code)]

            occ = occupancy_map(conn)
            chosen: dict[str, Any] | None = None
            merged_blockers: list[dict[str, Any]] = []
            seen_codes: set[str] = set()
            for route in candidates:
                blockers = find_blockers(route["codes"], occ, train_code)
                if not blockers:
                    chosen = route
                    break
                for b in blockers:
                    if b["code"] not in seen_codes:
                        seen_codes.add(b["code"])
                        merged_blockers.append(b)

            if chosen is None:
                raise ConflictError(build_conflict_message(merged_blockers),
                                    blockers=merged_blockers, reason="RESOURCE_CONFLICT")

            day = datetime.now().strftime("%Y%m%d")
            seq = conn.execute(
                "SELECT COUNT(*) AS c FROM tokens WHERE token_no LIKE ?",
                (f"TP-{day}-%",),
            ).fetchone()["c"] + 1
            token_no = f"TP-{day}-{seq:04d}"
            receipt_no = f"RC-{day}-{seq:04d}"
            issued_at = now_str()

            cur = conn.execute(
                """
                INSERT INTO tokens(
                    token_no, receipt_no, train_code, mode, leg_dir, mode_label,
                    origin_code, destination_code, meeting_code,
                    route_json, resources_json, status, seq, issued_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?, 'active', ?, ?)
                """,
                (
                    token_no, receipt_no, train_code, chosen["mode"], chosen["direction"],
                    chosen["mode_label"], chosen["origin"], chosen["destination"], chosen["meeting"],
                    json.dumps(chosen["codes"], ensure_ascii=False),
                    json.dumps(chosen["codes"], ensure_ascii=False),
                    seq, issued_at,
                ),
            )
            add_event(conn, "issue", token_no, train_code, {
                "mode": chosen["mode"], "direction": chosen["direction"],
                "route": chosen["codes"], "destination": chosen["destination"],
            })
            conn.commit()

            row = conn.execute(TOKEN_SELECT + " WHERE tk.id=?", (cur.lastrowid,)).fetchone()
            return token_dict(row)
        except ConflictError:
            conn.rollback()
            raise
        except ValidationError:
            conn.rollback()
            raise
        except RailwayNotFound:
            conn.rollback()
            raise
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            # 部分唯一索引 ux_tokens_active_train 兜底：并发下同车第二张在途牌
            raise ConflictError(
                "并发发牌被数据库约束拦截：同一列车已有在途牌。",
                blockers=[], reason="TRAIN_HAS_ACTIVE_TOKEN",
            ) from exc
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def confirm_arrival(self, token_no: str) -> dict[str, Any]:
        """凭当前牌确认整车到达（幂等：重复确认/重交旧牌不重复释放）。"""
        token_no = (token_no or "").strip()
        if not token_no:
            raise ValidationError("缺少通行牌号")
        conn = connect(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(TOKEN_SELECT + " WHERE tk.token_no=?", (token_no,)).fetchone()
            if row is None:
                raise RailwayNotFound(f"通行牌 {token_no} 不存在")

            if row["status"] == "arrived":
                add_event(conn, "arrive_replay", token_no, row["train_code"],
                          {"idempotent": True, "note": "重复确认到达，状态不变"})
                conn.commit()
                return {
                    "changed": False,
                    "idempotent": True,
                    "token": token_dict(row),
                    "receipt": self._receipt_dict(row),
                    "message": (f"通行牌 {token_no} 此前已确认整车到达（{row['arrived_at']}），"
                                "回执已归档；本次为重复提交，起点与沿途占用维持原状。"),
                }

            arrived_at = now_str()
            # 同一秒内多张牌也按“确认先后”排序：事务内取单调递增序号
            arrived_seq = conn.execute(
                "SELECT COALESCE(MAX(arrived_seq), 0) + 1 AS n FROM tokens"
            ).fetchone()["n"]
            conn.execute(
                "UPDATE tokens SET status='arrived', arrived_at=?, arrived_seq=? WHERE id=?",
                (arrived_at, arrived_seq, row["id"]))
            # 停靠位成为下一程的起点（列车车位落到终点股道）
            conn.execute("UPDATE trains SET position=? WHERE code=?",
                         (row["destination_code"], row["train_code"]))
            add_event(conn, "arrive", token_no, row["train_code"], {
                "released": [row["origin_code"]] + [
                    c for c in json.loads(row["route_json"])
                    if c not in (row["origin_code"], row["destination_code"])
                ],
                "new_position": row["destination_code"],
            })
            conn.commit()

            fresh = conn.execute(TOKEN_SELECT + " WHERE tk.id=?", (row["id"],)).fetchone()
            tok = token_dict(fresh)
            return {
                "changed": True,
                "idempotent": False,
                "token": tok,
                "receipt": self._receipt_dict(fresh),
                "message": (f"已凭牌 {token_no} 确认{tok['train_name']}整车到达{tok['destination_name']}："
                            f"起点 {tok['origin_name']} 与沿途轨道已腾出，"
                            f"{tok['destination_name']} 现为该列车下一程起点，可在此换领新牌。"),
            }
        except (ConflictError, ValidationError, RailwayNotFound):
            conn.rollback()
            raise
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def resubmit_receipt(self, key: str) -> dict[str, Any]:
        """重交旧回执：按回执号或牌号查找，只核对、不改车位与占用。"""
        key = (key or "").strip()
        if not key:
            raise ValidationError("请输入回执号（RC-…）或通行牌号（TP-…）")
        conn = connect(self.db_path)
        receipt_view: dict[str, Any] | None = None
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                TOKEN_SELECT + " WHERE tk.token_no=? OR tk.receipt_no=?", (key, key),
            ).fetchone()
            if row is None:
                raise RailwayNotFound(f"未找到牌号或回执号为「{key}」的记录")

            tok = token_dict(row)
            receipt_view = self._receipt_dict(row)
            if row["status"] == "active":
                add_event(conn, "receipt_resubmit_active", row["token_no"], row["train_code"],
                          {"key": key})
                conn.commit()
                return {
                    "ok": True,
                    "unchanged": True,
                    "state": "active",
                    "token": tok,
                    "message": (f"「{key}」对应的通行牌 {row['token_no']} 仍在途，尚未产生到达回执；"
                                "请在列车整车到达后使用「确认整车到达」。车位与占用未改动。"),
                }

            add_event(conn, "receipt_resubmit", row["token_no"], row["train_code"],
                      {"key": key, "receipt_no": row["receipt_no"]})
            conn.commit()
        except (ValidationError, RailwayNotFound):
            conn.rollback()
            raise
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

        snap = self.snapshot()
        return {
            "ok": True,
            "unchanged": True,
            "state": "arrived",
            "token": tok,
            "receipt": receipt_view,
            "positions": snap["positions"],
            "active_resources": snap["active_resources"],
            "active_token_nos": snap["active_token_nos"],
            "message": (f"旧回执 {row['receipt_no']}（牌 {row['token_no']}）已重交核对："
                        f"该程已于 {row['arrived_at']} 确认到达，车位与占用照旧，"
                        "系统不会重复腾轨或移动列车。"),
        }

    def get_token(self, token_no: str) -> dict[str, Any] | None:
        """按通行牌号取牌面（打印牌页用）。"""
        conn = connect(self.db_path)
        try:
            row = conn.execute(TOKEN_SELECT + " WHERE tk.token_no=?", (token_no,)).fetchone()
            return token_dict(row) if row else None
        finally:
            conn.close()

    def reset(self) -> dict[str, Any]:
        from .db import reset_database
        return reset_database(self.db_path)

    @staticmethod
    def _receipt_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "receipt_no": row["receipt_no"],
            "token_no": row["token_no"],
            "train_code": row["train_code"],
            "arrived_at": row["arrived_at"],
            "destination_code": row["destination_code"],
            "destination_name": CATALOG[row["destination_code"]]["name"],
        }


def _train_code_at(conn: sqlite3.Connection, position: str) -> str:
    row = conn.execute("SELECT code FROM trains WHERE position=?", (position,)).fetchone()
    return row["code"] if row else ""
