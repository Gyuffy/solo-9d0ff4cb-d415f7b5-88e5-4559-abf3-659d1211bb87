"""服务入口：python -m app.main"""

import os

from .http_app import build_server


def main() -> None:
    host = os.environ.get("PENALTY_HOST", "0.0.0.0")
    port = int(os.environ.get("PENALTY_PORT", "8080"))
    db_path = os.environ.get("PENALTY_DB", "/data/penalty.db")
    os.makedirs(os.path.dirname(db_path), exist_ok=True)

    server = build_server(db_path, host, port)
    print(f"penalty-box listening on {host}:{port}, db={db_path}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        server.service.store.close()


if __name__ == "__main__":
    main()
