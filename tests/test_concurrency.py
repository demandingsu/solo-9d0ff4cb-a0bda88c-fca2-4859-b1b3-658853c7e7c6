"""真实线程并发争用测试：模拟两端同时领牌，验证 SQLite 事务串行核对。"""
import threading
import tempfile
import unittest
from pathlib import Path

from app.db import init_db
from app.railway import ConflictError, RailwayService


class ConcurrencyTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "conc.db")
        init_db(self.db_path)
        self.svc = RailwayService(self.db_path)

    def tearDown(self):
        self.tmp.cleanup()

    def _race_once(self, calls):
        """每个 callable 在独立线程中、由 Barrier 同时触发，返回 (状态, 结果) 列表。"""
        barrier = threading.Barrier(len(calls))
        results: list[tuple[str, object]] = []
        lock = threading.Lock()

        def worker(fn):
            barrier.wait()
            try:
                value = fn()
                with lock:
                    results.append(("ok", value))
            except ConflictError as exc:
                with lock:
                    results.append(("conflict", exc))
            except Exception as exc:  # 任何其他异常都让测试失败
                with lock:
                    results.append(("error", exc))

        threads = [threading.Thread(target=worker, args=(fn,)) for fn in calls]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
            self.assertFalse(t.is_alive(), "并发线程超时")
        return results

    def _assert_exactly_one_wins(self, results, expected_blocker):
        oks = [r for r in results if r[0] == "ok"]
        conflicts = [r for r in results if r[0] == "conflict"]
        errors = [r for r in results if r[0] == "error"]
        self.assertEqual(errors, [], msg=f"意外异常: {errors}")
        self.assertEqual(len(oks), 1, msg=f"结果: {results}")
        self.assertEqual(len(conflicts), 1)
        blocker_codes = {b["code"] for b in conflicts[0][1].blockers}
        self.assertIn(expected_blocker, blocker_codes)
        active = [t for t in self.svc.board()["tokens"] if t["status"] == "active"]
        self.assertEqual(len(active), 1)

    def test_same_meeting_track_race_exactly_one_wins(self):
        for round_idx in range(12):
            self.svc.reset()  # 每轮独立标准局面
            results = self._race_once([
                lambda: self.svc.issue_token("T01", "M1"),  # W1/SW/M1
                lambda: self.svc.issue_token("T03", "M1"),  # E1/SE/M1
            ])
            try:
                self._assert_exactly_one_wins(results, "M1")
            except AssertionError:
                raise AssertionError(f"round {round_idx}: {results}")

    def test_single_line_sw_race_exactly_one_wins(self):
        for round_idx in range(12):
            self.svc.reset()
            results = self._race_once([
                lambda: self.svc.issue_token("T01", "M1"),  # 经 SW
                lambda: self.svc.issue_token("T02", "M2"),  # 经 SW
            ])
            try:
                self._assert_exactly_one_wins(results, "SW")
            except AssertionError:
                raise AssertionError(f"round {round_idx}: {results}")

    def test_disjoint_two_ends_both_succeed(self):
        # 两端各走各的单线、分别停 M1/M2：同时领牌必须都成功（对开第一步）
        for round_idx in range(5):
            self.svc.reset()
            results = self._race_once([
                lambda: self.svc.issue_token("T01", "M1"),
                lambda: self.svc.issue_token("T03", "M2"),
            ])
            oks = [r for r in results if r[0] == "ok"]
            conflicts = [r for r in results if r[0] == "conflict"]
            errors = [r for r in results if r[0] == "error"]
            self.assertEqual(errors, [], msg=str(errors))
            self.assertEqual(len(oks), 2, msg=f"round {round_idx}: {results}")
            self.assertEqual(conflicts, [])
            active = [t for t in self.svc.board()["tokens"] if t["status"] == "active"]
            self.assertEqual(len(active), 2)

    def test_same_train_double_issue_race(self):
        # 同一列车两个请求同时领牌：服务检查 + 部分唯一索引保证只有一张在途牌
        for round_idx in range(8):
            self.svc.reset()
            results = self._race_once([
                lambda: self.svc.issue_token("T01", "M1"),
                lambda: self.svc.issue_token("T01", "M2"),
            ])
            oks = [r for r in results if r[0] == "ok"]
            conflicts = [r for r in results if r[0] == "conflict"]
            errors = [r for r in results if r[0] == "error"]
            self.assertEqual(errors, [], msg=str(errors))
            self.assertEqual(len(oks), 1, msg=f"round {round_idx}: {results}")
            self.assertEqual(len(conflicts), 1)
            self.assertEqual(len(self.svc.snapshot()["active_token_nos"]), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
