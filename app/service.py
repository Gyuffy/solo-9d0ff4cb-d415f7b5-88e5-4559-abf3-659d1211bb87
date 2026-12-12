"""罚时服务：在持久化事件流之上提供比赛钟、罚单、进球、放行、撤销操作。

所有写操作在同一把进程锁 + 单个 SQLite 事务内完成，并以引擎重放结果为准，
保证重启、撤销、并发逐笔办理时记录始终一致。
"""

import threading
from typing import List, Optional

from .engine import (
    TEAMS,
    Ticket,
    simulate,
)
from .storage import Store


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict:
        return {"error": {"code": self.code, "message": self.message, **self.details}}


def _require_team(team: str) -> str:
    if team not in TEAMS:
        raise ApiError(400, "INVALID_TEAM", f"team 必须是 {TEAMS[0]} 或 {TEAMS[1]}",
                       {"allowed": list(TEAMS)})
    return team


class PenaltyService:
    def __init__(self, store: Store):
        self.store = store
        self.lock = threading.RLock()
        self._reconcile()

    # ---- 内部工具 -----------------------------------------------------
    def _reconcile(self) -> None:
        """以事件流重放当前全部罚单与进球效果（不修改数据库）。"""
        clock = self.store.get_clock()
        events = self.store.list_events()
        tickets, effects = simulate(events, upto=clock)
        self._clock = clock
        self._tickets = tickets
        self._effects = effects
        # 未来时刻预录的罚单尚未进入重放窗口，但查询时应可见（PENDING）。
        self._pending_assesses = [
            e for e in events
            if e["type"] == "ASSESS" and e["game_second"] > clock
        ]

    def _commit_reconcile(self) -> None:
        self.store.commit()
        self._reconcile()

    def _future_ticket_view(self, ticket_id: int):
        """未来时刻才生效的罚单：按其登记时分配的单号构造 PENDING 视图。"""
        for e in self._pending_assesses:
            if e.get("ticket_id") != ticket_id:
                continue
            if e["game_second"] > self._clock:
                return {
                    "id": ticket_id,
                    "team": e["team"],
                    "player": e["player"],
                    "status": "PENDING",
                    "assessed_at": e["game_second"],
                    "timing_start_at": None,
                    "serve_end_at": None,
                    "end_reason": None,
                    "released_at": None,
                }
            return None  # 已进入重放窗口，由引擎结果负责。
        return None

    def _goal_seq(self, goal_id: int) -> int:
        goal_id = int(goal_id)
        for e in self.store.list_events():
            if e["type"] == "GOAL" and e["seq"] == goal_id:
                return goal_id
        raise ApiError(404, "GOAL_NOT_FOUND", f"进球 {goal_id} 不存在",
                       {"goal_id": goal_id})

    def _normalize_when(self, game_second: Optional[int], *, allow_future: bool) -> int:
        """登记类操作的时刻校验：不允许回溯，可登记当前或未来时刻。"""
        if game_second is None:
            return self._clock
        game_second = int(game_second)
        if game_second < 0:
            raise ApiError(400, "INVALID_SECOND", "game_second 不能为负")
        if game_second < self._clock:
            raise ApiError(
                409, "BACKDATED_EVENT",
                "不能登记早于当前比赛钟的事件（比赛钟不可回拨）",
                {"current_second": self._clock, "given_second": game_second},
            )
        if not allow_future and game_second > self._clock:
            raise ApiError(
                409, "FUTURE_EVENT",
                "该操作只能在当前比赛钟时刻办理",
                {"current_second": self._clock, "given_second": game_second},
            )
        return game_second

    def _ticket_view(self, tk: Ticket) -> dict:
        rel = self.store.get_release(tk.id)
        return {
            "id": tk.id,
            "team": tk.team,
            "player": tk.player,
            "status": tk.status,
            "assessed_at": tk.assessed_at,
            "timing_start_at": tk.start_at,
            "serve_end_at": tk.serve_end,
            "end_reason": tk.end_reason,
            "released_at": rel["released_at"] if rel else None,
        }

    # ---- 查询 ---------------------------------------------------------
    @property
    def clock(self) -> int:
        return self._clock

    def state(self) -> dict:
        return {
            "game_second": self._clock,
            "tickets": self.list_tickets(),
            "goals": [
                {
                    "id": e["seq"],
                    "team": e["team"],
                    "game_second": e["game_second"],
                    "active": e["active"],
                    "terminated_ticket_id": (
                        self._effects[e["seq"]].terminated_ticket_id
                        if e["active"] and e["seq"] in self._effects else None
                    ),
                }
                for e in self.store.list_events()
                if e["type"] == "GOAL"
            ],
        }

    def list_tickets(self) -> List[dict]:
        views = {t.id: self._ticket_view(t) for t in self._tickets.values()}
        # 补上尚未到登记时刻的未来罚单（单号即登记时返回的那一号）。
        for e in self._pending_assesses:
            tid = e.get("ticket_id")
            if tid is not None and tid not in views:
                view = self._future_ticket_view(tid)
                if view:
                    views[tid] = view
        return sorted(views.values(), key=lambda v: v["id"])

    def get_ticket(self, ticket_id: int) -> dict:
        ticket_id = int(ticket_id)
        if ticket_id in self._tickets:
            return self._ticket_view(self._tickets[ticket_id])
        view = self._future_ticket_view(ticket_id)
        if view is None:
            raise ApiError(404, "TICKET_NOT_FOUND", f"罚单 {ticket_id} 不存在",
                           {"ticket_id": ticket_id})
        return view

    # ---- 比赛钟 -------------------------------------------------------
    def tick(self, seconds: int) -> dict:
        with self.lock:
            seconds = int(seconds)
            if seconds <= 0:
                raise ApiError(400, "INVALID_TICK", "推进秒数必须为正整数")
            self.store.set_clock(self._clock + seconds)
            self._commit_reconcile()
            return {"game_second": self._clock}

    # ---- 登记 ---------------------------------------------------------
    def assess(self, team: str, player: str,
               game_second: Optional[int] = None) -> dict:
        with self.lock:
            team = _require_team(team)
            if not isinstance(player, str) or not player.strip():
                raise ApiError(400, "INVALID_PLAYER", "player 不能为空")
            when = self._normalize_when(game_second, allow_future=True)
            # 单号在登记时即固定并随事件持久化，查询/放行/赦免都用这一号。
            new_id = self.store.next_ticket_id()
            self.store.add_event("ASSESS", when, team, player.strip(), new_id)
            self._commit_reconcile()
            if new_id in self._tickets:
                return self._ticket_view(self._tickets[new_id])
            view = self._future_ticket_view(new_id)
            if view is not None:
                return view
            return {
                "id": new_id,
                "team": team,
                "player": player.strip(),
                "status": "PENDING",
                "assessed_at": when,
                "timing_start_at": None,
                "serve_end_at": None,
                "end_reason": None,
                "released_at": None,
            }

    def record_goal(self, team: str,
                    game_second: Optional[int] = None) -> dict:
        with self.lock:
            team = _require_team(team)
            when = self._normalize_when(game_second, allow_future=True)
            event = self.store.add_event("GOAL", when, team, None)
            self._commit_reconcile()
            effect = self._effects.get(event["seq"])
            return {
                "id": event["seq"],
                "team": team,
                "game_second": when,
                # 未来时刻的进球尚未生效，赦免结果待比赛钟走到该秒后结算。
                "terminated_ticket_id": effect.terminated_ticket_id if effect else None,
            }

    # ---- 放行 ---------------------------------------------------------
    def release(self, ticket_id: int,
                game_second: Optional[int] = None) -> dict:
        with self.lock:
            ticket_id = int(ticket_id)
            tk = self._tickets.get(ticket_id)
            if tk is None:
                # 未到登记时刻的预录罚单：单号有效但尚未开始计时。
                if self._future_ticket_view(ticket_id) is None:
                    raise ApiError(404, "TICKET_NOT_FOUND",
                                   f"罚单 {ticket_id} 不存在",
                                   {"ticket_id": ticket_id})
                raise ApiError(409, "NOT_COMPLETE",
                               "队员尚未罚完，不能放行",
                               {"ticket_id": ticket_id,
                                "serve_end_at": None,
                                "current_second": self._clock})
            when = self._normalize_when(game_second, allow_future=False)
            if self.store.get_release(ticket_id) is not None:
                raise ApiError(409, "ALREADY_RELEASED",
                               f"罚单 {ticket_id} 已确认放行",
                               {"ticket_id": ticket_id})
            if tk.status != "COMPLETE":
                raise ApiError(409, "NOT_COMPLETE",
                               "队员尚未罚完，不能放行",
                               {"ticket_id": ticket_id,
                                "serve_end_at": tk.serve_end,
                                "current_second": self._clock})
            self.store.add_release(ticket_id, when)
            self._commit_reconcile()
            return self._ticket_view(self._tickets[ticket_id])

    def release_batch(self, items: list) -> dict:
        """多人同时确认放行：按请求数组顺序逐笔办理，逐笔给出结果。"""
        with self.lock:
            results = []
            for order, item in enumerate(items):
                try:
                    if not isinstance(item, dict) or "ticket_id" not in item:
                        raise ApiError(400, "INVALID_ITEM",
                                       "每项必须包含 ticket_id")
                    view = self.release(item["ticket_id"], item.get("game_second"))
                    results.append({"order": order, "ok": True, "ticket": view})
                except ApiError as err:
                    results.append({"order": order, "ok": False,
                                    "error": err.to_dict()["error"]})
            return {"results": results}

    # ---- 撤销进球 -----------------------------------------------------
    def undo_goal(self, goal_id: int, request_order: int = 0) -> dict:
        with self.lock:
            goal_seq = self._goal_seq(goal_id)
            active_goal_seqs = [
                e["seq"] for e in self.store.list_events()
                if e["type"] == "GOAL" and e["active"]
            ]
            if goal_seq not in active_goal_seqs:
                err = ApiError(409, "GOAL_ALREADY_UNDONE",
                               f"进球 {goal_seq} 已撤销，不能重复撤销",
                               {"goal_id": goal_seq})
                self.store.add_undo_log(goal_seq, False, [], request_order)
                self.store.commit()
                raise err

            # 假设该进球不存在，重放推算新的罚完时刻。
            trial_events = [
                dict(e, active=False) if e["seq"] == goal_seq else e
                for e in self.store.list_events()
            ]
            new_tickets, _ = simulate(trial_events, upto=self._clock)
            releases = self.store.list_releases()

            conflicts = []
            for tid, released_at in releases.items():
                new_tk = new_tickets.get(tid)
                old_tk = self._tickets.get(tid)
                if new_tk is None or new_tk.serve_end is None:
                    continue
                if released_at < new_tk.serve_end:
                    conflicts.append({
                        "ticket_id": tid,
                        "player": new_tk.player,
                        "team": new_tk.team,
                        "released_at": released_at,
                        "current_serve_end_at": old_tk.serve_end if old_tk else None,
                        "recomputed_serve_end_at": new_tk.serve_end,
                    })

            if conflicts:
                # 拒绝撤销：保留原记录，仅写审计。
                self.store.add_undo_log(
                    goal_seq, False, [c["ticket_id"] for c in conflicts], request_order
                )
                self.store.commit()
                raise ApiError(
                    409, "UNDO_BLOCKED_BY_RELEASE",
                    "撤销该进球会使已确认的放行早于新的罚完时刻，撤销被拒绝",
                    {"goal_id": goal_seq, "conflicts": conflicts},
                )

            self.store.deactivate_goal(goal_seq)
            self.store.add_undo_log(goal_seq, True, [], request_order)
            self._commit_reconcile()
            return {
                "goal_id": goal_seq,
                "accepted": True,
                "tickets": [self._ticket_view(t) for t in self._tickets.values()],
            }

    def undo_goal_batch(self, goal_ids: list) -> dict:
        """多人同时申请撤销：按请求数组顺序逐笔办理，逐笔给出结果。"""
        with self.lock:
            results = []
            for order, gid in enumerate(goal_ids):
                try:
                    out = self.undo_goal(gid, request_order=order)
                    results.append({"order": order, "ok": True, "undo": out})
                except ApiError as err:
                    results.append({"order": order, "ok": False,
                                    "goal_id": _safe_int(gid),
                                    "error": err.to_dict()["error"]})
            return {"results": results}

    def list_undo_log(self) -> List[dict]:
        with self.lock:
            return self.store.list_undo_log()

    # ---- 运维 ---------------------------------------------------------
    def reset(self) -> None:
        with self.lock:
            self.store.reset()
            self._commit_reconcile()


def _safe_int(value) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
