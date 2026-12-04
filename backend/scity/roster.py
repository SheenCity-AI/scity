"""班级名单：开课时只有姓名和学号，学生第一次打开平台时用这两样对上自己，自动进班、进组、领点数。

名单由官方后台写入（add），学生自己认领（claim）。老师的“学号”是系统生成的一次性教师码：
老师能看全班成绩，不能让人猜到学号就进来。
"""
from __future__ import annotations

import re
import secrets
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from .knowledge import KnowledgeMap
from .models import Game, Membership, RosterEntry, Team, TeamMember, Workspace, utcnow
from .spaces import SpaceService
from .wallet import WalletService

CODE_LETTERS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # 去掉了容易看错的 I L O 0 1


class RosterError(ValueError):
    """message 是给用户看的原因。"""


def clean(text: str) -> str:
    return re.sub(r"\s+", "", str(text or ""))


class Roster:
    def __init__(self, sessions: sessionmaker, spaces: SpaceService, wallets: WalletService):
        self._sessions, self._spaces, self._wallets = sessions, spaces, wallets
        self._knowledge = KnowledgeMap(sessions)

    def check(self, rows: list[dict]) -> list[str]:
        """导入前逐行检查，返回全部问题（第几行、什么错）；没有问题返回空列表。行号按 Excel 算，第 1 行是表头。"""
        problems, seen = [], {}
        for i, row in enumerate(rows, 2):
            name, no = clean(row.get("name")), clean(row.get("student_no")).upper()
            if not name:
                problems.append(f"第 {i} 行没有姓名")
            if row.get("role", "student") == "student":
                if not no:
                    problems.append(f"第 {i} 行没有学号")
                elif no in seen:
                    problems.append(f"第 {i} 行的学号和第 {seen[no]} 行重复")
                seen.setdefault(no, i)
            elif row["role"] != "teacher":
                problems.append(f"第 {i} 行的身份只能是学生或老师")
            if row.get("major_code") and self._knowledge.find_major(row.get("level", ""), row["major_code"]) is None:
                problems.append(f"第 {i} 行：专业目录里没有“{row.get('level', '')} {row['major_code']}”")
        return problems

    def add(self, workspace_id: int, rows: list[dict], points: int = 0, expires_at: datetime | None = None) -> dict:
        """把名单写进一个课题。有一行不对就整份不写。同一份名单再导一次只更新还没认领的人，不会重复。
        返回新增和更新的人数，以及新生成的教师码 {老师姓名: 教师码}。"""
        if problems := self.check(rows):
            raise RosterError("；".join(problems))
        added = updated = 0
        codes: dict[str, str] = {}
        with self._sessions.begin() as db:
            if db.get(Workspace, workspace_id) is None:
                raise RosterError("没有这个课题")
            old = db.scalars(select(RosterEntry).where(RosterEntry.workspace_id == workspace_id)).all()
            by_no = {e.student_no: e for e in old if e.role == "student"}
            by_teacher = {e.name: e for e in old if e.role == "teacher"}
            for row in rows:
                role, name = row.get("role", "student"), clean(row["name"])
                entry = by_teacher.get(name) if role == "teacher" else by_no.get(clean(row["student_no"]).upper())
                if entry is None:
                    no = "".join(secrets.choice(CODE_LETTERS) for _ in range(10)) if role == "teacher" else clean(row["student_no"]).upper()
                    entry = RosterEntry(workspace_id=workspace_id, role=role, student_no=no)
                    db.add(entry)
                    added += 1
                    if role == "teacher":
                        codes[name] = no
                elif entry.user_id is not None:
                    continue
                else:
                    updated += 1
                entry.name, entry.level, entry.major_code = name, row.get("level") or "", row.get("major_code") or ""
                entry.team, entry.points, entry.expires_at = row.get("team") or "", points, expires_at
        return {"added": added, "updated": updated, "codes": codes}

    def claim(self, user_id: int, name: str, student_no: str) -> list[str]:
        """用姓名和学号认领名单上的自己，返回进了哪些课题。重复认领不会重复发点数。"""
        name, no = clean(name), clean(student_no).upper()
        with self._sessions.begin() as db:
            found = db.execute(select(RosterEntry, Workspace).join(Workspace, Workspace.id == RosterEntry.workspace_id).where(
                RosterEntry.name == name, RosterEntry.student_no == no, Workspace.archived_at.is_(None)).with_for_update(of=RosterEntry)).all()
            if not name or not no or not found:
                raise RosterError("名单里没有找到，请核对姓名和学号，或者问老师")
            open_ = [(e, w) for e, w in found if e.user_id in (None, user_id)]
            if not open_:
                raise RosterError("这个学号已经有人用了。如果不是你本人，请告诉老师")
            for entry, workspace in open_:
                role = db.scalar(select(Membership.role).where(Membership.user_id == user_id, Membership.active,
                                                               Membership.space_id == workspace.space_id))
                if role not in (None, entry.role):
                    raise RosterError("你在这个班里已经有别的身份，请联系我们处理")
            for entry, _ in open_:
                if entry.user_id is None:
                    entry.user_id, entry.bound_at = user_id, utcnow()
            schools = {w.id: w.space.parent_id for _, w in open_}
        for entry, workspace in open_:  # 下面每一步重复做都没有副作用；中途断了，再认领一次就补齐
            self._enter(user_id, entry, workspace, schools[workspace.id])
        return [w.name for _, w in open_]

    def _enter(self, user_id: int, entry: RosterEntry, workspace: Workspace, school: int | None) -> None:
        self._spaces.set_display_name(user_id, entry.name)
        self._spaces.add_member(user_id, workspace.space_id, entry.role)
        if entry.major_code and (major := self._knowledge.find_major(entry.level, entry.major_code)):
            self._knowledge.set_major(user_id, major)
        ref = f"course-{workspace.id}"
        if entry.points and not self._wallets.has_grant(user_id, ref):
            self._wallets.grant(entry.points, ref, user_id=user_id, space_id=school, expires_at=entry.expires_at)
        if entry.team and entry.role == "student":
            with self._sessions.begin() as db:
                game = db.scalar(select(Game).where(Game.workspace_id == workspace.id, Game.archived_at.is_(None),
                                                    Game.finished_at.is_(None)).with_for_update())
                team = game and db.scalar(select(Team).where(Team.game_id == game.id, Team.name == entry.team, Team.npc.is_(False)))
                if team and db.scalar(select(TeamMember.id).where(TeamMember.game_id == game.id, TeamMember.user_id == user_id)) is None:
                    db.add(TeamMember(game_id=game.id, team_id=team.id, user_id=user_id))
                    game.version += 1
