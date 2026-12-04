"""课题引擎（通用部分）：一局课、分组、阶段推进、倒计时、各组填报、老师录入。

引擎不懂具体课程的规则，规则在课程插件里（见 course.py）。结果不另存：
任何时候都用全部填报和全部事件重建 GameState，交给插件去算。
"""
from __future__ import annotations

import json
import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from sqlalchemy import bindparam, select
from sqlalchemy.orm import Session, sessionmaker

from . import grades
from .course import GameState, Stage, TeamInfo
from .models import Decision, Game, GameEvent, KnowledgeMark, Membership, RosterEntry, Team, TeamMember, UploadedFile, User, Workspace, utcnow
from .spaces import Context, resolve_context


_UNCHANGED = select(Game.id).join(Workspace, Workspace.id == Game.workspace_id).join(
    Membership, Membership.space_id == Workspace.space_id).where(
    Game.workspace_id == bindparam("workspace"), Game.archived_at.is_(None),
    Game.version == bindparam("since"), Workspace.archived_at.is_(None),
    Membership.user_id == bindparam("user"), Membership.active)


class GameError(Exception):
    """这一步现在不能做，message 是给用户看的原因。"""


@dataclass(frozen=True)
class Seat:
    """一个组此刻和课里的一个 AI 角色对话的现场：角色的设定、已经谈过的、还能问几次。"""

    stage: str
    team: str
    name: str
    prompt: str
    history: tuple[tuple[str, str], ...]
    left: int


def _iso(moment: datetime | None) -> str | None:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ") if moment else None


class _Snapshot:
    """一局在某个版本号下的样子，以及已经算好的课程内容。版本号一变就整个换掉。"""

    def __init__(self, game: Game, state: GameState, at: datetime, undo: str | None):
        self.game, self.state, self.at = game, state, at
        self.undo = undo  # 老师现在能撤回到哪个阶段（空字符串是回到还没开始），不能撤回是 None
        self.pages: dict[tuple[str | None, str], tuple[int, str]] = {}  # (组, 身份) → (阶段开了几分钟, 课程内容的 JSON)

    def state_at(self, now: datetime) -> GameState:
        """状态里只有阶段用时会自己走，按现在的时间补上。"""
        state, passed = self.state, (now - self.at).total_seconds() / 60
        if state.stage is None or passed <= 0:
            return state
        return replace(state, stage_minutes=state.stage_minutes + passed,
                       spent={**state.spent, state.stage: state.spent.get(state.stage, 0.0) + passed})


class GameService:
    KEEP = 64  # 内存里最多留几局算好的内容

    def __init__(self, sessions: sessionmaker, courses: dict, now: Callable[[], datetime] = utcnow):
        self._sessions = sessions
        self._courses = courses
        self._now = now
        self._snapshots: OrderedDict[int, _Snapshot] = OrderedDict()
        self._guard = threading.Lock()                # 只护着下面这个字典和上面这个，不在里面做计算
        self._busy: dict[int, threading.Lock] = {}    # 每局一把：全班同时来取时只算一遍

    # ---------- 开局 ----------

    def create(self, workspace_id: int, course_ref: str, seed: str, teams: list[dict], last_lesson: int | None = None) -> int:
        """在一个课题工作区里开一局；这个工作区原来进行中的局归档。last_lesson：体验班只开到第几次课。"""
        if course_ref not in self._courses:
            raise GameError(f"没有安装课程 {course_ref}")
        if last_lesson is not None and not any(s.lesson <= last_lesson for s in self._courses[course_ref].stages):
            raise GameError("体验班至少要开一次课")
        members = [user for team in teams for user in team.get("members", [])]
        if len(members) != len(set(members)):
            raise GameError("一个人不能同时在两个组")
        with self._sessions.begin() as db:
            for old in db.scalars(select(Game).where(Game.workspace_id == workspace_id, Game.archived_at.is_(None))):
                old.archived_at = self._now()
                old.version += 1
            game = Game(workspace_id=workspace_id, course_ref=course_ref, seed=seed, last_lesson=last_lesson)
            db.add(game)
            db.flush()
            for spec in teams:
                team = Team(game_id=game.id, name=spec["name"], company=spec.get("company", ""),
                            npc=spec.get("npc", False))
                db.add(team)
                db.flush()
                for user_id in spec.get("members", []):
                    db.add(TeamMember(game_id=game.id, team_id=team.id, user_id=user_id))
            return game.id

    def active(self, workspace_id: int) -> int | None:
        with self._sessions() as db:
            return db.scalar(select(Game.id).where(Game.workspace_id == workspace_id, Game.archived_at.is_(None)))

    def cover(self, workspace_id: int) -> dict | None:
        """课题页的展示封面：这个工作区最近一局用的课程（名称、图、每次课的名字），加上课上到第几次。没开过局返回 None。"""
        with self._sessions() as db:
            game = db.scalar(select(Game).where(Game.workspace_id == workspace_id)
                             .order_by(Game.archived_at.is_not(None), Game.id.desc()).limit(1))
            course = self._courses.get(game.course_ref) if game else None
            if course is None:
                return None
            lessons = sorted({s.lesson for s in course.stages})
            make = getattr(course, "cover", None)
            info = dict(make()) if make else {"name": getattr(course, "name", game.course_ref), "lessons": []}
            names = list(info.get("lessons") or [])
            names += [f"第 {n} 次课" for n in lessons[len(names):]]
            if game.last_lesson:
                lessons = [n for n in lessons if n <= game.last_lesson]
            lesson_of = {s.key: s.lesson for s in course.stages}
            now = lesson_of.get(game.stage) if game.stage else None
            done = game.finished_at is not None
            info["lessons"] = [{"name": names[i] if i < len(names) else f"第 {n} 次课",
                                "state": "d" if done or (now and n < now) else "c" if n == now else ""}
                               for i, n in enumerate(lessons)]
            info["status"] = "已结束" if done else "未开始" if now is None else f"第 {now} 次课进行中"
            info["trial"] = bool(game.last_lesson)
            return info

    def version(self, game_id: int) -> int:
        with self._sessions() as db:
            return db.get(Game, game_id).version

    def unchanged(self, workspace_id: int, user_id: int, since: int) -> int | None:
        """每台电脑每隔两秒问一次的就是这句，所以只查一次库：这个人还在这个班、这一局还是这个版本，返回局的编号。
        其余情况（有变化、没开局、没权限）都返回 None，由正常流程去处理。"""
        with self._sessions() as db:
            return db.execute(_UNCHANGED, {"workspace": workspace_id, "user": user_id, "since": since}).scalar()

    # ---------- 内部 ----------

    def _load(self, db: Session, game_id: int, ctx: Context, lock: bool = False) -> tuple[Game, Context]:
        """取出这一局，并按成员关系重新核对身份：只认后台登记的角色。"""
        game = db.scalar(select(Game).where(Game.id == game_id).with_for_update()) if lock else db.get(Game, game_id)
        if game is None:
            raise GameError("没有这一局")
        ctx = resolve_context(db, ctx.user_id, game.workspace_id)
        return game, ctx

    def _mutable(self, db: Session, game_id: int, ctx: Context) -> tuple[Game, Context, object, list[Stage]]:
        game, ctx = self._load(db, game_id, ctx, lock=True)
        if game.archived_at is not None:
            raise GameError("这一局已经归档")
        if game.finished_at is not None:
            raise GameError("这一局已经结束")
        course = self._courses[game.course_ref]
        return game, ctx, course, course.stages

    @staticmethod
    def _stage(stages: list[Stage], key: str | None) -> Stage | None:
        return next((s for s in stages if s.key == key), None)

    def _state(self, db: Session, game: Game) -> GameState:
        teams = db.scalars(select(Team).where(Team.game_id == game.id).order_by(Team.id)).all()
        names = {t.id: t.name for t in teams}
        members: dict[int, list[int]] = {t.id: [] for t in teams}
        for m in db.scalars(select(TeamMember).where(TeamMember.game_id == game.id).order_by(TeamMember.id)):
            members[m.team_id].append(m.user_id)
        elapsed = (self._now() - game.stage_opened_at).total_seconds() / 60 if game.stage_opened_at else 0.0
        state = GameState(seed=game.seed, stage=game.stage, stage_minutes=elapsed, finished=game.finished_at is not None,
                          teams=[TeamInfo(t.name, t.company, t.npc, tuple(members[t.id])) for t in teams])
        events = db.scalars(select(GameEvent).where(GameEvent.game_id == game.id).order_by(GameEvent.id)).all()
        gone_events, gone_decisions = self._undone(events)
        for d in db.scalars(select(Decision).where(Decision.game_id == game.id).order_by(Decision.id)):
            if d.id in gone_decisions:
                continue
            state.decisions.setdefault(d.stage, {})[names[d.team_id]] = d.payload
            state._history.setdefault((d.stage, names[d.team_id]), []).append(d.payload)
            (state.defaulted.add if d.user_id is None else state.defaulted.discard)((d.stage, names[d.team_id]))
        opened = None  # (阶段, 开启时间)：到下一个阶段开启为止，算这个阶段上了多久
        for e in events:
            if e.id in gone_events:
                continue
            if e.kind == "open":
                if opened:
                    state.spent[opened[0]] = state.spent.get(opened[0], 0.0) + max(0.0, (e.created_at - opened[1]).total_seconds() / 60)
                opened = (e.stage, e.created_at)
            if e.kind == "result":
                state.results[e.stage] = e.payload
            elif e.kind == "record":
                state.records.setdefault(e.stage, []).append(e.payload)
            elif e.kind == "talk" and e.payload.get("team") in names.values():
                state.talks.setdefault(e.stage, {}).setdefault(e.payload["team"], []).append(
                    {"q": e.payload["q"], "a": e.payload["a"]})
            elif e.kind == "reject" and e.payload.get("team") in names.values():
                state.rejected.setdefault(e.stage, {}).setdefault(e.payload["team"], []).append(
                    {"answer": e.payload.get("answer") or {}, "error": e.payload.get("error", "")})
        if opened:
            until = game.finished_at or self._now()
            state.spent[opened[0]] = state.spent.get(opened[0], 0.0) + max(0.0, (until - opened[1]).total_seconds() / 60)
        return state

    @staticmethod
    def _undone(events) -> tuple[set[int], set[int]]:
        """老师撤回过的步骤产生的记录：（事件编号，系统代填的编号）。记录都留着，只是不再算数。"""
        undos = [e.payload for e in events if e.kind == "undo"]
        return {i for u in undos for i in u["events"]}, {i for u in undos for i in u["decisions"]}

    @staticmethod
    def _required(course, stage: Stage, state: GameState) -> list[str]:
        """这个阶段要等哪些组提交。默认是全部学生组；课程插件可以用 required_teams 缩小范围。"""
        custom = getattr(course, "required_teams", None)
        return custom(stage.key, state) if custom else [t.name for t in state.teams if not t.npc]

    @staticmethod
    def _require_teacher(ctx: Context) -> None:
        if ctx.role != "teacher":
            raise GameError("只有老师可以做这个操作")

    def _close(self, db: Session, game: Game, course, stage: Stage, ctx: Context) -> tuple[list[int], list[int]]:
        """关闭当前阶段：先检查能不能结束，再给没交的组代填默认选项，最后让课程插件算结果。
        返回产生的记录（事件编号，代填编号），撤回时用。"""
        now, filled = self._now(), []
        state = self._state(db, game)
        teams = {t.name: t for t in db.scalars(select(Team).where(Team.game_id == game.id))}
        if stage.form:
            waiting = [t for t in self._required(course, stage, state) if t not in state.decisions.get(stage.key, {})]
            timed_out = game.stage_deadline is not None and now >= game.stage_deadline
            if stage.ends == "timer" and not timed_out:
                raise GameError("这个阶段在倒计时结束前不能提前结束")
            if stage.ends == "timer_or_all" and not timed_out and waiting:
                raise GameError(f"还有组没提交：{'、'.join(waiting)}。等倒计时结束，或全部提交后再结束")
            for team in state.teams:
                if team.name not in state.decisions.get(stage.key, {}):
                    payload = course.default(stage.key, state, team.name)
                    if payload is not None:
                        filled.append(Decision(game_id=game.id, team_id=teams[team.name].id, stage=stage.key,
                                               payload=payload, user_id=None))
            db.add_all(filled)
            db.flush()
            state = self._state(db, game)
        result = course.close(stage.key, state)
        events = []
        if result is not None:
            events.append(GameEvent(game_id=game.id, kind="result", stage=stage.key, payload=result, user_id=ctx.user_id))
            db.add_all(events)
            db.flush()
        return [e.id for e in events], [d.id for d in filled]

    # ---------- 老师的操作 ----------

    def advance(self, game_id: int, ctx: Context) -> None:
        """结束当前阶段，开启下一个。"""
        with self._sessions.begin() as db:
            game, ctx, course, stages = self._mutable(db, game_id, ctx)
            self._require_teacher(ctx)
            current = self._stage(stages, game.stage)
            events, decisions = self._close(db, game, course, current, ctx) if current else ([], [])
            back = {"stage": game.stage, "opened": game.stage_opened_at and game.stage_opened_at.isoformat(),
                    "deadline": game.stage_deadline and game.stage_deadline.isoformat(), "events": events, "decisions": decisions}
            index = stages.index(current) + 1 if current else 0
            now = self._now()
            if index >= len(stages) or (game.last_lesson is not None and stages[index].lesson > game.last_lesson):
                game.stage, game.stage_opened_at, game.stage_deadline, game.finished_at = None, None, None, now
                db.add(GameEvent(game_id=game.id, kind="finish", stage=current.key, payload={"back": back}, user_id=ctx.user_id, created_at=now))
            else:
                nxt = stages[index]
                game.stage, game.stage_opened_at = nxt.key, now
                game.stage_deadline = now + timedelta(minutes=nxt.minutes) if nxt.minutes else None
                db.add(GameEvent(game_id=game.id, kind="open", stage=nxt.key, payload={"back": back}, user_id=ctx.user_id, created_at=now))
            game.version += 1

    def _last_step(self, db: Session, game: Game) -> GameEvent:
        """老师最近一次“下一步”。新阶段里已经有人提交、对话或录入过，就不能再撤回。"""
        events = db.scalars(select(GameEvent).where(GameEvent.game_id == game.id).order_by(GameEvent.id)).all()
        gone, filled = self._undone(events)
        step = next((e for e in reversed(events) if e.kind in ("open", "finish") and e.id not in gone), None)
        if step is None or "back" not in step.payload:
            raise GameError("没有可以撤回的步骤")
        if step.kind == "open" and (
                any(e.id > step.id and e.stage == step.stage and e.kind in ("record", "talk") for e in events)
                or any(i not in filled for i in db.scalars(select(Decision.id).where(Decision.game_id == game.id, Decision.stage == step.stage)))):
            raise GameError("这个阶段已经有提交或录入，不能撤回了")
        return step

    def undo(self, game_id: int, ctx: Context, version: int) -> None:
        """撤回误点的“下一步”：回到上一个阶段，各组交过的都在，倒计时接着剩下的走。课刚结束时也能撤回。
        version 是老师看到的版本：页面已经过时就不撤，免得连点两下退了两步。"""
        with self._sessions.begin() as db:
            game, ctx = self._load(db, game_id, ctx, lock=True)
            self._require_teacher(ctx)
            if game.archived_at is not None:
                raise GameError("这一局已经归档")
            if game.version != version:
                raise GameError("课堂刚刚有变化，请看一眼现在的阶段再决定")
            step, now = self._last_step(db, game), self._now()
            back, away = step.payload["back"], now - step.created_at
            later = lambda moment: datetime.fromisoformat(moment) + away if moment else None
            game.stage, game.finished_at = back["stage"], None
            game.stage_opened_at, game.stage_deadline = later(back["opened"]), later(back["deadline"])
            db.add(GameEvent(game_id=game.id, kind="undo", stage=back["stage"] or "", user_id=ctx.user_id, created_at=now, payload={
                "from": step.stage, "events": [step.id, *back["events"]], "decisions": back["decisions"]}))
            game.version += 1

    def extend(self, game_id: int, ctx: Context, minutes: int) -> None:
        with self._sessions.begin() as db:
            game, ctx, course, stages = self._mutable(db, game_id, ctx)
            self._require_teacher(ctx)
            stage = self._stage(stages, game.stage)
            if stage is None or game.stage_deadline is None:
                raise GameError("当前阶段没有倒计时")
            used = sum(e.payload["minutes"] for e in db.scalars(select(GameEvent).where(
                GameEvent.game_id == game.id, GameEvent.kind == "extend", GameEvent.stage == stage.key)))
            if minutes <= 0 or used + minutes > stage.extend_minutes:
                raise GameError(f"这个阶段最多还能延长 {stage.extend_minutes - used} 分钟")
            game.stage_deadline += timedelta(minutes=minutes)
            db.add(GameEvent(game_id=game.id, kind="extend", stage=stage.key, payload={"minutes": minutes},
                             user_id=ctx.user_id))
            game.version += 1

    # ---------- 老师分组 ----------

    def roster(self, game_id: int, ctx: Context) -> dict:
        """老师分组用：班里的学生（谁打开过平台）、各组现在的成员。"""
        with self._sessions() as db:
            game, ctx = self._load(db, game_id, ctx)
            self._require_teacher(ctx)
            people = db.execute(select(User.id, User.display_name, User.last_login_at).join(
                Membership, Membership.user_id == User.id).where(
                Membership.space_id == ctx.space_id, Membership.role == "student", Membership.active).order_by(User.id)).all()
            teams = db.scalars(select(Team).where(Team.game_id == game.id).order_by(Team.id)).all()
            seats = {m.user_id: m.team_id for m in db.scalars(select(TeamMember).where(TeamMember.game_id == game.id))}
            names = {t.id: t.name for t in teams}
            return {"students": [{"id": uid, "name": name or f"（还没登录过的学生 {uid}）", "logged_in": seen is not None,
                                  "team": names.get(seats.get(uid))} for uid, name, seen in people],
                    "teams": [{"name": t.name, "company": t.company, "npc": t.npc,
                               "members": [u for u, tid in seats.items() if tid == t.id]} for t in teams],
                    "started": game.stage is not None or game.finished_at is not None,
                    "locked": game.archived_at is not None or game.finished_at is not None}

    def set_team(self, game_id: int, ctx: Context, user_id: int, team: str | None) -> None:
        """老师把一个学生放进某一组，或者移出（team 为空）。课已经开始也可以换：以后交的算新组的，已经交过的留在原组。"""
        with self._sessions.begin() as db:
            game, ctx, course, stages = self._mutable(db, game_id, ctx)
            self._require_teacher(ctx)
            member = db.scalar(select(Membership).where(Membership.space_id == ctx.space_id, Membership.user_id == user_id,
                                                        Membership.role == "student", Membership.active))
            if member is None:
                raise GameError("这个人不是这个班的学生")
            target = None
            if team:
                target = db.scalar(select(Team).where(Team.game_id == game.id, Team.name == team))
                if target is None or target.npc:
                    raise GameError("没有这个组，或者这是系统对手")
            seat = db.scalar(select(TeamMember).where(TeamMember.game_id == game.id, TeamMember.user_id == user_id))
            before = db.get(Team, seat.team_id).name if seat else None
            if (seat and target and seat.team_id == target.id) or (seat is None and target is None):
                return
            if seat is not None:
                db.delete(seat)
                db.flush()
            if target is not None:
                db.add(TeamMember(game_id=game.id, team_id=target.id, user_id=user_id))
            db.add(GameEvent(game_id=game.id, kind="team", stage=game.stage or "", user_id=ctx.user_id,
                             payload={"student": user_id, "from": before, "to": team or None}))
            game.version += 1

    # ---------- 成绩册 ----------

    def gradebook(self, game_id: int, ctx: Context) -> dict:
        """老师看的成绩册：小组成绩、每个人的贡献比例和换算后的个人成绩。课上完以后也能看。"""
        with self._sessions() as db:
            game, ctx = self._load(db, game_id, ctx)
            self._require_teacher(ctx)
            make = getattr(self._courses[game.course_ref], "scorebook", None)
            if make is None:
                raise GameError("这门课没有评分")
            state = self._state(db, game)
            book = make(state)
            blocks = [b for b in book["blocks"] if game.last_lesson is None or b["lesson"] <= game.last_lesson]
            names = dict(db.execute(select(User.id, User.display_name).join(TeamMember, TeamMember.user_id == User.id).where(
                TeamMember.game_id == game.id)).all())
            numbers = dict(db.execute(select(RosterEntry.user_id, RosterEntry.student_no).where(
                RosterEntry.workspace_id == game.workspace_id, RosterEntry.user_id.is_not(None), RosterEntry.role == "student")).all())
            saved = {e.payload["team"]: {int(k): v for k, v in e.payload["shares"].items()} for e in db.scalars(select(GameEvent).where(
                GameEvent.game_id == game.id, GameEvent.kind == "shares").order_by(GameEvent.id))}
        teams = []
        for t in state.teams:
            if t.npc:
                continue
            shares = saved.get(t.name)
            stale = shares is not None and set(shares) != set(t.members)  # 定了比例之后组员变了：回到平均分配，提醒老师重新定
            if shares is None or stale:
                shares = dict(zip(t.members, grades.even_shares(len(t.members)))) if t.members else {}
            score, graded = grades.team_score(blocks, book["scores"], t.name)
            teams.append({
                "name": t.name, "title": f"{t.name} · {t.company}" if t.company and t.company != t.name else t.name,
                "score": score, "graded": graded, "stale": stale,
                "blocks": {b["id"]: book["scores"].get(b["id"], {}).get(t.name) for b in blocks},
                "members": [{"id": u, "name": names.get(u) or f"（还没登录过的学生 {u}）", "no": numbers.get(u, ""), "share": shares[u],
                             "score": grades.personal_score(score, shares[u], len(t.members))} for u in t.members]})
        return {"teams": teams, "blocks": [{k: b[k] for k in ("id", "name", "lesson", "weight")} for b in blocks],
                "rule": {"strength": grades.STRENGTH, "lowest": grades.LOWEST, "highest": grades.HIGHEST},
                "locked": game.archived_at is not None}

    def set_shares(self, game_id: int, ctx: Context, team: str, shares: dict[int, float]) -> None:
        """老师定一个组的贡献比例。课上完之后也能改，归档了就不能改。每次改都留记录，以最后一次为准。"""
        with self._sessions.begin() as db:
            game, ctx = self._load(db, game_id, ctx, lock=True)
            self._require_teacher(ctx)
            if game.archived_at is not None:
                raise GameError("这一局已经归档")
            target = db.scalar(select(Team).where(Team.game_id == game.id, Team.name == team))
            if target is None or target.npc:
                raise GameError("没有这个组，或者这是系统对手")
            try:
                shares = grades.check_shares(shares, list(db.scalars(select(TeamMember.user_id).where(TeamMember.team_id == target.id))))
            except ValueError as exc:
                raise GameError(str(exc)) from exc
            db.add(GameEvent(game_id=game.id, kind="shares", stage=game.stage or "", user_id=ctx.user_id,
                             payload={"team": team, "shares": {str(k): v for k, v in shares.items()}}))

    def record(self, game_id: int, ctx: Context, payload: dict) -> None:
        """老师录入现场发生的事（如举牌结果）。录错了再录一次，由课程插件决定怎么取舍。"""
        with self._sessions.begin() as db:
            game, ctx, course, stages = self._mutable(db, game_id, ctx)
            self._require_teacher(ctx)
            if game.stage is None:
                raise GameError("这一局还没开始")
            try:
                payload = course.validate_record(game.stage, payload, self._state(db, game))
            except ValueError as exc:
                raise GameError(str(exc)) from exc
            db.add(GameEvent(game_id=game.id, kind="record", stage=game.stage, payload=payload, user_id=ctx.user_id))
            self._light_up(db, game, course, payload)
            game.version += 1

    def _light_up(self, db: Session, game: Game, course, payload: dict) -> None:
        """老师确认了分数：把分数落到这些组此刻每个成员的知识点上（以后调了分组，已记的不变）。"""
        make = getattr(course, "knowledge", None)
        graded = payload.get("scores") if isinstance(payload, dict) else None
        if make is None or not isinstance(graded, dict):
            return
        db.flush()
        state, now = self._state(db, game), self._now()
        for team in state.teams:
            if team.name not in graded or not team.members:
                continue
            lit = make(state, team.name)
            rows = {**{code: None for code in lit.get("touched", [])}, **lit.get("scores", {})}
            touches, minutes = lit.get("touches") or {}, lit.get("minutes") or {}
            for user_id in team.members:
                have = {m.point_code: m for m in db.scalars(select(KnowledgeMark).where(
                    KnowledgeMark.user_id == user_id, KnowledgeMark.game_id == game.id))}
                for code, score in rows.items():
                    mark, n, m = have.get(code), max(1, int(touches.get(code, 1))), round(float(minutes.get(code, 0.0)), 1)
                    if mark is None:
                        db.add(KnowledgeMark(user_id=user_id, point_code=code, game_id=game.id, course_ref=game.course_ref,
                                             score=score, touches=n, minutes=m, created_at=now, updated_at=now))
                    elif (mark.score, mark.touches, mark.minutes) != (score, max(mark.touches, n), max(mark.minutes, m)):
                        mark.score, mark.touches, mark.minutes, mark.updated_at = score, max(mark.touches, n), max(mark.minutes, m), now

    # ---------- 学生的操作 ----------

    def submit(self, game_id: int, ctx: Context, payload: dict) -> None:
        with self._sessions.begin() as db:
            game, ctx, course, stages = self._mutable(db, game_id, ctx)
            member = db.scalar(select(TeamMember).where(TeamMember.game_id == game.id,
                                                        TeamMember.user_id == ctx.user_id))
            if member is None:
                raise GameError("你不在这一局的任何组里")
            stage = self._stage(stages, game.stage)
            if stage is None or not stage.form:
                raise GameError("当前阶段不需要填报")
            if game.stage_deadline is not None and self._now() >= game.stage_deadline:
                raise GameError("这个阶段的填报已经截止")
            team = db.get(Team, member.team_id)
            try:
                payload = course.validate(stage.key, payload, self._state(db, game), team.name)
            except ValueError as exc:
                # 被拦下的提交也记一笔：课程可以据此给出渐进的提示（如错满几次给顺序），老师也能看出卡在哪
                error = str(exc)
                db.add(GameEvent(game_id=game.id, kind="reject", stage=stage.key, user_id=ctx.user_id,
                                 payload={"team": team.name, "error": error[:500], "answer": payload if isinstance(payload, dict) else {}}))
                game.version += 1
            else:
                error = None
                db.add(Decision(game_id=game.id, team_id=team.id, stage=stage.key, payload=payload, user_id=ctx.user_id))
                game.version += 1
        if error is not None:
            raise GameError(error)

    # ---------- 学生上传文件 ----------

    def upload_slot(self, game_id: int, ctx: Context, field: str) -> dict:
        """上传之前：这个人在哪个组、当前阶段有没有这一项文件、允许什么格式和多大。不行就抛 GameError。"""
        with self._sessions() as db:
            game, ctx, course, stages = self._mutable(db, game_id, ctx)
            member = db.scalar(select(TeamMember).where(TeamMember.game_id == game.id, TeamMember.user_id == ctx.user_id))
            if member is None:
                raise GameError("你不在这一局的任何组里")
            if game.stage_deadline is not None and self._now() >= game.stage_deadline:
                raise GameError("这个阶段的提交已经截止")
            spec = getattr(course, "file_field", lambda *_: None)(game.stage, field)
            if spec is None:
                raise GameError("这一步没有要上传的文件")
            return {"game": game.id, "team": member.team_id, "stage": game.stage, "field": field, "user": ctx.user_id, **spec}

    def save_upload(self, slot: dict, token: str, name: str, size: int, path: str) -> None:
        with self._sessions.begin() as db:
            db.add(UploadedFile(token=token, game_id=slot["game"], team_id=slot["team"], user_id=slot["user"], stage=slot["stage"],
                                field=slot["field"], name=name, size=size, path=path))

    def open_file(self, token: str, ctx_user: int) -> UploadedFile:
        """取一个上传的文件：同组的成员和这个班的任课老师能看，别人一律当作没有这个文件。"""
        with self._sessions() as db:
            f = db.scalar(select(UploadedFile).where(UploadedFile.token == token))
            if f is None:
                raise GameError("没有这个文件")
            game = db.get(Game, f.game_id)
            if db.scalar(select(TeamMember).where(TeamMember.team_id == f.team_id, TeamMember.user_id == ctx_user)) is None:
                try:
                    role = resolve_context(db, ctx_user, game.workspace_id).role
                except Exception:  # 不是这个班的人、工作区已归档：都当作看不了
                    role = None
                if role != "teacher":
                    raise GameError("没有这个文件")
            db.expunge(f)
            return f

    # ---------- 和课里的 AI 角色对话 ----------

    def _seat(self, db: Session, game: Game, ctx: Context, course) -> Seat:
        member = db.scalar(select(TeamMember).where(TeamMember.game_id == game.id, TeamMember.user_id == ctx.user_id))
        if member is None:
            raise GameError("你不在这一局的任何组里")
        team = db.get(Team, member.team_id).name
        state = self._state(db, game)
        make = getattr(course, "role", None)
        spec = make(game.stage, state, team) if make and game.stage else None
        if not spec:
            raise GameError("这个阶段没有可以对话的角色")
        if game.stage_deadline is not None and self._now() >= game.stage_deadline:
            raise GameError("这个阶段已经截止")
        asked = state.talks.get(game.stage, {}).get(team, [])
        return Seat(game.stage, team, spec["name"], spec["prompt"], tuple((t["q"], t["a"]) for t in asked),
                    max(0, int(spec["turns"]) - len(asked)))

    def talk_seat(self, game_id: int, ctx: Context) -> Seat:
        """开口之前：取出角色设定和已谈过的内容。次数用完、阶段截止、不在组里都会拒绝。"""
        with self._sessions() as db:
            game, ctx = self._load(db, game_id, ctx)
            if game.archived_at is not None or game.finished_at is not None:
                raise GameError("这一局已经结束")
            seat = self._seat(db, game, ctx, self._courses[game.course_ref])
        if seat.left <= 0:
            raise GameError(f"和{seat.name}的对话次数已经用完")
        return seat

    def talk_save(self, game_id: int, ctx: Context, stage: str, question: str, answer: str) -> int:
        """记下一问一答，返回这个组还能问几次。模型回答期间阶段已经换了，就不记。"""
        with self._sessions.begin() as db:
            game, ctx, course, _ = self._mutable(db, game_id, ctx)
            if game.stage != stage:
                raise GameError("这个阶段已经结束")
            seat = self._seat(db, game, ctx, course)
            if seat.left <= 0:
                raise GameError(f"和{seat.name}的对话次数已经用完")
            db.add(GameEvent(game_id=game.id, kind="talk", stage=stage, user_id=ctx.user_id,
                             payload={"team": seat.team, "q": question, "a": answer}))
            game.version += 1
            return seat.left - 1

    # ---------- 查看 ----------

    def brief(self, ctx: Context) -> str:
        """这个人所在工作区里正在进行的一局，现在是什么情况。给助手看，让它知道课上到哪了、这个人看到了什么。
        没有进行中的一局，或者课程没有提供摘要，返回空字符串。"""
        if ctx.workspace_id is None:
            return ""
        game_id = self.active(ctx.workspace_id)
        if game_id is None:
            return ""
        with self._sessions() as db:
            game, ctx = self._load(db, game_id, ctx)
            course = self._courses.get(game.course_ref)
            make = getattr(course, "brief", None)
            if make is None:
                return ""
            state = self._state(db, game)
            team = next((t.name for t in state.teams if ctx.user_id in t.members), None)
            return make(state, team, ctx.role) or ""

    def state(self, game_id: int) -> GameState:
        with self._sessions() as db:
            return self._state(db, db.get(Game, game_id))

    def _snapshot(self, game: Game) -> _Snapshot:
        """这一局的现成状态；比 game 旧就重新读。调用时要拿着这一局的锁。"""
        with self._guard:
            kept = self._snapshots.get(game.id)
        if kept is None or kept.game.version < game.version:
            with self._sessions() as db:
                fresh = db.get(Game, game.id)
                try:
                    undo = self._last_step(db, fresh).payload["back"]["stage"] or ""
                except GameError:
                    undo = None
                kept = _Snapshot(fresh, self._state(db, fresh), self._now(), undo)
        with self._guard:
            self._snapshots[game.id] = kept
            self._snapshots.move_to_end(game.id)
            while len(self._snapshots) > self.KEEP:
                self._snapshots.popitem(last=False)
        return kept

    def view(self, game_id: int, ctx: Context) -> dict:
        return json.loads(self.view_json(game_id, ctx))

    def view_json(self, game_id: int, ctx: Context) -> str:
        """这个人此刻看到的一局：通用部分由引擎给，课程内容由插件按身份给。
        课程内容同一版本、同一组的人看到的一样，只算一次；有的内容按阶段开了几分钟放出，所以每过一分钟重算。"""
        with self._sessions() as db:
            game, ctx = self._load(db, game_id, ctx)
        with self._guard:
            busy = self._busy.setdefault(game_id, threading.Lock())
        with busy:
            snapshot, now = self._snapshot(game), self._now()
            game, state = snapshot.game, snapshot.state_at(now)
            course = self._courses[game.course_ref]
            team = next((t.name for t in state.teams if ctx.user_id in t.members), None)
            minute, content = snapshot.pages.get((team, ctx.role), (None, ""))
            if minute != int(state.stage_minutes):
                content = json.dumps(course.view(state, team, ctx.role), ensure_ascii=False)
                snapshot.pages[(team, ctx.role)] = (int(state.stage_minutes), content)
        current = self._stage(course.stages, game.stage)
        shown = [s for s in course.stages if game.last_lesson is None or s.lesson <= game.last_lesson]  # 体验班只列出开放的几次课
        position = shown.index(current) if current else (len(shown) if game.finished_at else -1)
        head = {
            "game": game.id, "version": game.version, "role": ctx.role, "team": team,
            "now": _iso(now), "finished": game.finished_at is not None,
            "archived": game.archived_at is not None,
            "stage": current and {"key": current.key, "name": current.name, "lesson": current.lesson,
                                  "form": current.form, "ends": current.ends,
                                  "opened_at": _iso(game.stage_opened_at), "deadline": _iso(game.stage_deadline)},
            "stages": [{"key": s.key, "name": s.name, "lesson": s.lesson,
                        "status": "done" if i < position else "current" if i == position else "todo"}
                       for i, s in enumerate(shown)],
            "trial": game.last_lesson,
        }
        if ctx.role == "teacher":
            head["undo"] = None if game.archived_at else snapshot.undo
        if ctx.role == "teacher" and current and current.form:
            done = state.decisions.get(current.key, {})
            head["submitted"] = {t: t in done for t in self._required(course, current, state)}
        return f'{json.dumps(head, ensure_ascii=False)[:-1]}, "course": {content}}}'
