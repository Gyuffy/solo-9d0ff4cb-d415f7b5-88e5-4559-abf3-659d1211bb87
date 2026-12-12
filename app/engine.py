"""纯规则引擎：根据事件流重放整场比赛的罚时计时。

规则（业务口径）
----------------
* 小罚每次 120 秒。
* 每队最多两人同时计时；其余罚单进入队列，一有空位按“受罚顺序”递补。
* 进球时，若失球队正在计时的人数多于进球方，则失方队“最先受罚”的在席队员
  立即罚完（end_reason = GOAL），并立刻递补下一位。
* 同一秒内：先处理所有到期罚单，再按登记顺序（事件序号）处理登记事件。

引擎不碰数据库、不碰时钟、不处理“确认放行”，只做确定性重放，便于撤销进球时
重新推算每张罚单的罚完时刻。
"""

from dataclasses import dataclass, asdict
from typing import Dict, List, Optional, Tuple

MINOR_PENALTY_SECONDS = 120
MAX_CONCURRENT = 2
TEAMS: Tuple[str, ...] = ("HOME", "AWAY")

# 罚单状态
PENDING = "PENDING"    # 已登记，尚未开始计时（队列中）
SERVING = "SERVING"    # 正在计时
COMPLETE = "COMPLETE"  # 已罚完（到期或被进球赦免）

# 罚完原因
END_TIME = "TIME"      # 计时到期
END_GOAL = "GOAL"      # 进球赦免


def opponent(team: str) -> str:
    return "AWAY" if team == "HOME" else "HOME"


@dataclass
class Ticket:
    id: int
    team: str
    player: str
    assess_seq: int          # 登记顺序（全局事件序号）
    assessed_at: int         # 登记比赛时刻（秒）
    start_at: Optional[int] = None    # 实际开始计时时刻
    serve_end: Optional[int] = None   # 罚完时刻（开始计时后即可推算）
    end_reason: Optional[str] = None  # TIME / GOAL
    status: str = PENDING

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class GoalEffect:
    goal_id: int
    team: str
    game_second: int
    terminated_ticket_id: Optional[int]

    def to_dict(self) -> dict:
        return asdict(self)


def simulate(events: List[dict], upto: int = 0) -> Tuple[Dict[int, Ticket], Dict[int, GoalEffect]]:
    """重放事件流。

    :param events: 事件列表，每项含 seq/type/game_second/team/active；
                   type 为 ``ASSESS``（带 player 与登记时分配的 ticket_id）或
                   ``GOAL``；active=False 的事件（已撤销的进球）视为不存在。
                   未提供 ticket_id 时按重放顺序回退编号（仅供底层单元测试）。
    :param upto: 当前比赛钟时刻（秒），决定重放推进到哪一秒。
    :returns: (罚单字典 id->Ticket, 进球效果字典 goal_seq->GoalEffect)

    ``ticket_id`` 是登记时即固定的单号，与重放窗口（``upto``）无关；未来时刻
    的罚单在进入窗口前不会占用编号，也不会改变已有罚单的编号。
    """
    # 已撤销（active=False）或发生在当前比赛钟之后的事件都不产生效果。
    active_events = [
        e for e in events
        if e.get("active", True) and e["game_second"] <= upto
    ]
    active_events.sort(key=lambda e: (e["game_second"], e["seq"]))

    tickets: Dict[int, Ticket] = {}
    queues: Dict[str, List[int]] = {t: [] for t in TEAMS}
    serving: Dict[str, List[int]] = {t: [] for t in TEAMS}
    effects: Dict[int, GoalEffect] = {}
    assess_counter = 0

    def promote(team: str, now: int) -> None:
        """有空位时按受罚顺序递补。"""
        while len(serving[team]) < MAX_CONCURRENT and queues[team]:
            tid = queues[team].pop(0)
            tk = tickets[tid]
            tk.status = SERVING
            tk.start_at = now
            tk.serve_end = now + MINOR_PENALTY_SECONDS
            tk.end_reason = None
            serving[team].append(tid)

    last_second = upto
    if active_events:
        last_second = max(last_second, active_events[-1]["game_second"])

    by_second: Dict[int, List[dict]] = {}
    for e in active_events:
        by_second.setdefault(e["game_second"], []).append(e)

    for now in range(last_second + 1):
        # 1) 同秒先算到期：逐队处理，到期后立即递补。
        for team in TEAMS:
            due = [tid for tid in serving[team] if tickets[tid].serve_end <= now]
            # 同一批到期按（罚完时刻, 受罚顺序）确定次序。
            due.sort(key=lambda tid: (tickets[tid].serve_end, tickets[tid].assess_seq))
            for tid in due:
                tk = tickets[tid]
                tk.status = COMPLETE
                tk.end_reason = END_TIME
                tk.serve_end = now
                serving[team].remove(tid)
            promote(team, now)

        # 2) 其余按登记顺序（seq）处理本秒事件。
        for e in by_second.get(now, []):
            if e["type"] == "ASSESS":
                assess_counter += 1
                # 单号优先取登记时分配的 ticket_id；缺失时按重放顺序回退。
                tid = e.get("ticket_id") or assess_counter
                tk = Ticket(
                    id=tid,
                    team=e["team"],
                    player=e["player"],
                    assess_seq=e["seq"],
                    assessed_at=now,
                )
                tickets[tid] = tk
                queues[e["team"]].append(tid)
                promote(e["team"], now)
            else:  # GOAL
                scoring_team = e["team"]
                penalized_team = opponent(scoring_team)
                terminated_id: Optional[int] = None
                if len(serving[penalized_team]) > len(serving[scoring_team]):
                    # 失方队在席队员中最先受罚者立即罚完。
                    tid = min(serving[penalized_team], key=lambda i: tickets[i].assess_seq)
                    tk = tickets[tid]
                    tk.status = COMPLETE
                    tk.end_reason = END_GOAL
                    tk.serve_end = now
                    serving[penalized_team].remove(tid)
                    promote(penalized_team, now)
                    terminated_id = tid
                effects[e["seq"]] = GoalEffect(
                    goal_id=e["seq"],
                    team=scoring_team,
                    game_second=now,
                    terminated_ticket_id=terminated_id,
                )

    return tickets, effects
