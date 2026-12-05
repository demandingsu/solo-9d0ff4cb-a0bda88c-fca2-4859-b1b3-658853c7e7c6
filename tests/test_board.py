"""牌簿归档窗口、确认排序与刷新一致性测试。

覆盖三条验收点：
* 已到达的只显示最近确认的 100 张，最新确认在前，同一秒也按确认先后；
* 在途牌不受归档窗口限制，牌簿读模型与车位/占用来自同一快照；
* 刚确认的牌从在途转入归档（只出现一次），老牌（在途牌到达后）
  不因归档窗口/排序被漏掉；刷新期间发生的到达确认不会出现在撕裂画面中。
"""
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from app.db import connect, init_db, reset_database
from app.railway import ARRIVED_WINDOW, RailwayService


class BoardArchiveTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "board.db")
        init_db(self.db_path)
        self.svc = RailwayService(self.db_path)

    def tearDown(self):
        self.tmp.cleanup()

    # -- 辅助：直接落一张已到达的牌，便于生成远超窗口的历史 ------------------
    def _seed_arrived(self, n: int) -> list[str]:
        conn = connect(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            nos = []
            base = conn.execute("SELECT COALESCE(MAX(id),0) AS m FROM tokens").fetchone()["m"]
            for i in range(1, n + 1):
                seq = base + i
                no = f"TP-HIST-{seq:04d}"
                rc = f"RC-HIST-{seq:04d}"
                # arrived_at 全部挤在同一秒，专门检验“同秒按确认先后”
                conn.execute(
                    """
                    INSERT INTO tokens(
                        token_no, receipt_no, train_code, mode, leg_dir, mode_label,
                        origin_code, destination_code, meeting_code,
                        route_json, resources_json, status, seq, issued_at,
                        arrived_at, arrived_seq)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?, 'arrived', ?, ?, ?, ?)
                    """,
                    (no, rc, "T01", "leg", "WM", "西端 → 会让站（换领段）",
                     "W1", "M1", "M1", '["W1","SW","M1"]', '["W1","SW","M1"]',
                     seq, "2026-01-01 00:00:00", "2026-01-01 00:00:00", i),
                )
                nos.append(no)
            conn.commit()
            return nos
        finally:
            conn.close()

    def test_01_archive_shows_only_latest_100_confirmed(self):
        self._seed_arrived(120)
        board = self.svc.board()
        arrived = [t for t in board["tokens"] if t["status"] == "arrived"]
        self.assertEqual(len(arrived), ARRIVED_WINDOW)
        self.assertEqual(board["token_counts"]["arrived_listed"], ARRIVED_WINDOW)
        self.assertEqual(board["token_counts"]["arrived_limit"], ARRIVED_WINDOW)
        # 全部到达时间相同；必须按确认次序倒序，展示最新确认的 120..21
        self.assertEqual([t["arrived_seq"] for t in arrived], list(range(120, 20, -1)))
        self.assertNotIn("TP-HIST-0001", [t["token_no"] for t in arrived])
        # 归档中的牌不出现在在途区，也不会重复出现
        self.assertEqual(len({t["token_no"] for t in arrived}), len(arrived))

    def test_02_active_tokens_listed_even_when_archive_is_full(self):
        self._seed_arrived(150)
        tok = self.svc.issue_token("T01", "M1")
        board = self.svc.board()
        active = [t for t in board["tokens"] if t["status"] == "active"]
        arrived = [t for t in board["tokens"] if t["status"] == "arrived"]
        self.assertEqual([t["token_no"] for t in active], [tok["token_no"]])
        self.assertEqual(len(arrived), ARRIVED_WINDOW)
        self.assertEqual(board["token_counts"]["active"], 1)
        # 正在途牌不出现在归档
        self.assertNotIn(tok["token_no"], [t["token_no"] for t in arrived])

    def test_03_confirming_arrival_moves_token_to_archive_exactly_once(self):
        # 先把归档窗口塞满：再确认一张“老牌”，它必须立刻出现在归档首位。
        self._seed_arrived(100)
        # 窗口内已满 100 张，最早历史牌 TP-HIST-0001 已被挤出
        board = self.svc.board()
        self.assertEqual(len([t for t in board["tokens"] if t["status"] == "arrived"]), 100)

        tok = self.svc.issue_token("T01", "M1")
        self.assertEqual([t["token_no"] for t in self.svc.board()["tokens"]
                          if t["status"] == "active"], [tok["token_no"]])
        self.svc.confirm_arrival(tok["token_no"])

        board = self.svc.board()
        active = [t for t in board["tokens"] if t["status"] == "active"]
        arrived = [t for t in board["tokens"] if t["status"] == "arrived"]
        self.assertEqual(active, [])
        # 刚确认的牌只出现一次，且位于归档首位（最新确认在前）
        self.assertEqual(sum(1 for t in board["tokens"] if t["token_no"] == tok["token_no"]), 1)
        self.assertEqual(arrived[0]["token_no"], tok["token_no"])
        self.assertEqual(arrived[0]["arrived_seq"], 101)
        self.assertEqual(len(arrived), ARRIVED_WINDOW)

    def test_04_same_second_confirmations_ordered_by_confirmation(self):
        # 同一秒内连续确认两张牌：后确认的一定排在前面
        a = self.svc.issue_token("T01", "M1")
        self.svc.confirm_arrival(a["token_no"])
        b = self.svc.issue_token("T01", "E2")
        self.svc.confirm_arrival(b["token_no"])
        board = self.svc.board()
        arrived = [t for t in board["tokens"] if t["status"] == "arrived"]
        self.assertEqual(arrived[0]["arrived_at"], arrived[1]["arrived_at"])  # 同一秒
        self.assertEqual([t["token_no"] for t in arrived], [b["token_no"], a["token_no"]])
        self.assertGreater(arrived[0]["arrived_seq"], arrived[1]["arrived_seq"])

    def test_05_board_snapshot_is_consistent(self):
        tok = self.svc.issue_token("T01", "M1")
        board = self.svc.board()
        # 在途期间：牌锁定起点/单线/停靠位，列车仍标在起点
        occ = {t["code"]: (t["occupant"] or {}) for t in board["tracks"]}
        self.assertEqual(occ["SW"]["holder_type"], "token")
        self.assertEqual(next(t for t in board["trains"] if t["code"] == "T01")["position"], "W1")

        self.svc.confirm_arrival(tok["token_no"])
        board = self.svc.board()
        token_row = next(t for t in board["tokens"] if t["token_no"] == tok["token_no"])
        self.assertEqual(token_row["status"], "arrived")
        t01 = next(t for t in board["trains"] if t["code"] == "T01")
        self.assertEqual(t01["position"], "M1")          # 车位与归档在同一快照里对上
        occ = {t["code"]: (t["occupant"] or {}) for t in board["tracks"]}
        self.assertEqual(occ["SW"], {})                  # 单线已腾出
        self.assertEqual(occ["M1"]["holder_type"], "train")
        self.assertEqual(occ["M1"]["train_code"], "T01")
        self.assertEqual(board["token_counts"]["active"], 0)

    def test_07_old_plate_arriving_late_is_archived_newest_first(self):
        """老牌晚到：先发出的牌最后确认，归档必须按“确认先后”而非发牌时间排在首位。"""
        old = self.svc.issue_token("T01", "M1")       # 发牌最早
        new = self.svc.issue_token("T03", "M2")       # 发牌较晚
        self.svc.confirm_arrival(new["token_no"])     # 新牌先确认
        self.svc.confirm_arrival(old["token_no"])     # 老牌晚确认
        board = self.svc.board()
        arrived = [t for t in board["tokens"] if t["status"] == "arrived"]
        self.assertEqual([t["token_no"] for t in arrived],
                         [old["token_no"], new["token_no"]])
        self.assertGreater(arrived[0]["arrived_seq"], arrived[1]["arrived_seq"])

        # 再发一张、确认一张：它必须成为新的归档首位，老牌顺延
        third = self.svc.issue_token("T01", "E2")
        self.svc.confirm_arrival(third["token_no"])
        arrived = [t for t in self.svc.board()["tokens"] if t["status"] == "arrived"]
        self.assertEqual([t["token_no"] for t in arrived],
                         [third["token_no"], old["token_no"], new["token_no"]])

    def test_06_confirm_during_refresh_never_shows_split_state(self):
        """刷新（board）与到达确认并发：每一帧要么“在途+起点”，要么“归档+停靠位”。"""
        a = self.svc.issue_token("T01", "M1")
        frames: list[dict] = []
        errors: list[BaseException] = []
        stop = threading.Event()
        first_frame = threading.Event()
        seen_arrived = threading.Event()
        token_no = a["token_no"]

        def reader():
            while not stop.is_set():
                try:
                    frame = self.svc.board()
                except BaseException as exc:  # pragma: no cover - 读模型不应出错
                    errors.append(exc)
                    return
                frames.append(frame)
                first_frame.set()
                if any(x["token_no"] == token_no and x["status"] == "arrived"
                       for x in frame["tokens"]):
                    seen_arrived.set()

        t = threading.Thread(target=reader)
        t.start()
        try:
            self.assertTrue(first_frame.wait(timeout=5), "刷新线程未取到第一帧")
            for _ in range(50):  # 首次生效，后续均为幂等重放
                self.svc.confirm_arrival(token_no)
            self.assertTrue(seen_arrived.wait(timeout=5), "刷新线程未观察到归档帧")
        finally:
            stop.set()
            t.join(timeout=10)
        self.assertEqual(errors, [])
        self.assertGreater(len(frames), 0)

        statuses = set()
        for frame in frames:
            rows = [x for x in frame["tokens"] if x["token_no"] == token_no]
            self.assertEqual(len(rows), 1, "同一张牌在一帧里出现了多次")
            row = rows[0]
            statuses.add(row["status"])
            t01 = next(x for x in frame["trains"] if x["code"] == "T01")
            occ = {x["code"]: (x["occupant"] or {}) for x in frame["tracks"]}
            if row["status"] == "active":
                # 在途帧：列车在起点，单线被该牌锁定，归档里没有它
                self.assertEqual(t01["position"], "W1")
                self.assertEqual(occ["SW"].get("token_no"), token_no)
                self.assertEqual(occ["M1"].get("holder_type"), "token")
                self.assertEqual(frame["token_counts"]["active"], 1)
            else:
                # 归档帧：列车已到停靠位，单线腾空，在途计数为 0
                self.assertEqual(row["status"], "arrived")
                self.assertEqual(t01["position"], "M1")
                self.assertEqual(occ["SW"], {})
                self.assertEqual(occ["M1"].get("holder_type"), "train")
                self.assertEqual(frame["token_counts"]["active"], 0)
        # 并发期间读到的帧覆盖了转换前后两种状态，但每一帧自身都是自洽的
        self.assertEqual(statuses, {"active", "arrived"})


class MigrationTestCase(unittest.TestCase):
    def test_old_database_without_arrived_seq_is_migrated(self):
        """旧库（无 arrived_seq 列）打开时自动补列回填，归档仍按确认先后排序。"""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "legacy.db")
            # 手工造一个旧版表结构（没有 arrived_seq）
            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row
            conn.executescript(
                """
                CREATE TABLE tracks(code TEXT PRIMARY KEY, name TEXT NOT NULL,
                    kind TEXT NOT NULL CHECK (kind IN ('parking','single','passing')),
                    end_side TEXT NOT NULL CHECK (end_side IN ('west','middle','east')));
                CREATE TABLE trains(code TEXT PRIMARY KEY, name TEXT NOT NULL,
                    position TEXT NOT NULL REFERENCES tracks(code));
                CREATE TABLE tokens(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    token_no TEXT NOT NULL UNIQUE, receipt_no TEXT NOT NULL UNIQUE,
                    train_code TEXT NOT NULL REFERENCES trains(code),
                    mode TEXT NOT NULL CHECK (mode IN ('direct','leg')),
                    leg_dir TEXT NOT NULL, mode_label TEXT NOT NULL,
                    origin_code TEXT NOT NULL REFERENCES tracks(code),
                    destination_code TEXT NOT NULL REFERENCES tracks(code),
                    meeting_code TEXT, route_json TEXT NOT NULL, resources_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','arrived')),
                    seq INTEGER NOT NULL, issued_at TEXT NOT NULL, arrived_at TEXT,
                    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')));
                CREATE TABLE events(id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL DEFAULT (datetime('now','localtime')),
                    action TEXT NOT NULL, token_no TEXT, train_code TEXT, detail_json TEXT);
                INSERT INTO tracks(code,name,kind,end_side) VALUES
                    ('W1','西端一股停车轨','parking','west'),('W2','西端二股停车轨','parking','west'),
                    ('SW','西单线区间','single','west'),('M1','会让站一股','passing','middle'),
                    ('M2','会让站二股','passing','middle'),('SE','东单线区间','single','east'),
                    ('E1','东端一股停车轨','parking','east'),('E2','东端二股停车轨','parking','east');
                INSERT INTO trains(code,name,position) VALUES
                    ('T01','展车·甲（东风号）','W1'),('T02','展车·乙（建设号）','W2'),
                    ('T03','展车·丙（上游号）','E1');
                """
            )
            # 两张同秒到达的旧牌，id 小的是先确认的
            for i, (no, rc) in enumerate([("TP-OLD-0001", "RC-OLD-0001"),
                                          ("TP-OLD-0002", "RC-OLD-0002")], start=1):
                conn.execute(
                    """
                    INSERT INTO tokens(token_no,receipt_no,train_code,mode,leg_dir,mode_label,
                        origin_code,destination_code,meeting_code,route_json,resources_json,
                        status,seq,issued_at,arrived_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?, 'arrived', ?, ?, ?)
                    """,
                    (no, rc, "T01", "leg", "WM", "西端 → 会让站（换领段）", "W1", "M1", "M1",
                     '["W1","SW","M1"]', '["W1","SW","M1"]', i,
                     "2026-01-01 00:00:00", "2026-01-01 00:00:00"),
                )
            conn.commit()
            conn.close()

            # 打开旧库：init_db 应补列并建索引，不丢数据
            init_db(db_path)
            svc = RailwayService(db_path)
            board = svc.board()
            arrived = [t for t in board["tokens"] if t["status"] == "arrived"]
            # 同秒旧数据按 id 还原确认先后：后确认的 TP-OLD-0002 排在前
            self.assertEqual([t["token_no"] for t in arrived], ["TP-OLD-0002", "TP-OLD-0001"])
            self.assertEqual([t["arrived_seq"] for t in arrived], [2, 1])

            # 迁移后的库仍可正常发牌/到达，新确认的一定位列归档首位
            tok = svc.issue_token("T01", "E2")
            svc.confirm_arrival(tok["token_no"])
            arrived = [t for t in svc.board()["tokens"] if t["status"] == "arrived"]
            self.assertEqual(arrived[0]["token_no"], tok["token_no"])
            self.assertEqual(arrived[0]["arrived_seq"], 3)
            # reset 之后再打开仍幂等
            reset_database(db_path)
            self.assertEqual(RailwayService(db_path).board()["tokens"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
