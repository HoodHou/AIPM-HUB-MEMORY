"""REST API for the web workbench, human governance actions, hook ingestion, and portable vault export."""

from dataclasses import replace
from typing import Any

from fastapi import APIRouter, Depends, Header, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select

from memory.models import WorkflowRun

from memory import analytics, auth, cultivation, runs, skills_repo
from memory.tools import _header
from memory.auth import Actor, Identify, Refused, acting


class MemberCreate(BaseModel):
    id: str
    name: str
    role: str = "member"


class MemberPatch(BaseModel):
    active: bool | None = None
    role: str | None = None
    name: str | None = None


class TokenIssue(BaseModel):
    label: str = ""


class RecordingToggle(BaseModel):
    paused: bool


class HookIngestRequest(BaseModel):
    batch_id: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{32}$")
    session_id: str = ""
    run_id: str | None = None
    workflow_key: str = "daily-session"
    repo_name: str = ""
    auto_create: bool = True
    events: list[dict[str, Any]] = Field(default_factory=list)


class VerifyRunRequest(BaseModel):
    verified: bool = True
    note: str = ""
    outcome: str | None = None


class DeleteRunRequest(BaseModel):
    reason: str = ""


class ApplyProposalRequest(BaseModel):
    decision_note: str
    expected_base_digest: str | None = None
    sync_evals_file: bool = False


class RejectProposalRequest(BaseModel):
    reason: str


class RollbackSkillRequest(BaseModel):
    reason: str
    snapshot_id: int | None = None
    version_tag: str | None = None


class PromoteSkillRequest(BaseModel):
    target_maturity: str
    note: str = ""
    min_verified_runs: int = 2
    force: bool = False


def build(identify: Identify) -> APIRouter:
    router = APIRouter(prefix="/api")

    def require_actor(
        request: Request,
        authorization: str | None = Header(default=None),
        days: int | None = Query(default=None, ge=1, le=365),
    ) -> Actor:
        who = identify(authorization)
        if who is None:
            raise Refused("需要有效的个人令牌", 401)
        via = "api" if request.url.path.startswith("/api/hooks") else "web"
        return replace(
            who,
            via=via,
            agent=_header(request, "aipm-agent"),
            machine=_header(request, "aipm-machine"),
        )

    @router.get("/me")
    def me(who: Actor = Depends(require_actor)) -> dict[str, Any]:
        with acting(who) as db:
            return {
                "user": who.id,
                "name": who.name,
                "role": who.role,
                "recording_paused": who.recording_paused,
                **({
                    "skills_dir": str(skills_repo.library_dir()),
                    "publish_dir": str(skills_repo.publish_dir()) if skills_repo.publish_dir() else None,
                } if who.admin else {}),
                "members_count": len(auth.list_members(db)),
            }

    @router.post("/me/recording")
    def toggle_recording(body: RecordingToggle, who: Actor = Depends(require_actor)) -> dict[str, Any]:
        with acting(who) as db:
            return auth.set_recording_paused(db, who, body.paused)

    @router.get("/members")
    def get_members(who: Actor = Depends(require_actor)) -> dict[str, Any]:
        with acting(who) as db:
            members = auth.list_members(db)
            if not who.admin:
                members = [{key: row[key] for key in ("id", "name", "role")} for row in members]
            return {"members": members}

    @router.post("/members")
    def create_member(body: MemberCreate, who: Actor = Depends(require_actor)) -> dict[str, Any]:
        with acting(who) as db:
            return auth.add_member(db, who, body.id, body.name, body.role)

    @router.post("/members/{member_id}/tokens")
    def create_token(member_id: str, body: TokenIssue, who: Actor = Depends(require_actor)) -> dict[str, Any]:
        with acting(who) as db:
            return auth.issue_token(db, who, member_id, body.label)

    @router.get("/members/{member_id}/tokens")
    def tokens(member_id: str, who: Actor = Depends(require_actor)):
        with acting(who) as db:
            return {"tokens": auth.list_tokens(db, who, member_id)}

    @router.delete("/members/{member_id}/tokens/{digest_prefix}")
    def revoke(member_id: str, digest_prefix: str, who: Actor = Depends(require_actor)):
        with acting(who) as db:
            return auth.revoke_token(db, who, member_id, digest_prefix)

    @router.patch("/members/{member_id}")
    def patch_member(member_id: str, body: MemberPatch, who: Actor = Depends(require_actor)):
        with acting(who) as db:
            return auth.update_member(db, who, member_id, body.model_dump(exclude_unset=True))

    @router.post("/hooks/events")
    def ingest_hooks(body: HookIngestRequest, who: Actor = Depends(require_actor)) -> dict[str, Any]:
        with acting(who) as db:
            return runs.ingest_hook_events(
                db,
                who,
                events=body.events,
                batch_id=body.batch_id,
                session_id=body.session_id,
                run_id=body.run_id,
                workflow_key=body.workflow_key,
                repo_name=body.repo_name,
                auto_create=body.auto_create,
                skill_digest_resolver=skills_repo.resolve_digest,
            )

    @router.get("/runs")
    def get_runs(
        workflow_key: str | None = None,
        skill_name: str | None = None,
        outcome: str | None = None,
        verified_only: bool = False,
        mine: bool = False,
        limit: int = 40,
        who: Actor = Depends(require_actor),
    ) -> dict[str, Any]:
        with acting(who) as db:
            return {
                "runs": runs.list_runs(
                    db,
                    who,
                    workflow_key=workflow_key,
                    skill_name=skill_name,
                    outcome=outcome,
                    verified_only=verified_only,
                    mine=mine,
                    limit=limit,
                )
            }

    @router.get("/runs/{run_id}")
    def get_run_detail(run_id: str, layer: str = "L2", who: Actor = Depends(require_actor)) -> dict[str, Any]:
        with acting(who) as db:
            return runs.get_run(db, who, run_id, layer=layer)

    @router.post("/runs/{run_id}/verify")
    def verify_run(run_id: str, body: VerifyRunRequest, who: Actor = Depends(require_actor)) -> dict[str, Any]:
        with acting(who) as db:
            return runs.verify_run(db, who, run_id=run_id, verified=body.verified, note=body.note, outcome=body.outcome)

    @router.delete("/runs/{run_id}")
    def delete_run(run_id: str, reason: str = "", who: Actor = Depends(require_actor)) -> dict[str, Any]:
        with acting(who) as db:
            return runs.delete_run(db, who, run_id=run_id, reason=reason)

    @router.get("/skills")
    def get_skills(who: Actor = Depends(require_actor)) -> dict[str, Any]:
        with acting(who) as db:
            return {"skills": cultivation.list_skills(db)}

    @router.get("/skills/{skill_name}/health")
    def get_skill_health(skill_name: str, days: int = 90, who: Actor = Depends(require_actor)) -> dict[str, Any]:
        with acting(who) as db:
            return analytics.skill_health(db, skill_name, days=days)

    @router.get("/skills/{skill_name}/snapshots")
    def get_skill_snapshots(skill_name: str, who: Actor = Depends(require_actor)) -> dict[str, Any]:
        with acting(who) as db:
            return {"snapshots": cultivation.list_snapshots(db, skill_name)}

    @router.get("/skills/{skill_name}/evals")
    def get_skill_evals(skill_name: str, who: Actor = Depends(require_actor)) -> dict[str, Any]:
        with acting(who) as db:
            return cultivation.manage_eval_cases(db, who, skill_name=skill_name, action="list")

    @router.post("/skills/{skill_name}/evals/{case_id}/verify")
    def verify_skill_eval(skill_name: str, case_id: str, who: Actor = Depends(require_actor)) -> dict[str, Any]:
        with acting(who) as db:
            return cultivation.manage_eval_cases(db, who, skill_name=skill_name, action="verify", case_id=case_id)

    @router.post("/skills/{skill_name}/rollback")
    def rollback_skill(skill_name: str, body: RollbackSkillRequest, who: Actor = Depends(require_actor)) -> dict[str, Any]:
        with acting(who) as db:
            return cultivation.rollback_skill(
                db,
                who,
                skill_name=skill_name,
                reason=body.reason,
                snapshot_id=body.snapshot_id,
                version_tag=body.version_tag,
            )

    @router.post("/skills/{skill_name}/promote")
    def promote_skill(skill_name: str, body: PromoteSkillRequest, who: Actor = Depends(require_actor)) -> dict[str, Any]:
        with acting(who) as db:
            return cultivation.promote_skill(
                db,
                who,
                skill_name=skill_name,
                target_maturity=body.target_maturity,
                note=body.note,
                min_verified_runs=body.min_verified_runs,
                force=body.force,
            )

    @router.get("/workflows/mine")
    def mine(
        workflow_key: str | None = None,
        skill_name: str | None = None,
        limit: int = 30,
        who: Actor = Depends(require_actor),
    ) -> dict[str, Any]:
        with acting(who) as db:
            return analytics.mine_workflow(db, workflow_key=workflow_key, skill_name=skill_name, limit=limit)

    @router.get("/proposals")
    def get_proposals(
        skill_name: str | None = None,
        status: str | None = None,
        limit: int = 30,
        who: Actor = Depends(require_actor),
    ) -> dict[str, Any]:
        with acting(who) as db:
            return {"proposals": cultivation.list_proposals(db, skill_name=skill_name, status=status, limit=limit)}

    @router.get("/proposals/{proposal_id}")
    def get_proposal_detail(proposal_id: str, sync_evals_file: bool = False, who: Actor = Depends(require_actor)) -> dict[str, Any]:
        with acting(who) as db:
            return cultivation.get_proposal(db, proposal_id, sync_evals_file=sync_evals_file)

    @router.post("/proposals/{proposal_id}/apply")
    def apply_proposal(proposal_id: str, body: ApplyProposalRequest, who: Actor = Depends(require_actor)) -> dict[str, Any]:
        with acting(who) as db:
            return cultivation.apply_proposal(
                db,
                who,
                proposal_id=proposal_id,
                decision_note=body.decision_note,
                expected_base_digest=body.expected_base_digest,
                sync_evals_file=body.sync_evals_file,
            )

    @router.post("/proposals/{proposal_id}/reject")
    def reject_proposal(proposal_id: str, body: RejectProposalRequest, who: Actor = Depends(require_actor)) -> dict[str, Any]:
        with acting(who) as db:
            return cultivation.reject_proposal(db, who, proposal_id=proposal_id, reason=body.reason)

    @router.get("/export")
    def export_vault(who: Actor = Depends(require_actor)) -> dict[str, Any]:
        with acting(who) as db:
            vault = cultivation.export_vault(db)
            if not who.manages:
                entries = vault["tree"]["memory://runs/"]
                ids = [row["uri"].rsplit("/", 1)[-1] for row in entries]
                visible = set(db.scalars(select(WorkflowRun.id).where(
                    WorkflowRun.id.in_(ids), WorkflowRun.actor_id == who.id)))
                vault["tree"]["memory://runs/"] = [
                    row for row in vault["tree"]["memory://runs/"] if row["verified"] or row["uri"].rsplit("/", 1)[-1] in visible]
            return vault

    return router
