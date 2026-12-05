"""服务层与端到端业务规则测试：径路、占用核对、到达释放、旧回执幂等。"""
import tempfile
import unittest
from pathlib import Path

from app.db import init_db
from app.demo import run_contention, run_opposing, run_receipt
from app.railway import ConflictError, RailwayNotFound, RailwayService, ValidationError


class ServiceTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "test.db")
        init_db(self.db_path)
        self.svc = RailwayService(self.db_path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_01_seed_board_and_choices(self):
        board = self.svc.board()
        self.assertEqual([t["code"] for t in board["tracks"]],
                         ["W1", "W2", "SW", "M1", "M2", "SE", "E1", "E2"])
        pos = {t["code"]: t["position"] for t in board["trains"]}
        self.assertEqual(pos, {"T01": "W1", "T02": "W2", "T03": "E1"})
        codes = {c["destination_code"] for c in board["choices"]["T01"]}
        self.assertEqual(codes, {"M1", "M2", "E1", "E2"})

    def test_02_leg_token_locks_origin_route_stop(self):
        tok = self.svc.issue_token("T01", "M1")
        self.assertTrue(tok["token_no"].startswith("TP-"))
        self.assertTrue(tok["receipt_no"].startswith("RC-"))
        self.assertEqual(tok["mode"], "leg")
        self.assertEqual(tok["leg_dir"], "WM")
        self.assertEqual(tok["route"], ["W1", "SW", "M1"])
        self.assertEqual(tok["resources"], ["W1", "SW", "M1"])
        self.assertEqual(tok["meeting_code"], "M1")
        board = self.svc.board()
        occ = {t["code"]: (t["occupant"] or {}).get("holder_type") for t in board["tracks"]}
        self.assertEqual(occ["SW"], "token")
        self.assertEqual(occ["M1"], "token")
        self.assertEqual(occ["W1"], "token")  # 起点同时是列车在位，被牌锁定信息覆盖

    def test_03_same_train_only_one_active_token(self):
        self.svc.issue_token("T01", "M1")
        with self.assertRaises(ConflictError) as cm:
            self.svc.issue_token("T01", "M2")
        self.assertEqual(cm.exception.reason, "TRAIN_HAS_ACTIVE_TOKEN")
        self.assertEqual(len(self.svc.board()["tokens"]), 1)

    def test_04_single_line_contention_blocks_second_west_train(self):
        self.svc.issue_token("T01", "M1")  # 锁定 W1/SW/M1
        with self.assertRaises(ConflictError) as cm:
            self.svc.issue_token("T02", "M2")  # W2/SW/M2 —— 争用 SW
        codes = {b["code"] for b in cm.exception.blockers}
        self.assertIn("SW", codes)
        self.assertEqual(cm.exception.reason, "RESOURCE_CONFLICT")

        with self.assertRaises(ConflictError) as cm2:
            self.svc.issue_token("T03", "M1")  # E1/SE/M1 —— 争用 M1
        codes2 = {b["code"] for b in cm2.exception.blockers}
        self.assertIn("M1", codes2)
        # 被拒绝的发牌不得落库
        active = [t for t in self.svc.board()["tokens"] if t["status"] == "active"]
        self.assertEqual(len(active), 1)

    def test_05_occupied_parking_and_meeting_slot_conflict(self):
        tok = self.svc.issue_token("T01", "M1")
        self.svc.confirm_arrival(tok["token_no"])  # T01 -> M1
        # M1 现在停着 T01，T03 不能再领 E1→M1
        with self.assertRaises(ConflictError) as cm:
            self.svc.issue_token("T03", "M1")
        self.assertIn("M1", {b["code"] for b in cm.exception.blockers})
        # T01 在 M1 想换领到 W2，但 W2 停着 T02
        with self.assertRaises(ConflictError) as cm2:
            self.svc.issue_token("T01", "W2")
        self.assertIn("W2", {b["code"] for b in cm2.exception.blockers})
        # 换到空闲的 W1 可以
        ok = self.svc.issue_token("T01", "W1")
        self.assertEqual(ok["route"], ["M1", "SW", "W1"])

    def test_06_direct_token_auto_assigns_meeting_and_releases(self):
        tok = self.svc.issue_token("T01", "E2")  # W1→E2 直达，M1 空闲自动分配
        self.assertEqual(tok["mode"], "direct")
        self.assertEqual(tok["leg_dir"], "WE")
        self.assertEqual(tok["route"], ["W1", "SW", "M1", "SE", "E2"])
        self.assertEqual(tok["meeting_code"], "M1")
        result = self.svc.confirm_arrival(tok["token_no"])
        self.assertTrue(result["changed"])
        snap = self.svc.snapshot()
        self.assertEqual(snap["positions"]["T01"], "E2")
        self.assertEqual(snap["active_resources"], [])
        board = self.svc.board()
        e2 = next(t for t in board["tracks"] if t["code"] == "E2")
        self.assertEqual(e2["occupant"]["holder_type"], "train")
        self.assertEqual(e2["occupant"]["train_code"], "T01")

    def test_07_full_opposing_demo_swaps_ends(self):
        result = run_opposing(self.svc)
        self.assertEqual(len(result["steps"]), 8)
        failed = [s for s in result["steps"] if not s["ok"]]
        self.assertEqual(failed, [], msg=str(failed))
        self.assertEqual(result["final_snapshot"]["positions"],
                         {"T01": "E2", "T02": "W2", "T03": "W1"})
        self.assertEqual(result["final_snapshot"]["active_token_nos"], [])

    def test_08_contention_demo_rejects_then_succeeds_after_release(self):
        result = run_contention(self.svc)
        steps = result["steps"]
        self.assertFalse(steps[1]["ok"])  # T02 争用 SW
        self.assertIn("SW", {b["code"] for b in steps[1]["blockers"]})
        self.assertFalse(steps[2]["ok"])  # T03 争用 M1
        self.assertIn("M1", {b["code"] for b in steps[2]["blockers"]})
        self.assertTrue(steps[4]["ok"])  # 腾线后 T02 领牌成功
        snap = result["final_snapshot"]
        self.assertIn("W2", snap["active_resources"])

    def test_09_old_receipt_resubmit_and_duplicate_arrival_are_idempotent(self):
        tok = self.svc.issue_token("T01", "M1")
        arrived = self.svc.confirm_arrival(tok["token_no"])
        receipt_no = arrived["receipt"]["receipt_no"]
        self.assertTrue(arrived["changed"])

        snap_after_arrival = self.svc.snapshot()
        # 重复确认到达
        again = self.svc.confirm_arrival(tok["token_no"])
        self.assertFalse(again["changed"])
        self.assertTrue(again["idempotent"])
        # 旧回执 / 旧牌号反复重交
        for key in (receipt_no, receipt_no, tok["token_no"]):
            r = self.svc.resubmit_receipt(key)
            self.assertTrue(r["unchanged"])
            self.assertEqual(r["state"], "arrived")
        self.assertEqual(self.svc.snapshot(), snap_after_arrival)

        with self.assertRaises(RailwayNotFound):
            self.svc.resubmit_receipt("RC-20260101-9999")

        # 重交一张仍在途的牌：只提示，不动占用
        tok2 = self.svc.issue_token("T01", "E2")
        snap_active = self.svc.snapshot()
        r = self.svc.resubmit_receipt(tok2["receipt_no"])
        self.assertEqual(r["state"], "active")
        self.assertEqual(self.svc.snapshot(), snap_active)

    def test_10_receipt_demo_reports_unchanged_snapshot(self):
        result = run_receipt(self.svc)
        self.assertTrue(result["unchanged"])
        self.assertEqual(result["snapshot_before"], result["snapshot_after"])
        self.assertTrue(all(s["ok"] for s in result["steps"]),
                        msg=str([s for s in result["steps"] if not s["ok"]]))

    def test_11_reset_restores_seed(self):
        self.svc.issue_token("T01", "M1")
        self.svc.confirm_arrival(self.svc.board()["tokens"][0]["token_no"])
        info = self.svc.reset()
        self.assertTrue(info["reset"])
        snap = self.svc.snapshot()
        self.assertEqual(snap["positions"], {"T01": "W1", "T02": "W2", "T03": "E1"})
        self.assertEqual(snap["active_token_nos"], [])

    def test_12_validation_errors(self):
        with self.assertRaises(RailwayNotFound):
            self.svc.issue_token("T99", "M1")
        with self.assertRaises(ValidationError):
            self.svc.issue_token("T01", "W1")  # 终点=起点
        with self.assertRaises(ValidationError):
            self.svc.issue_token("T01", "M1", meeting_code="M9")  # 换领段不应指定会让股
        with self.assertRaises(ValidationError):
            self.svc.issue_token("T01", "ZZ")


if __name__ == "__main__":
    unittest.main(verbosity=2)
