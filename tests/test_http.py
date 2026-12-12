import json
import os
import tempfile
import threading
import unittest
import urllib.request
import urllib.error

from app.http_app import build_server


class HttpTests(unittest.TestCase):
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

    def req(self, method, path, payload=None):
        data = None
        headers = {"Content-Type": "application/json"}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
        r = urllib.request.Request(self.base + path, data=data,
                                   headers=headers, method=method)
        try:
            with urllib.request.urlopen(r) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def test_full_flow_over_http(self):
        status, body = self.req("GET", "/health")
        self.assertEqual(status, 200)

        status, t1 = self.req("POST", "/penalties",
                              {"team": "HOME", "player": "A1"})
        self.assertEqual(status, 201)
        self.assertEqual(t1["serve_end_at"], 120)

        status, bad = self.req("POST", "/penalties", {"team": "NBA", "player": "X"})
        self.assertEqual(status, 400)
        self.assertEqual(bad["error"]["code"], "INVALID_TEAM")

        status, _ = self.req("POST", "/clock/tick", {"seconds": 30})
        self.assertEqual(status, 200)

        status, g = self.req("POST", "/goals", {"team": "AWAY"})
        self.assertEqual(status, 201)
        self.assertEqual(g["terminated_ticket_id"], t1["id"])

        status, view = self.req("POST", f"/tickets/{t1['id']}/release", {})
        self.assertEqual(status, 200)
        self.assertEqual(view["released_at"], 30)

        # 撤销冲突：放行早于重算罚完时刻。
        status, err = self.req("POST", f"/goals/{g['id']}/undo")
        self.assertEqual(status, 409)
        self.assertEqual(err["error"]["code"], "UNDO_BLOCKED_BY_RELEASE")
        self.assertEqual([c["ticket_id"] for c in err["error"]["conflicts"]],
                         [t1["id"]])

        status, state = self.req("GET", "/state")
        self.assertEqual(status, 200)
        self.assertEqual(state["game_second"], 30)
        self.assertEqual(len(state["tickets"]), 1)
        self.assertTrue(state["goals"][0]["active"])

    def test_pre_registered_penalty_ids_are_consistent_over_http(self):
        status, a = self.req("POST", "/penalties",
                             {"team": "HOME", "player": "A", "game_second": 90})
        self.assertEqual(status, 201)
        status, b = self.req("POST", "/penalties", {"team": "HOME", "player": "B"})
        self.assertEqual(status, 201)
        self.assertEqual((a["id"], b["id"]), (1, 2))

        status, tickets = self.req("GET", "/tickets")
        self.assertEqual(status, 200)
        self.assertEqual([t["id"] for t in tickets["tickets"]], [1, 2])
        self.assertEqual([t["player"] for t in tickets["tickets"]], ["A", "B"])

        self.req("POST", "/clock/tick", {"seconds": 30})
        status, g = self.req("POST", "/goals", {"team": "AWAY"})
        self.assertEqual(g["terminated_ticket_id"], b["id"])

        status, released = self.req("POST", f"/tickets/{b['id']}/release", {})
        self.assertEqual(status, 200)
        self.assertEqual(released["player"], "B")

        status, err = self.req("POST", f"/tickets/{a['id']}/release", {})
        self.assertEqual(status, 409)
        self.assertEqual(err["error"]["code"], "NOT_COMPLETE")

        status, batch = self.req("POST", "/releases/batch",
                                 [{"ticket_id": b["id"]}, {"ticket_id": a["id"]}])
        self.assertFalse(batch["results"][0]["ok"])
        self.assertEqual(batch["results"][0]["error"]["code"], "ALREADY_RELEASED")
        self.assertEqual(batch["results"][1]["error"]["code"], "NOT_COMPLETE")

    def test_batch_endpoints_and_404(self):
        status, t1 = self.req("POST", "/penalties", {"team": "AWAY", "player": "B1"})
        self.assertEqual(status, 201)
        status, t2 = self.req("POST", "/penalties", {"team": "AWAY", "player": "B2"})
        self.assertEqual(status, 201)
        self.req("POST", "/clock/tick", {"seconds": 120})

        status, out = self.req("POST", "/releases/batch",
                               [{"ticket_id": t1["id"]}, {"ticket_id": t2["id"]}])
        self.assertEqual(status, 200)
        self.assertTrue(all(r["ok"] for r in out["results"]))

        status, out = self.req("POST", "/goals/undo/batch", [1, 2])
        self.assertEqual(status, 200)
        self.assertFalse(any(r["ok"] for r in out["results"]))

        status, err = self.req("GET", "/tickets/777")
        self.assertEqual(status, 404)
        self.assertEqual(err["error"]["code"], "TICKET_NOT_FOUND")

        status, err = self.req("POST", "/clock/tick", {"seconds": -1})
        self.assertEqual(status, 400)

        status, err = self.req("GET", "/nope")
        self.assertEqual(status, 404)

        status, log = self.req("GET", "/admin/undo-log")
        self.assertEqual(status, 200)
        self.assertEqual(log["entries"], [])

        status, _ = self.req("POST", "/admin/reset")
        self.assertEqual(status, 200)
        status, state = self.req("GET", "/state")
        self.assertEqual(state["game_second"], 0)
        self.assertEqual(state["tickets"], [])


if __name__ == "__main__":
    unittest.main()
