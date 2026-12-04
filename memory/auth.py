"""Member authentication, personal tokens, privacy pause toggle, and immutable decision auditing."""

import hashlib
import re
import secrets
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from memory.db import database_engine, session
from memory.models import MEMBER_ROLES, AuditDecision, Member, MemberToken, RecordingPause

ROLE_LABELS = {"admin": "管理员", "manager": "管理者", "member": "培养成员"}
MEMBER_ID = re.compile(r"[^\s/?#%\\]{1,64}")


class Refused(Exception):
    """Rule refusal with an actionable Chinese message surfaced to humans and Agents."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Actor:
    id: str
    name: str
    role: str
    via: str = "web"
    agent: str = ""
    machine: str = ""
    operator: bool = False
    recording_paused: bool = False

    @property
    def manages(self) -> bool:
        return self.role in ("admin", "manager")

    @property
    def admin(self) -> bool:
        return self.role == "admin"


Identify = Callable[[str | None], Actor | None]


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def gate(operator_token: str, operator: str) -> Identify:
    """Resolve an Authorization Bearer header into an Actor."""
    expected = operator_token.encode("utf-8")

    def identify(authorization: str | None) -> Actor | None:
        scheme, _, token = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            return None
        if expected and secrets.compare_digest(token.encode("utf-8"), expected):
            paused = False
            try:
                engine = database_engine()
            except KeyError:
                return Actor(operator, operator, "admin", operator=True)
            with Session(engine) as db:
                row = db.get(Member, operator)
                if row is not None:
                    if not row.active:
                        return None
                    paused = bool(row.recording_paused)
                    return Actor(row.id, row.name, row.role, operator=True, recording_paused=paused)
            return Actor(operator, operator, "admin", operator=True, recording_paused=paused)
        try:
            engine = database_engine()
        except KeyError:
            return None
        with Session(engine) as db:
            member = db.scalar(
                select(Member)
                .join(MemberToken, MemberToken.member_id == Member.id)
                .where(
                    MemberToken.digest == token_digest(token),
                    MemberToken.revoked_at.is_(None),
                    Member.active,
                )
            )
            if not member:
                return None
            return Actor(
                member.id,
                member.name,
                member.role,
                recording_paused=bool(member.recording_paused),
            )

    return identify


@contextmanager
def acting(who: Actor) -> Iterator[Session]:
    """Transactional session that bootstraps the operator member row on first use."""
    with session() as db:
        if who.operator:
            created = db.scalar(
                insert(Member)
                .values(id=who.id, name=who.name, role="admin")
                .on_conflict_do_nothing()
                .returning(Member.id)
            )
            if created is not None:
                audit(db, who, "member.added", "member", who.id, note="初始化管理员", data={"role": "admin"})
        db.info["actor"] = who
        yield db


def audit(
    db: Session,
    who: Actor,
    action: str,
    target_type: str,
    target_id: str,
    *,
    note: str = "",
    data: dict[str, Any] | None = None,
) -> None:
    db.add(
        AuditDecision(
            actor_id=who.id,
            via=who.via,
            agent=who.agent,
            action=action,
            target_type=target_type,
            target_id=target_id,
            note=note,
            data=data or {},
        )
    )


def iso(moment: date | datetime | None) -> str | None:
    return moment.isoformat() if moment else None


def now() -> datetime:
    return datetime.now(timezone.utc)


def add_member(db: Session, who: Actor, member_id: str, name: str, role: str = "member") -> dict[str, Any]:
    if not who.admin:
        raise Refused("只有管理员可以添加成员", 403)
    member_id = member_id.strip()
    name = name.strip()
    if not MEMBER_ID.fullmatch(member_id):
        raise Refused("成员编号不能为空，且不能包含空白或路径字符", 400)
    if not name:
        raise Refused("成员姓名不能为空", 400)
    if role not in MEMBER_ROLES:
        raise Refused(f"角色必须是 {' / '.join(MEMBER_ROLES)}", 400)
    if db.get(Member, member_id) is not None:
        raise Refused(f"成员 {member_id} 已存在", 409)
    member = Member(id=member_id, name=name, role=role)
    db.add(member)
    audit(db, who, "member.added", "member", member_id, note=name, data={"role": role})
    return member_view(member)


def issue_token(db: Session, who: Actor, member_id: str, label: str = "") -> dict[str, Any]:
    if not who.admin and who.id != member_id:
        raise Refused("只能给自己签发令牌，或由管理员代签", 403)
    member = db.get(Member, member_id, with_for_update=True)
    if member is None or not member.active:
        raise Refused(f"成员 {member_id} 不存在或已停用", 404)
    count = db.scalar(select(func.count()).select_from(MemberToken).where(
        MemberToken.member_id == member_id, MemberToken.revoked_at.is_(None)))
    if count >= 10:
        raise Refused("每位成员最多保留 10 个有效令牌", 409)
    raw = "mem_" + secrets.token_urlsafe(32)
    row = MemberToken(digest=token_digest(raw), member_id=member_id, label=label.strip()[:120])
    db.add(row)
    audit(db, who, "token.issued", "member", member_id, note=row.label)
    return {"member_id": member_id, "label": row.label, "token": raw}


def set_recording_paused(db: Session, who: Actor, paused: bool) -> dict[str, Any]:
    member = db.get(Member, who.id, with_for_update=True)
    if member is None:
        raise Refused("当前成员记录不存在", 404)
    if paused != member.recording_paused:
        moment = now()
        if paused:
            member.recording_paused_at = moment
            db.add(RecordingPause(member_id=who.id, started_at=moment))
        else:
            member.recording_resumed_at = moment
            if member.recording_paused_at:
                interval = db.get(RecordingPause, (who.id, member.recording_paused_at))
                if interval:
                    interval.ended_at = moment
        member.recording_paused = paused
    audit(
        db,
        who,
        "member.recording_toggled",
        "member",
        who.id,
        note="已暂停记录" if paused else "已恢复记录",
        data={"recording_paused": bool(paused)},
    )
    return member_view(member)


def list_members(db: Session) -> list[dict[str, Any]]:
    rows = db.scalars(select(Member).order_by(Member.created_at.asc())).all()
    return [member_view(row) for row in rows]


def member_view(member: Member) -> dict[str, Any]:
    return {
        "id": member.id,
        "name": member.name,
        "role": member.role,
        "role_label": ROLE_LABELS.get(member.role, member.role),
        "active": bool(member.active),
        "recording_paused": bool(member.recording_paused),
        "created_at": iso(member.created_at),
    }


def member_tokens(db: Session, who: Actor, member_id: str):
    if who.id != member_id and not who.admin:
        raise Refused("只能管理自己的令牌", 403)
    if db.get(Member, member_id) is None:
        raise Refused("成员不存在", 404)
    return select(MemberToken).where(MemberToken.member_id == member_id)


def list_tokens(db: Session, who: Actor, member_id: str) -> list[dict[str, Any]]:
    rows = db.scalars(member_tokens(db, who, member_id).order_by(MemberToken.created_at))
    audit(db, who, "token.listed", "member", member_id)
    return [{"digest_prefix": r.digest[:8], "label": r.label, "created_at": iso(r.created_at),
             "revoked_at": iso(r.revoked_at)} for r in rows]


def revoke_token(db: Session, who: Actor, member_id: str, prefix: str) -> dict[str, Any]:
    stmt = member_tokens(db, who, member_id)
    if not re.fullmatch(r"[0-9a-f]{8}", prefix):
        raise Refused("令牌指纹必须为 8 位十六进制", 400)
    rows = db.scalars(stmt.where(MemberToken.digest.startswith(prefix)).with_for_update()).all()
    if not rows:
        raise Refused("找不到令牌", 404)
    if len(rows) != 1:
        raise Refused("令牌指纹有冲突", 409)
    row = rows[0]
    if row.revoked_at is None:
        row.revoked_at = now()
    audit(db, who, "token.revoked", "member", member_id, data={"digest_prefix": prefix})
    return {"digest_prefix": prefix, "revoked_at": iso(row.revoked_at)}


def update_member(db: Session, who: Actor, member_id: str, changes: dict) -> dict[str, Any]:
    if not who.admin:
        raise Refused("只有管理员可以修改成员", 403)
    # Serialize changes to the set of active administrators.
    db.execute(text("SELECT pg_advisory_xact_lock(68310429)"))
    row = db.get(Member, member_id, with_for_update=True)
    if row is None:
        raise Refused("成员不存在", 404)
    if "name" in changes:
        changes["name"] = (changes["name"] or "").strip()
        if not changes["name"]:
            raise Refused("成员姓名不能为空", 400)
    if changes.get("role", row.role) not in MEMBER_ROLES or changes.get("active", row.active) is None:
        raise Refused("成员角色或状态无效", 400)
    if row.active and row.role == "admin" and (
        not changes.get("active", True) or changes.get("role", "admin") != "admin"
    ):
        other = db.scalar(select(Member.id).where(Member.id != row.id, Member.active, Member.role == "admin"))
        if other is None:
            raise Refused("必须保留至少一位启用的管理员", 409)
    for key, value in changes.items():
        setattr(row, key, value)
    audit(db, who, "member.updated", "member", member_id, data=changes)
    return member_view(row)
