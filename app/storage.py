"""SQLite 持久化层：事件流是唯一事实来源，放行时刻单独记录。"""

import json
import sqlite3
from typing import List, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    seq          INTEGER PRIMARY KEY AUTOINCREMENT,
    type         TEXT NOT NULL CHECK (type IN ('ASSESS', 'GOAL')),
    game_second  INTEGER NOT NULL,
    team         TEXT NOT NULL,
    player       TEXT,
    active       INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS releases (
    ticket_id    INTEGER PRIMARY KEY,
    released_at  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS undo_log (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    goal_seq       INTEGER NOT NULL,
    accepted       INTEGER NOT NULL,
    conflict_ids   TEXT NOT NULL,
    request_order  INTEGER NOT NULL
);
"""


class Store:
    def __init__(self, path: str):
        # check_same_thread=False：调用方自行加全局锁；timeout 应对短暂锁等待。
        self.conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    # ---- 比赛钟 -------------------------------------------------------
    def get_clock(self) -> int:
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key='clock'"
        ).fetchone()
        return int(row["value"]) if row else 0

    def set_clock(self, second: int) -> None:
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES('clock', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(second),),
        )

    # ---- 事件流 -------------------------------------------------------
    def add_event(self, kind: str, game_second: int, team: str,
                  player: Optional[str]) -> dict:
        cur = self.conn.execute(
            "INSERT INTO events(type, game_second, team, player) VALUES(?, ?, ?, ?)",
            (kind, game_second, team, player),
        )
        return {
            "seq": cur.lastrowid,
            "type": kind,
            "game_second": game_second,
            "team": team,
            "player": player,
            "active": True,
        }

    def list_events(self) -> List[dict]:
        rows = self.conn.execute(
            "SELECT seq, type, game_second, team, player, active FROM events ORDER BY seq"
        ).fetchall()
        return [
            {
                "seq": r["seq"],
                "type": r["type"],
                "game_second": r["game_second"],
                "team": r["team"],
                "player": r["player"],
                "active": bool(r["active"]),
            }
            for r in rows
        ]

    def deactivate_goal(self, goal_seq: int) -> None:
        self.conn.execute(
            "UPDATE events SET active=0 WHERE seq=? AND type='GOAL'", (goal_seq,)
        )

    # ---- 放行 ---------------------------------------------------------
    def get_release(self, ticket_id: int) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT ticket_id, released_at FROM releases WHERE ticket_id=?",
            (ticket_id,),
        ).fetchone()
        return dict(row) if row else None

    def list_releases(self) -> dict:
        rows = self.conn.execute(
            "SELECT ticket_id, released_at FROM releases"
        ).fetchall()
        return {r["ticket_id"]: r["released_at"] for r in rows}

    def add_release(self, ticket_id: int, released_at: int) -> None:
        self.conn.execute(
            "INSERT INTO releases(ticket_id, released_at) VALUES(?, ?)",
            (ticket_id, released_at),
        )

    # ---- 撤销审计 -----------------------------------------------------
    def add_undo_log(self, goal_seq: int, accepted: bool,
                     conflict_ids: List[int], request_order: int) -> None:
        self.conn.execute(
            "INSERT INTO undo_log(goal_seq, accepted, conflict_ids, request_order) "
            "VALUES(?, ?, ?, ?)",
            (goal_seq, int(accepted), json.dumps(conflict_ids), request_order),
        )

    def list_undo_log(self) -> List[dict]:
        rows = self.conn.execute(
            "SELECT id, goal_seq, accepted, conflict_ids, request_order "
            "FROM undo_log ORDER BY id"
        ).fetchall()
        return [
            {
                "id": r["id"],
                "goal_seq": r["goal_seq"],
                "accepted": bool(r["accepted"]),
                "conflict_ids": json.loads(r["conflict_ids"]),
                "request_order": r["request_order"],
            }
            for r in rows
        ]

    def reset(self) -> None:
        self.conn.executescript(
            "DELETE FROM meta; DELETE FROM events; DELETE FROM releases; DELETE FROM undo_log;"
        )

    def commit(self) -> None:
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()
