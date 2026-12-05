#!/usr/bin/env python3
"""对运行中的 Flask 服务做 HTTP 冒烟：对开流程、单线争用、两端并发领牌、旧回执重交。

仅用标准库；用法：python3 scripts/http_smoke.py [BASE_URL]
"""
import json
import sys
import threading
import urllib.error
import urllib.request

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8000"
failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "PASS" if cond else "FAIL"
    print(f"[{mark}] {label}" + (f" -- {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(label)


def request(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body or {}).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        except Exception:
            return exc.code, {}


def issue(train: str, dest: str) -> tuple[int, dict]:
    return request("POST", "/api/tokens", {"train_code": train, "destination_code": dest})


def arrive(no: str) -> tuple[int, dict]:
    return request("POST", f"/api/tokens/{no}/arrive", {})


def state_snapshot() -> dict:
    _, st = request("GET", "/api/state")
    positions = {t["code"]: t["position"] for t in st["trains"]}
    active = sorted(t["token_no"] for t in st["tokens"] if t["status"] == "active")
    resources = sorted({c for t in st["tokens"] if t["status"] == "active" for c in t["route"]})
    return {"positions": positions, "active": active, "resources": resources}


def main() -> int:
    status, health = request("GET", "/healthz")
    check(status == 200 and health.get("ok") is True, "healthz")

    request("POST", "/api/admin/reset", {})

    # --- 1. 两端同时领牌争用同一会让股：必须一成一败 ---
    barrier = threading.Barrier(2)
    outcomes: list[tuple[int, dict]] = []
    lock = threading.Lock()

    def race(train, dest):
        barrier.wait()
        code, payload = issue(train, dest)
        with lock:
            outcomes.append((code, payload))

    threads = [
        threading.Thread(target=race, args=("T01", "M1")),
        threading.Thread(target=race, args=("T03", "M1")),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    codes = sorted(c for c, _ in outcomes)
    check(codes == [201, 409], f"并发争用 M1 返回 201/409（实际 {codes}）", str(outcomes))
    loser = next((p for c, p in outcomes if c == 409), {})
    check(any(b.get("code") == "M1" for b in loser.get("blockers", [])),
          "并发失败者的冲突清单点名 M1", json.dumps(loser.get("blockers"), ensure_ascii=False))
    snap = state_snapshot()
    check(len(snap["active"]) == 1, "并发后只有一张在途牌", str(snap))
    request("POST", "/api/admin/reset", {})

    # --- 2. 网页演示同款对开全流程（真实 HTTP 顺序调用） ---
    s, a1 = issue("T01", "M1")
    check(s == 201 and a1["token"]["route"] == ["W1", "SW", "M1"], "对开① T01 W1→M1")
    s, b1 = issue("T03", "M2")
    check(s == 201 and b1["token"]["route"] == ["E1", "SE", "M2"], "对开② T03 E1→M2（两端不相交）")
    s, r = arrive(a1["token"]["token_no"])
    check(s == 200 and r["changed"] is True, "对开③ T01 到达 M1")
    s, r = arrive(b1["token"]["token_no"])
    check(s == 200 and r["changed"] is True, "对开④ T03 到达 M2（两股会让）")
    s, a2 = issue("T01", "E2")
    check(s == 201 and a2["token"]["route"] == ["M1", "SE", "E2"], "对开⑤ T01 换领 M1→E2")
    s, b2 = issue("T03", "W1")
    check(s == 201 and b2["token"]["route"] == ["M2", "SW", "W1"], "对开⑥ T03 换领 M2→W1")
    s, r = arrive(a2["token"]["token_no"])
    check(s == 200 and r["changed"] is True, "对开⑦ T01 到达 E2")
    s, r = arrive(b2["token"]["token_no"])
    check(s == 200 and r["changed"] is True, "对开⑧ T03 到达 W1")
    final = state_snapshot()
    check(final["positions"] == {"T01": "E2", "T02": "W2", "T03": "W1"},
          "对开结束车位交换正确", str(final["positions"]))
    check(final["active"] == [] and final["resources"] == [], "对开结束无在途牌/锁定资源", str(final))

    # --- 3. 单线争用提示 ---
    request("POST", "/api/admin/reset", {})
    s, _ = issue("T01", "M1")
    check(s == 201, "争用场景① T01 先领 W1→M1")
    s, payload = issue("T02", "M2")
    check(s == 409 and any(b.get("code") == "SW" for b in payload.get("blockers", [])),
          "争用场景② T02 W2→M2 因西单线 SW 被拒并给出等待清单",
          json.dumps(payload, ensure_ascii=False))

    # --- 4. 旧回执重交：车位与占用照旧 ---
    request("POST", "/api/admin/reset", {})
    s, tok = issue("T01", "M1")
    token_no = tok["token"]["token_no"]
    s, arr = arrive(token_no)
    receipt_no = arr["receipt"]["receipt_no"]
    before = state_snapshot()
    for key in (receipt_no, receipt_no, token_no):
        s, res = request("POST", "/api/receipts/resubmit", {"key": key})
        check(s == 200 and res.get("unchanged") is True, f"旧回执重交 {key} 返回 unchanged")
    s, dup = arrive(token_no)
    check(s == 200 and dup["changed"] is False and dup.get("idempotent"), "旧牌重复到达确认幂等")
    after = state_snapshot()
    check(before == after, "重交旧回执/重复确认前后车位与占用快照完全一致",
          f"before={before}\nafter={after}")
    s, missing = request("POST", "/api/receipts/resubmit", {"key": "RC-DOES-NOT-EXIST"})
    check(s == 404, "未知回执号返回 404")

    # --- 5. 牌面页可访问 ---
    with urllib.request.urlopen(f"{BASE}/plate/{token_no}", timeout=10) as resp:
        plate_html = resp.read().decode("utf-8")
    check(resp.status == 200 and token_no in plate_html and "停靠股" in plate_html,
          "打印牌面页包含牌号与停靠信息")

    print()
    if failures:
        print(f"HTTP SMOKE FAILED: {len(failures)} 项失败 -> {failures}")
        return 1
    print("HTTP SMOKE OK：并发争用、对开、单线等待、旧回执幂等全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
