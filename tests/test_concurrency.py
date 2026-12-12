import json
import os
import tempfile
import threading
import unittest
import urllib.request
import urllib.error

from app.http_app import build_server


class ConcurrencyTests(unittest.TestCase):
    """并发请求必须等价于按某一确定顺序逐笔办理，记录自洽。"""

    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.server = build_server(self.tmp.name, host="127.0.0.1", port=0)
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.server_close()
        self.server.service.store.close()
        os.unlink(self.tmp.name)

    def post(self, path, payload):
        req = urllib.request.Request(
            self.base + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode())

    def test_concurrent_releases_one_winner_rest_are_rejected(self):
        # 一张罚完的罚单，10 个线程同时确认放行：恰好一次成功，其余报已放行。
        self.post("/penalties", {"team": "HOME", "player": "A1"})
        self.post("/clock/tick", {"seconds": 120})

        outcomes = []
        barrier = threading.Barrier(10)

        def worker():
            barrier.wait()  # 尽量同时发出
            status, _ = self.post("/tickets/1/release", {})
            outcomes.append(status)

        threads = [threading.Thread(target=worker) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(sorted(outcomes).count(200), 1)
        self.assertEqual(sorted(outcomes).count(409), 9)
        status, state = self._get_state()
        self.assertEqual(state["tickets"][0]["released_at"], 120)

    def test_concurrent_assessments_preserve_fifo_order(self):
        # 同秒并发登记 6 张罚单：恰好 2 张在计时、4 张排队，编号即受罚顺序。
        barrier = threading.Barrier(6)

        def worker(i):
            barrier.wait()
            self.post("/penalties", {"team": "HOME", "player": f"P{i}"})

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        _, state = self._get_state()
        tickets = sorted(state["tickets"], key=lambda t: t["id"])
        self.assertEqual(len(tickets), 6)
        self.assertEqual(
            [t["status"] for t in tickets],
            ["SERVING", "SERVING", "PENDING", "PENDING", "PENDING", "PENDING"],
        )
        self.assertTrue(all(t["assessed_at"] == 0 for t in tickets))

    def _get_state(self):
        with urllib.request.urlopen(self.base + "/state") as r:
            return r.status, json.loads(r.read().decode())


if __name__ == "__main__":
    unittest.main()
