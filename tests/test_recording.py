import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import func, select

from memory import analytics, auth, runs
from memory.models import (
    AuditDecision, HookBatch, ProposalEvaluation, RunEvent, SkillEvalCase, SkillProposal, SkillSnapshot, WorkflowRun,
)
from memory.sanitize import REDACTED, find_secrets_in_payload, redact_payload
from memory.tools import INSTRUCTIONS
from tests.support import serving_app, temporary_database


class SecretTests(unittest.TestCase):
    def test_each_secret_shape_is_detected_and_redacted(self):
        for value in ["DB_PASSWORD=Hunter2Hunter2", "AWS_SECRET_ACCESS_KEY=Hunter2Hunter2",
                      '{"password": "Hunter2 Hunter2"}', {"password": "Hunter2Hunter2"},
                      "github_pat_" + "x" * 50, "glpat-" + "x" * 20, "AIza" + "x" * 35,
                      "sk_live_" + "x" * 24, "ASIA" + "X" * 16, "Bearer " + "x1" * 12,
                      "smtp://mail:Hunter2@host"]:
            with self.subTest(shape=str(value)[:8]):
                self.assertTrue(find_secrets_in_payload(value))
                clean, hits = redact_payload(value)
                self.assertGreater(hits, 0)
                self.assertIn(REDACTED, str(clean))
                self.assertNotIn("Hunter2", str(clean))

    def test_ordinary_identifiers_are_preserved(self):
        values = ["abc12345" * 5, "src/helpers/config.py", str(uuid4())]
        self.assertEqual(find_secrets_in_payload(values), [])
        self.assertEqual(redact_payload(values), (values, 0))

    def test_instructions_cover_every_task_pause_hub_and_followup(self):
        for term in ("每项用户交办", "暂停", "start_run", "finish_run", "AIPM-HUB", "next"):
            self.assertIn(term, INSTRUCTIONS)


class RecordingTests(unittest.TestCase):
    def setUp(self):
        self.env = self.enterContext(temporary_database())
        self.admin = auth.Actor("tester", "tester", "admin", operator=True)
        identify = auth.gate(self.env["token"], "tester")
        self.tokens = {}
        for name, role in [("a", "member"), ("b", "member"), ("m", "manager")]:
            with auth.acting(self.admin) as db:
                auth.add_member(db, self.admin, name, name, role)
                db.flush()
                token = auth.issue_token(db, self.admin, name, "test")["token"]
            self.tokens[name] = token
            setattr(self, name, replace(identify("Bearer " + token), via="mcp", machine="工作站"))

    def call(self, action, who=None, **kwargs):
        actor = who or self.a
        with auth.acting(actor) as db:
            return action(db, actor, **kwargs)

    def start(self, **kwargs):
        return self.call(runs.start_run, title="task", **kwargs)["id"]

    def finish(self, rid, **kwargs):
        return self.call(runs.finish_run, run_id=rid, what_done="done", outcome="success", **kwargs)

    def hook(self, sid="session", events=None, **kwargs):
        return self.call(runs.ingest_hook_events, session_id=sid, events=events or [{"kind": "tool_call"}], **kwargs)

    def verify(self, rid):
        self.call(runs.verify_run, replace(self.a, via="web"), run_id=rid)

    def test_other_members_only_read_golden_through_l1(self):
        rid = self.start()
        self.assertEqual(self.call(runs.list_runs, self.b), [])
        with self.assertRaises(auth.Refused) as err:
            self.call(runs.get_run, self.b, run_id=rid)
        self.assertEqual(err.exception.status, 404)
        for who in (self.a, self.m, self.admin):
            self.assertIn("events", self.call(runs.get_run, who, run_id=rid, layer="L2"))
        self.finish(rid)
        self.verify(rid)
        self.assertEqual(self.call(runs.list_runs, self.b)[0]["id"], rid)
        view = self.call(runs.get_run, self.b, run_id=rid, layer="L2")
        self.assertEqual(view["layer"], "L1")
        self.assertIn("summary", view)
        self.assertNotIn("events", view)

    def test_analytics_count_private_runs_without_exposing_details(self):
        rid = self.start(skills=["demo"])
        self.call(runs.log_event, run_id=rid, kind="tool_error", phase="private-phase", summary="private-detail")
        self.finish(rid, skill_feedback="private-feedback")
        def results(who):
            with auth.acting(who) as db:
                return analytics.mine_workflow(db, skill_name="demo"), analytics.skill_health(db, "demo")
        mine, health = results(self.b)
        self.assertEqual(mine["counts"]["candidate_success"], 1)
        self.assertEqual(health["overall"]["run_count"], 1)
        self.assertNotIn(rid, json.dumps([mine, health]))
        self.assertNotIn("private-", json.dumps([mine, health]))
        self.assertIn("private-detail", json.dumps(results(self.m)))
        self.verify(rid)
        mine, health = results(self.b)
        self.assertEqual(mine["golden_runs"][0]["id"], rid)
        self.assertIn("private-feedback", json.dumps(health))
        self.assertNotIn("private-detail", json.dumps(health))

    def test_all_mcp_metadata_checked_before_storage(self):
        bad = "glpat-" + "X" * 22
        for key in ("session_id", "goal", "workflow_key", "repo_name", "model", "hub_task_id",
                    "hub_pipeline_step", "hub_pipeline_id", "tags", "skills"):
            with self.subTest(start=key), self.assertRaises(auth.Refused):
                self.start(**{key: [bad] if key in ("tags", "skills") else bad})
        rid = self.start()
        for key in ("phase", "skill_name", "skill_file", "skill_digest", "tool_name", "data"):
            with self.subTest(event=key), self.assertRaises(auth.Refused):
                self.call(runs.log_event, run_id=rid, kind="note", summary="ok",
                          **{key: {"password": "value"} if key == "data" else bad})
        for key in ("tags", "files_changed", "skills_used", "reusable_steps", "skill_feedback"):
            with self.subTest(finish=key), self.assertRaises(auth.Refused):
                self.finish(rid, **{key: bad if key == "skill_feedback" else [bad]})

    def test_hook_redacts_headers_metadata_event_fields_and_nested_keys(self):
        bad = "glpat-" + "X" * 22
        event = {key: bad for key in ("summary", "phase", "skill_name", "skill_file", "skill_digest", "tool_name")}
        event["data"] = {bad: bad, "password": "secret-value"}
        result = self.hook(bad, [event], who=replace(self.a, agent=bad, machine=bad), repo_name=bad, workflow_key=bad)
        view = self.call(runs.get_run, run_id=result["run_id"], layer="L2")
        self.assertNotIn(bad, str(view))
        self.assertNotIn("secret-value", str(view))
        self.assertEqual(view["events"][0]["data"][REDACTED], REDACTED)

    def test_evaluation_summary_and_eval_cases_refuse_secrets(self):
        for row in (ProposalEvaluation(summary="DB_PASSWORD=Hunter2"), SkillEvalCase(anti_patterns=[{"password": "abc"}])):
            with self.subTest(model=type(row).__name__), self.assertRaises(auth.Refused):
                with auth.acting(self.a) as db:
                    db.add(row)
                    db.flush()

    def test_paused_owner_blocks_finish_and_manager_events(self):
        rid = self.start()
        self.call(auth.set_recording_paused, paused=True)
        with self.assertRaises(auth.Refused):
            self.finish(rid)
        with self.assertRaises(auth.Refused):
            self.call(runs.log_event, self.m, run_id=rid, kind="note", summary="blocked")

    def test_spooled_events_filtered_across_multiple_pauses(self):
        times = []
        for _ in range(2):
            self.call(auth.set_recording_paused, paused=True)
            times.append(auth.now().isoformat())
            self.call(auth.set_recording_paused, paused=False)
        result = self.hook(events=[{"ts": ts} for ts in times] + [{"summary": "arrived"}])
        self.assertEqual(result["accepted"], 1)

    def test_deleted_session_wiped_and_never_recreated(self):
        rid = self.start(session_id="session", tags=["private"], skills=["demo"], goal="goal", repo_name="repo")
        self.finish(rid, files_changed=["file"])
        self.call(runs.delete_run, run_id=rid)
        self.assertEqual(self.hook()["accepted"], 0)
        with auth.acting(self.a) as db:
            row = db.get(WorkflowRun, rid)
            self.assertEqual(row.title, "（已删除）")
            for key in ("goal", "tags", "skills_used", "files_changed", "machine", "repo_name", "summary", "l0_one_liner"):
                self.assertFalse(getattr(row, key))
            self.assertEqual(db.scalar(select(func.count()).select_from(RunEvent)), 0)

    def test_parallel_hooks_deduplicate_preserve_counts_and_sequence(self):
        batch_id = uuid4().hex
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda key: self.hook(batch_id=key), [batch_id] * 4 + [uuid4().hex for _ in range(6)]))
        self.assertEqual(sum(r["accepted"] for r in results), 7)
        rid = next(r["run_id"] for r in results if r["accepted"])
        view = self.call(runs.get_run, run_id=rid, layer="L2")
        self.assertEqual(view["metrics"]["tool_call_count"], 7)
        self.assertEqual([e["seq"] for e in view["events"]], list(range(1, 8)))

    def test_inserting_receipts_prunes_after_fourteen_days(self):
        with auth.acting(self.a) as db:
            db.add(HookBatch(member_id=self.a.id, batch_id="old", created_at=auth.now() - timedelta(days=15)))
        self.hook(batch_id=uuid4().hex)
        with auth.acting(self.a) as db:
            self.assertIsNone(db.get(HookBatch, (self.a.id, "old")))

    def test_hook_binds_newest_matching_mcp_run_within_twelve_hours(self):
        old = self.start()
        with auth.acting(self.a) as db:
            db.get(WorkflowRun, old).started_at = auth.now() - timedelta(hours=13)
        hook_run = self.hook("old")["run_id"]
        self.assertNotEqual(hook_run, old)
        self.finish(hook_run)
        self.start()
        latest = self.start()
        self.start(who=replace(self.a, machine="other"))
        self.start(who=self.b)
        self.assertEqual(self.hook()["run_id"], latest)
        self.assertEqual(self.call(runs.get_run, run_id=latest)["session_id"], "session")

    def test_next_task_in_same_host_session_binds_after_previous_finish(self):
        first = self.start(session_id="session")
        self.finish(first)
        second = self.start()
        self.assertEqual(self.hook()["run_id"], second)

    def test_mcp_adopts_only_recent_hook_work_on_same_machine(self):
        stale = self.hook("old", [{"ts": (auth.now() - timedelta(minutes=31)).isoformat()}])["run_id"]
        self.assertNotEqual(self.start(), stale)
        rid = self.hook("new", who=replace(self.a, machine="new"))["run_id"]
        self.assertNotEqual(self.start(), rid)
        adopted = self.start(who=replace(self.a, machine="new"), workflow_key="work", goal="goal",
                             skills=["demo"], hub_task_id="H1", hub_pipeline_step="build")
        self.assertEqual(adopted, rid)
        view = self.call(runs.get_run, run_id=rid)
        self.assertEqual((view["title"], view["goal"], view["workflow_key"]), ("task", "goal", "work"))
        self.assertEqual(view["hub"]["task_id"], "H1")
        self.assertEqual(view["skills_used"][0]["skill"], "demo")

    def test_sessionless_hook_dropped_even_with_explicit_run(self):
        rid = self.start()
        self.assertEqual(self.hook("", run_id=rid)["accepted"], 0)

    def test_finish_with_skill_problem_requests_bound_optimize_proposal(self):
        for kind in ("friction", "user_correction", "skill_gap", "feedback"):
            rid = self.start(skills=["demo", "second"])
            if kind != "feedback":
                self.call(runs.log_event, run_id=rid, kind=kind, summary="problem", skill_name="demo")
            result = self.finish(rid, skill_feedback="feedback" if kind == "feedback" else "")["next"]
            if kind != "feedback":
                self.assertNotIn("second", result)
            for term in ("skill_health", "propose_skill_change", "optimize", "demo", rid, "编号", "网页"):
                self.assertIn(term, result)

    def test_third_success_requests_create_and_reports_confirmed_count(self):
        first = self.start(workflow_key="export-check")
        self.finish(first)
        self.verify(first)
        self.finish(self.start(workflow_key="export-check"))
        msg = self.finish(self.start(workflow_key="export-check"))["next"]
        for term in ("3", "1", "mine_workflow", "create"):
            self.assertIn(term, msg)

    def proposal(self, pid, **fields):
        with auth.acting(self.admin) as db:
            db.add(SkillProposal(id=pid, title="t", created_by="a", **fields))

    def test_new_skill_is_asked_for_once_and_never_for_unnamed_everyday_work(self):
        for _ in range(4):
            self.assertEqual(self.finish(self.start())["next"], "")
        done = [self.start(workflow_key="export-check") for _ in range(3)]
        hints = [self.finish(rid)["next"] for rid in done]
        self.assertEqual(hints[:2], ["", ""])
        self.assertIn("create", hints[2])
        self.proposal("SP-900", skill_name="export-check", kind="create", evidence_run_ids=done[:2], status="rejected")
        self.assertEqual(self.finish(self.start(workflow_key="export-check"))["next"], "")

    def test_failed_work_does_not_ask_for_a_new_skill(self):
        for _ in range(3):
            self.finish(self.start(workflow_key="export-check"))
        rid = self.start(workflow_key="export-check")
        self.assertEqual(self.call(runs.finish_run, run_id=rid, what_done="gave up", outcome="failed")["next"], "")

    def test_skill_with_a_proposal_waiting_is_not_asked_about_again(self):
        self.proposal("SP-901", skill_name="demo", kind="optimize", status="evaluated")
        rid = self.start(skills=["demo", "second"])
        hint = self.finish(rid, skill_feedback="both unclear")["next"]
        self.assertIn("second", hint)
        self.assertNotIn("demo", hint)
        self.assertEqual(self.finish(self.start(skills=["demo"]), skill_feedback="unclear")["next"], "")

    def test_hint_leaves_room_for_problems_that_are_not_the_skills_fault(self):
        self.assertIn("与技能无关就不用起草", self.finish(self.start(skills=["demo"]), skill_feedback="网络断了一次")["next"])

    def test_ordinary_words_near_secret_names_are_not_flagged(self):
        plain = ["uses Bearer authentication", "token: None", "password: str", "max_token = 4096"]
        self.assertEqual(find_secrets_in_payload(plain), [])
        self.assertTrue(find_secrets_in_payload("password: 123456"))

    def test_finish_without_trigger_has_empty_next(self):
        self.assertEqual(self.finish(self.start())["next"], "")
        self.assertEqual(self.finish(self.start(skills=["demo"]))["next"], "")

    def test_retry_requires_explicit_true_and_stop_adds_one_turn(self):
        rid = self.hook(events=[{"kind": "tool_error"}, {"kind": "step", "phase": "hook_stop", "data": {"turn_delta": 1}}])["run_id"]
        self.assertTrue(self.finish(rid)["metrics"]["first_pass"])
        self.assertEqual(self.call(runs.get_run, run_id=rid)["metrics"]["turn_count"], 1)
        result = self.hook("retry", [{"kind": "tool_error", "data": {"is_retry": True}}])
        self.assertEqual(result["metrics"]["retry_count"], 1)

    def test_versions_use_entry_digest_first_seen_and_finished_denominator(self):
        def start_version(digest, file="SKILL.md"):
            return self.start(skills=[{"skill": "demo", "file": file, "digest": digest}])
        self.finish(start_version("v2"))
        self.finish(start_version("v1"))
        start_version("v1")
        start_version("ref", "references/help.md")
        with auth.acting(self.a) as db:
            db.add(SkillSnapshot(skill_name="demo", entry_digest="v1", version_tag="old", created_at=auth.now()-timedelta(days=1)))
            report = analytics.skill_health(db, "demo")
        cmp = report["version_comparison"]
        self.assertEqual((cmp["older_digest"], cmp["newer_digest"]), ("v1", "v2"))
        self.assertEqual({v["digest"] for v in report["versions"]}, {"v1", "v2", "unknown"})
        self.assertEqual(report["overall"]["success_rate"], 1)
        self.assertEqual(report["overall"]["first_pass_rate"], 1)

    def test_version_first_seen_before_window_survives_a_recent_old_version_run(self):
        def version(digest):
            return self.start(skills=[{"skill": "demo", "digest": digest}])
        old = version("first")
        with auth.acting(self.a) as db:
            db.get(WorkflowRun, old).started_at = auth.now() - timedelta(days=100)
        self.finish(version("second"))
        self.finish(version("first"))
        with auth.acting(self.a) as db:
            cmp = analytics.skill_health(db, "demo", days=1)["version_comparison"]
        self.assertEqual((cmp["older_digest"], cmp["newer_digest"]), ("first", "second"))

    def test_mining_filters_skill_before_limit_and_partitions_samples(self):
        def create():
            return self.start(skills=["demo"])
        golden = create()
        self.finish(golden)
        self.verify(golden)
        candidate = create()
        self.call(runs.log_event, run_id=candidate, kind="user_correction", summary="fix")
        self.finish(candidate)
        failed = create()
        self.call(runs.finish_run, run_id=failed, outcome="failed", what_done="failed")
        for _ in range(13):
            self.finish(self.start())
        with auth.acting(self.a) as db:
            report = analytics.mine_workflow(db, skill_name="demo", limit=3)
        for group, rid in [("golden", golden), ("candidate", candidate), ("contrast", failed)]:
            self.assertEqual([r["id"] for r in report[group + "_runs"]], [rid])

    def test_data_limit_counts_utf8_bytes_and_batch_limit_applies(self):
        data = {"text": "界" * 5500}
        with self.assertRaises(auth.Refused) as err:
            self.call(runs.log_event, run_id=self.start(), kind="note", summary="", data=data)
        self.assertEqual(err.exception.status, 413)
        result = self.hook(events=[{"data": data}])
        self.assertEqual(self.call(runs.get_run, run_id=result["run_id"], layer="L2")["events"][-1]["data"], {"truncated": True})
        with self.assertRaises(auth.Refused):
            self.hook(events=[{}] * 101)

    def test_only_web_can_confirm_golden(self):
        rid = self.start()
        self.finish(rid)
        for who in (self.a, replace(self.m, via="api")):
            with self.assertRaises(auth.Refused) as err:
                self.call(runs.verify_run, who, run_id=rid)
            self.assertEqual(err.exception.status, 403)
        self.verify(rid)


def with_web_members(test):
    async def wrapped(self):
        with temporary_database() as env:
            async with serving_app() as (_, self.http):
                self.admin = {"Authorization": "Bearer " + env["token"]}
                self.member = await self.add("alice", "member")
                self.manager = await self.add("manager", "manager")
                await test(self)
    return wrapped


class RecordingApiTests(unittest.IsolatedAsyncioTestCase):
    async def add(self, name, role):
        resp = await self.http.post("/api/members", json={"id": name, "name": name, "role": role}, headers=self.admin)
        self.assertEqual(resp.status_code, 200)
        issued = await self.http.post(f"/api/members/{name}/tokens", json={"label": "test"}, headers=self.admin)
        return {"Authorization": "Bearer " + issued.json()["token"]}

    @with_web_members
    async def test_only_admin_sees_member_state_and_server_paths(self):
        for headers in (self.member, self.manager):
            rows = (await self.http.get("/api/members", headers=headers)).json()["members"]
            self.assertTrue(rows)
            self.assertTrue(all(set(row) == {"id", "name", "role"} for row in rows))
            me = (await self.http.get("/api/me", headers=headers)).json()
            self.assertNotIn("skills_dir", me)
            self.assertNotIn("publish_dir", me)
        self.assertIn("skills_dir", (await self.http.get("/api/me", headers=self.admin)).json())

    @with_web_members
    async def test_token_listing_revocation_capacity_permissions_and_audit(self):
        url = "/api/members/alice/tokens"
        token = self.member["Authorization"].split()[1]
        prefix = auth.token_digest(token)[:8]
        rows = (await self.http.get(url, headers=self.member)).json()["tokens"]
        self.assertEqual(set(rows[0]), {"digest_prefix", "label", "created_at", "revoked_at"})
        self.assertEqual(rows[0]["digest_prefix"], prefix)
        self.assertNotIn(token, str(rows))
        self.assertEqual((await self.http.get(url, headers=self.manager)).status_code, 403)
        self.assertEqual((await self.http.delete(url + "/" + prefix, headers=self.manager)).status_code, 403)
        for _ in range(9):
            self.assertEqual((await self.http.post(url, json={}, headers=self.member)).status_code, 200)
        self.assertEqual((await self.http.post(url, json={}, headers=self.member)).status_code, 409)
        self.assertEqual((await self.http.delete(url + "/" + prefix, headers=self.member)).status_code, 200)
        self.assertEqual((await self.http.get("/api/me", headers=self.member)).status_code, 401)
        self.assertEqual((await self.http.post(url, json={}, headers=self.admin)).status_code, 200)
        rows = (await self.http.get(url, headers=self.admin)).json()["tokens"]
        self.assertTrue(next(r for r in rows if r["digest_prefix"] == prefix)["revoked_at"])
        with auth.acting(auth.Actor("tester", "tester", "admin")) as db:
            decisions = set(db.scalars(select(AuditDecision.action)))
        self.assertTrue({"token.revoked", "token.issued"} <= decisions)

    @with_web_members
    async def test_member_patch_enforced_and_last_active_admin_preserved(self):
        url = "/api/members/alice"
        self.assertEqual((await self.http.patch(url, json={"role": "admin"}, headers=self.manager)).status_code, 403)
        for change in ({"active": False}, {"role": "manager"}):
            self.assertEqual((await self.http.patch("/api/members/tester", json=change, headers=self.admin)).status_code, 409)
        changed = await self.http.patch(url, json={"role": "admin", "name": "Alice"}, headers=self.admin)
        self.assertEqual(changed.json()["name"], "Alice")
        self.assertEqual((await self.http.get("/api/me", headers=self.member)).json()["role"], "admin")
        self.assertEqual((await self.http.patch(url, json={"active": False}, headers=self.admin)).status_code, 200)
        self.assertEqual((await self.http.get("/api/me", headers=self.member)).status_code, 401)
        with auth.acting(auth.Actor("tester", "tester", "admin")) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(AuditDecision).where(
                AuditDecision.action == "member.updated")), 2)

    @with_web_members
    async def test_hook_decodes_machine_header_to_bind_mcp_session(self):
        import base64
        from mcp import Client
        from mcp.client.streamable_http import streamable_http_client

        headers = {"aipm-machine": "=?base64?" + base64.b64encode("工作站".encode()).decode() + "?=", **self.member}
        self.http.headers.update(headers)
        async with Client(streamable_http_client("http://127.0.0.1:18766/mcp", http_client=self.http)) as session:
            rid = (await session.call_tool("start_run", {"title": "task"})).structured_content["id"]
            response = await self.http.post("/api/hooks/events", json={"session_id": "sid", "events": [{}]})
            self.assertEqual(response.json()["run_id"], rid)
            self.assertEqual((await self.http.get("/api/runs/" + rid)).json()["machine"], "工作站")
            status = (await session.call_tool("memory_status", {})).structured_content
            self.assertNotIn("skills_dir", status)
            self.assertNotIn("publish_dir", status)

    @with_web_members
    async def test_export_hides_other_members_private_runs(self):
        actor = auth.Actor("manager", "manager", "manager", via="mcp")
        with auth.acting(actor) as db:
            rid = runs.start_run(db, actor, title="private")["id"]
        exported = (await self.http.get("/api/export", headers=self.member)).json()["tree"]["memory://runs/"]
        self.assertEqual(exported, [])
        exported = (await self.http.get("/api/export", headers=self.manager)).json()["tree"]["memory://runs/"]
        self.assertTrue(exported[0]["uri"].endswith(rid))

    @with_web_members
    async def test_days_bounds_and_documentation_routes(self):
        for days, expected in ((0, 422), (1, 200), (365, 200), (366, 422)):
            response = await self.http.get(f"/api/skills/demo/health?days={days}", headers=self.member)
            self.assertEqual(response.status_code, expected)
        for path in ("/docs", "/redoc", "/openapi.json"):
            self.assertEqual((await self.http.get(path, headers=self.admin)).status_code, 404)

    @with_web_members
    async def test_streamed_api_and_hook_bodies_have_distinct_limits(self):
        async def chunks(count):
            for _ in range(count):
                yield b" " * 65536
            yield b"{}"
        for path, count in (("/api/members", 32), ("/api/hooks/events", 4)):
            response = await self.http.post(path, content=chunks(count), headers=self.admin)
            self.assertEqual(response.status_code, 413)
