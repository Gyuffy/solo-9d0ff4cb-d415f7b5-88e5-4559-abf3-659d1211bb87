"""HTTP 接口层（仅依赖标准库）。

路由
----
GET  /health
GET  /state                      比赛钟 + 全部罚单 + 进球
GET  /tickets                    罚单列表
GET  /tickets/{id}               单张罚单（计时起止、罚完、实际放行时刻）
GET  /goals                      进球列表
POST /clock/tick  {"seconds": n} 按秒推进比赛钟
POST /penalties   {"team","player","game_second"?}            登记小罚
POST /goals       {"team","game_second"?}                     登记进球
POST /tickets/{id}/release  {"game_second"?}                  按单确认放行
POST /releases/batch  [{"ticket_id": ...}, ...]               多人同时放行
POST /goals/{id}/undo                                         申请撤销进球
POST /goals/undo/batch  [goal_id, ...]                        多人同时撤销
POST /admin/reset                                             清空重来（测试/运维）
"""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .service import ApiError, PenaltyService
from .storage import Store


class Handler(BaseHTTPRequestHandler):
    server_version = "PenaltyBox/1.0"

    # 由 build_server 注入到 server 实例上
    @property
    def service(self) -> PenaltyService:
        return self.server.service

    def log_message(self, fmt, *args):  # 精简访问日志
        self.server.log_line("%s - %s" % (self.address_string(), fmt % args))

    # ---- 工具 ---------------------------------------------------------
    def _send_json(self, status: int, payload) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise ApiError(400, "INVALID_JSON", "请求体不是合法 JSON")
        if not isinstance(data, (dict, list)):
            raise ApiError(400, "INVALID_BODY", "JSON 顶层必须是对象或数组")
        return data

    def _require(self, data: dict, key: str):
        if key not in data or data[key] in (None, ""):
            raise ApiError(400, "MISSING_FIELD", f"缺少必填字段 {key}",
                           {"field": key})
        return data[key]

    def _opt_int(self, data: dict, key: str):
        if key not in data or data[key] is None:
            return None
        try:
            return int(data[key])
        except (TypeError, ValueError):
            raise ApiError(400, "INVALID_FIELD", f"字段 {key} 必须是整数",
                           {"field": key})

    # ---- 路由 ---------------------------------------------------------
    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def _dispatch(self, method: str):
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        try:
            if method == "GET" and path == "/health":
                return self._send_json(200, {"status": "ok"})
            if method == "GET" and path == "/state":
                return self._send_json(200, self.service.state())
            if method == "GET" and path == "/tickets":
                return self._send_json(200, {"tickets": self.service.list_tickets()})
            if method == "GET" and path.startswith("/tickets/"):
                tid = self._path_id(path, "/tickets/")
                return self._send_json(200, self.service.get_ticket(tid))
            if method == "GET" and path == "/goals":
                return self._send_json(200, {"goals": self.service.state()["goals"]})
            if method == "GET" and path == "/admin/undo-log":
                return self._send_json(200, {"entries": self.service.list_undo_log()})

            if method == "POST" and path == "/clock/tick":
                data = self._read_json()
                seconds = self._opt_int(data, "seconds")
                if seconds is None:
                    raise ApiError(400, "MISSING_FIELD", "缺少必填字段 seconds",
                                   {"field": "seconds"})
                return self._send_json(200, self.service.tick(seconds))

            if method == "POST" and path == "/penalties":
                data = self._read_json()
                team = self._require(data, "team")
                player = self._require(data, "player")
                when = self._opt_int(data, "game_second")
                return self._send_json(201, self.service.assess(team, player, when))

            if method == "POST" and path == "/goals":
                data = self._read_json()
                team = self._require(data, "team")
                when = self._opt_int(data, "game_second")
                return self._send_json(201, self.service.record_goal(team, when))

            if method == "POST" and path == "/releases/batch":
                data = self._read_json()
                if not isinstance(data, list):
                    raise ApiError(400, "INVALID_BODY", "请求体必须是罚单对象数组")
                return self._send_json(200, self.service.release_batch(data))

            if method == "POST" and path == "/goals/undo/batch":
                data = self._read_json()
                if not isinstance(data, list):
                    raise ApiError(400, "INVALID_BODY", "请求体必须是进球 id 数组")
                return self._send_json(200, self.service.undo_goal_batch(data))

            if method == "POST" and path.startswith("/tickets/") and path.endswith("/release"):
                tid = self._path_id(path[: -len("/release")], "/tickets/")
                data = self._read_json()
                when = self._opt_int(data, "game_second")
                return self._send_json(200, self.service.release(tid, when))

            if method == "POST" and path.startswith("/goals/") and path.endswith("/undo"):
                gid = self._path_id(path[: -len("/undo")], "/goals/")
                return self._send_json(200, self.service.undo_goal(gid))

            if method == "POST" and path == "/admin/reset":
                self.service.reset()
                return self._send_json(200, {"reset": True})

            raise ApiError(404, "NOT_FOUND", f"没有路由 {method} {path}")
        except ApiError as err:
            self._send_json(err.status, err.to_dict())
        except Exception as exc:  # 兜底，避免连接挂死
            self._send_json(500, {"error": {
                "code": "INTERNAL", "message": str(exc)}})

    @staticmethod
    def _path_id(path: str, prefix: str) -> int:
        raw = path[len(prefix):]
        try:
            return int(raw)
        except ValueError:
            raise ApiError(400, "INVALID_ID", f"路径 id 必须是整数: {raw!r}")


def build_server(db_path: str, host: str = "0.0.0.0", port: int = 8080) -> ThreadingHTTPServer:
    store = Store(db_path)
    service = PenaltyService(store)
    server = ThreadingHTTPServer((host, port), Handler)
    server.service = service  # type: ignore[attr-defined]
    server.log_line = lambda line: print(line, flush=True)  # type: ignore[attr-defined]
    return server
