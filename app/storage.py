"""SQLite 持久化层：事件流是唯一事实来源，放行时刻单独记录。"""

import json
import sqlite3
from typing import List, Optional

# 罚单单号在登记时分配并写入事件行，之后不再随重放窗口或时钟变化。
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
    active       INTEGER NOT NULL DEFAULT 1,
    ticket_id    INTEGER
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
        self._migrate_legacy_ticket_ids()
        self.conn.commit()

    def _migrate_legacy_ticket_ids(self) -> None:
        """为旧版数据库补写罚单单号（单事务，可中断重启）。

        旧版按重放顺序临时编号：只有已进入比赛钟窗口的事件占用编号，顺序为
        ``(game_second, seq)``。先把这些事件的单号按旧版实际编号回填，保证
        旧库里的放行记录仍然指向旧版实际放行的那张罚单；尚未到时刻的预录
        罚单随后按登记顺序续编。整个过程在一个事务内完成，中途崩溃会整体
        回滚，下次启动重新迁移。
        """
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(events)")}
        if "ticket_id" not in cols:
            self.conn.execute("ALTER TABLE events ADD COLUMN ticket_id INTEGER")
        # 已分配的单号必须唯一（部分索引允许未迁移的 NULL）。
        self.conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uniq_ticket_id "
            "ON events(ticket_id) WHERE ticket_id IS NOT NULL"
        )

        pending = self.conn.execute(
            "SELECT COUNT(*) AS n FROM events WHERE type='ASSESS' AND ticket_id IS NULL"
        ).fetchone()["n"]
        if not pending:
            self._ensure_ticket_counter()
            return

        clock = self.get_clock()
        rows = self.conn.execute(
            "SELECT seq, game_second, ticket_id FROM events WHERE type='ASSESS'"
        ).fetchall()
        past = sorted(
            (r for r in rows if r["game_second"] <= clock),
            key=lambda r: (r["game_second"], r["seq"]),
        )
        future = sorted(
            (r for r in rows if r["game_second"] > clock),
            key=lambda r: r["seq"],
        )
        # 旧版重放编号：已到时刻的事件按 (game_second, seq) 排第 i 位即单号 i；
        # 这些编号正是旧库 releases 表里存的实际放行单号，必须原样保留。
        # 若遇中断留下的半迁移状态（部分行已有单号），回填时跳过已占用号，
        # 保证单号唯一且可重复启动。
        used = {r["ticket_id"] for r in rows if r["ticket_id"] is not None}
        spill = max(used) + 1 if used else 1
        for i, r in enumerate(past):
            if r["ticket_id"] is not None:
                continue
            candidate = i + 1
            if candidate in used:
                while spill in used:
                    spill += 1
                candidate = spill
                spill += 1
            used.add(candidate)
            self.conn.execute(
                "UPDATE events SET ticket_id=? WHERE seq=?", (candidate, r["seq"])
            )
        next_id = max(used) + 1 if used else 1
        for r in future:
            if r["ticket_id"] is None:
                while next_id in used:
                    next_id += 1
                self.conn.execute(
                    "UPDATE events SET ticket_id=? WHERE seq=?", (next_id, r["seq"])
                )
                used.add(next_id)
                next_id += 1
        self._ensure_ticket_counter()
        self.conn.commit()

    def _max_ticket_id(self) -> int:
        row = self.conn.execute(
            "SELECT COALESCE(MAX(ticket_id), 0) AS m FROM events WHERE type='ASSESS' "
            "AND ticket_id IS NOT NULL"
        ).fetchone()
        return int(row["m"])

    def _ensure_ticket_counter(self) -> None:
        """把单调单号计数器抬到不低于库中已用过的最大单号。"""
        needed = self._max_ticket_id() + 1
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key='ticket_next'"
        ).fetchone()
        current = int(row["value"]) if row else 1
        if current < needed:
            self.conn.execute(
                "INSERT INTO meta(key, value) VALUES('ticket_next', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(needed),),
            )

    def next_ticket_id(self) -> int:
        """在调用方的事务内分配下一个单号（只增不减，重启后延续）。"""
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key='ticket_next'"
        ).fetchone()
        tid = int(row["value"]) if row else 1
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES('ticket_next', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(tid + 1),),
        )
        return tid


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
                  player: Optional[str], ticket_id: Optional[int] = None) -> dict:
        cur = self.conn.execute(
            "INSERT INTO events(type, game_second, team, player, ticket_id) "
            "VALUES(?, ?, ?, ?, ?)",
            (kind, game_second, team, player, ticket_id),
        )
        return {
            "seq": cur.lastrowid,
            "type": kind,
            "game_second": game_second,
            "team": team,
            "player": player,
            "active": True,
            "ticket_id": ticket_id,
        }

    def list_events(self) -> List[dict]:
        rows = self.conn.execute(
            "SELECT seq, type, game_second, team, player, active, ticket_id "
            "FROM events ORDER BY seq"
        ).fetchall()
        return [
            {
                "seq": r["seq"],
                "type": r["type"],
                "game_second": r["game_second"],
                "team": r["team"],
                "player": r["player"],
                "active": bool(r["active"]),
                "ticket_id": r["ticket_id"],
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
            "SELECT ticket_id, released_at FROM releases ORDER BY ticket_id"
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
