"""HTTP 层测试：Flask test client 走完整 JSON API 与页面路由。"""
import json
import tempfile
import unittest
from pathlib import Path

from app import create_app


class ApiTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "api.db")
        self.app = create_app(db_path=self.db_path)
        self.client = self.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def post(self, path, body=None):
        return self.client.post(path, data=json.dumps(body or {}),
                                content_type="application/json")

    def test_01_pages_and_health(self):
        r = self.client.get("/healthz")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["ok"])

        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("通行牌调度台".encode(), r.data)

        r = self.client.get("/plate/TP-NOPE")
        self.assertEqual(r.status_code, 404)

    def test_02_full_http_flow_issue_conflict_arrive_receipt(self):
        r = self.client.get("/api/state")
        self.assertEqual(r.status_code, 200)
        state = r.get_json()
        self.assertEqual(len(state["tracks"]), 8)

        # 发第一张牌
        r = self.post("/api/tokens", {"train_code": "T01", "destination_code": "M1"})
        self.assertEqual(r.status_code, 201, msg=r.data.decode())
        tok = r.get_json()["token"]
        self.assertEqual(tok["route"], ["W1", "SW", "M1"])
        token_no = tok["token_no"]
        receipt_no = tok["receipt_no"]

        # 同车第二张 → 409
        r = self.post("/api/tokens", {"train_code": "T01", "destination_code": "M2"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.get_json()["reason"], "TRAIN_HAS_ACTIVE_TOKEN")

        # 西端第二列车争用西单线 → 409 且带冲突清单
        r = self.post("/api/tokens", {"train_code": "T02", "destination_code": "M2"})
        self.assertEqual(r.status_code, 409)
        payload = r.get_json()
        self.assertEqual(payload["error"], "conflict")
        self.assertIn("SW", [b["code"] for b in payload["blockers"]])

        # 不存在的牌到达 → 404
        r = self.post("/api/tokens/TP-404/arrive")
        self.assertEqual(r.status_code, 404)

        # 凭当前牌确认到达
        r = self.post(f"/api/tokens/{token_no}/arrive")
        self.assertEqual(r.status_code, 200, msg=r.data.decode())
        body = r.get_json()
        self.assertTrue(body["changed"])
        self.assertEqual(body["receipt"]["receipt_no"], receipt_no)

        # 重复确认 → 幂等
        r = self.post(f"/api/tokens/{token_no}/arrive")
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.get_json()["changed"])
        self.assertTrue(r.get_json()["idempotent"])

        # 重交旧回执（回执号与牌号各一次）
        for key in (receipt_no, token_no):
            r = self.post("/api/receipts/resubmit", {"key": key})
            self.assertEqual(r.status_code, 200, msg=r.data.decode())
            self.assertTrue(r.get_json()["unchanged"])

        r = self.post("/api/receipts/resubmit", {"key": "RC-NO-SUCH"})
        self.assertEqual(r.status_code, 404)

        # 牌面打印页
        r = self.client.get(f"/plate/{token_no}")
        self.assertEqual(r.status_code, 200)
        self.assertIn(token_no.encode(), r.data)
        self.assertIn("会让站一股".encode(), r.data)

        # 车位已落到 M1
        state = self.client.get("/api/state").get_json()
        t01 = next(t for t in state["trains"] if t["code"] == "T01")
        self.assertEqual(t01["position"], "M1")

    def test_03_invalid_issue_returns_400(self):
        r = self.post("/api/tokens", {"train_code": "T01", "destination_code": "W1"})
        self.assertEqual(r.status_code, 400)
        r = self.post("/api/tokens", {"train_code": "X", "destination_code": "M1"})
        self.assertEqual(r.status_code, 404)

    def test_04_reset_and_demo_endpoints(self):
        r = self.post("/api/admin/reset")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["board"]["tokens"], [])

        r = self.post("/api/demo/opposing")
        self.assertEqual(r.status_code, 200, msg=r.data.decode())
        result = r.get_json()["result"]
        self.assertTrue(all(s["ok"] for s in result["steps"]),
                        msg=str([s for s in result["steps"] if not s["ok"]]))
        self.assertEqual(result["final_snapshot"]["positions"],
                         {"T01": "E2", "T02": "W2", "T03": "W1"})

        r = self.post("/api/demo/contention")
        result = r.get_json()["result"]
        self.assertFalse(result["steps"][1]["ok"])

        r = self.post("/api/demo/receipt")
        result = r.get_json()["result"]
        self.assertTrue(result["unchanged"])

        r = self.post("/api/demo/unknown")
        self.assertEqual(r.status_code, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
