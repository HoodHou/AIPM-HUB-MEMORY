const STORAGE_KEY = "aipm_memory_token";
const state = {
  token: localStorage.getItem(STORAGE_KEY) || "",
  me: null,
  tab: "runs",
  runFilters: { workflow_key: "", outcome: "", verified_only: false },
};

const $ = (sel) => document.querySelector(sel);
const esc = (s) =>
  String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
const path = (s) => encodeURIComponent(s);
const manages = () => ["admin", "manager"].includes(state.me?.role);
const isAdmin = () => state.me?.role === "admin";
// Times come from the server in UTC; show them on the reader's clock.
const day = (iso) => {
  const d = iso ? new Date(iso) : null;
  if (!d || isNaN(d)) return "-";
  const two = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${two(d.getMonth() + 1)}-${two(d.getDate())} ${two(d.getHours())}:${two(d.getMinutes())}`;
};

const MATURITY = { draft: "草稿", incubating: "培养中", reusable: "可复用", published: "已发布", archived: "已归档" };
const STATUS = { draft: "待评估", evaluated: "已评估", approved: "已评估", applied: "已采纳", rejected: "已驳回", rolled_back: "已退回" };
const KIND = { create: "新建", optimize: "优化", prune: "精简" };
const ROLE = { admin: "管理员", manager: "管理者", member: "成员" };

function toast(msg, bad = false) {
  const el = $("#toast");
  el.textContent = msg;
  el.classList.toggle("bad", bad);
  el.classList.remove("hidden");
  clearTimeout(el._timer);
  el._timer = setTimeout(() => el.classList.add("hidden"), bad ? 6000 : 2600);
}

async function api(url, options = {}) {
  const headers = { ...(options.headers || {}) };
  if (state.token) headers["Authorization"] = `Bearer ${state.token}`;
  if (options.body && !headers["Content-Type"]) headers["Content-Type"] = "application/json";
  const res = await fetch(url, { ...options, headers });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const detail = typeof data.detail === "string" ? data.detail : "";
    throw new Error(detail || `请求没有成功（${res.status}）`);
  }
  return data;
}
const post = (url, body) => api(url, { method: "POST", body: JSON.stringify(body ?? {}) });

// Every click handler goes through here: a refusal is shown, never lost.
const guard = (fn) => async (event) => {
  const btn = event?.currentTarget;
  if (btn) btn.disabled = true;
  try {
    await fn(event);
  } catch (err) {
    toast(err.message || "出错了", true);
  } finally {
    if (btn) btn.disabled = false;
  }
};
const on = (root, selector, fn) => root.querySelectorAll(selector).forEach((el) => { el.onclick = guard(() => fn(el)); });

// In-page dialog instead of the browser's prompt/confirm. Resolves to the field values, or null when cancelled.
function ask({ title, fields = [], ok = "确定", danger = false, note = "" }) {
  return new Promise((resolve) => {
    const box = $("#ask");
    $("#ask-title").textContent = title;
    $("#ask-fields").innerHTML =
      (note ? `<p class="muted">${esc(note)}</p>` : "") +
      fields
        .map((f) => {
          const label = f.label ? `<span>${esc(f.label)}</span>` : "";
          if (f.options) {
            const opts = f.options.map(([v, text]) => `<option value="${esc(v)}" ${v === f.value ? "selected" : ""}>${esc(text)}</option>`).join("");
            return `<label class="field">${label}<select name="${esc(f.name)}">${opts}</select></label>`;
          }
          if (f.long) return `<label class="field">${label}<textarea name="${esc(f.name)}" rows="3">${esc(f.value || "")}</textarea></label>`;
          return `<label class="field">${label}<input name="${esc(f.name)}" value="${esc(f.value || "")}" autocomplete="off" /></label>`;
        })
        .join("");
    const okBtn = $("#ask-ok");
    okBtn.textContent = ok;
    okBtn.className = `btn ${danger ? "danger-solid" : "primary"}`;
    const done = (value) => {
      box.classList.add("hidden");
      document.removeEventListener("keydown", onKey);
      resolve(value);
    };
    const submit = () => {
      const values = {};
      for (const f of fields) {
        const value = box.querySelector(`[name="${f.name}"]`).value.trim();
        if (f.required && !value) {
          box.querySelector(`[name="${f.name}"]`).focus();
          return;
        }
        values[f.name] = value;
      }
      done(values);
    };
    const onKey = (e) => {
      if (e.key === "Escape") done(null);
      // Enter confirms only from a text box; on a button it presses that button (so Enter on 取消 cancels).
      if (e.key === "Enter" && e.target.tagName === "INPUT") {
        e.preventDefault();
        submit();
      }
    };
    okBtn.onclick = submit;
    $("#ask-cancel").onclick = () => done(null);
    document.addEventListener("keydown", onKey);
    box.classList.remove("hidden");
    (box.querySelector("input, textarea, select") || okBtn).focus();
  });
}

function outcomeBadge(outcome, verified) {
  const map = { success: "ok", partial: "warn", failed: "bad", abandoned: "bad", in_progress: "info" };
  const label = { success: "成功", partial: "部分完成", failed: "失败", abandoned: "放弃", in_progress: "进行中" }[outcome] || outcome;
  const gold = verified ? `<span class="badge ok">黄金样本</span>` : "";
  return `<span class="badge ${map[outcome] || ""}">${esc(label)}</span> ${gold}`;
}

function maturityBadge(m) {
  const map = { published: "ok", reusable: "ok", incubating: "info", draft: "warn", archived: "" };
  return `<span class="badge ${map[m] || ""}">${esc(MATURITY[m] || m)}</span>`;
}

function verdictBadge(e) {
  const tone = e.verdict === "pass" ? "ok" : e.verdict === "warn" ? "warn" : "bad";
  const text = { pass: "评估通过", warn: "评估有保留", fail: "评估未过" }[e.verdict] || e.verdict;
  return `<span class="badge ${tone}">${esc(text)}</span>`;
}

function renderDiff(diffText) {
  if (!diffText) return `<p class="muted">没有改动</p>`;
  const lines = diffText.split("\n").map((line) => {
    if (line.startsWith("+") && !line.startsWith("+++")) return `<span class="diff-line-add">${esc(line)}</span>`;
    if (line.startsWith("-") && !line.startsWith("---")) return `<span class="diff-line-del">${esc(line)}</span>`;
    if (line.startsWith("@@") || line.startsWith("---") || line.startsWith("+++")) return `<span class="diff-line-hdr">${esc(line)}</span>`;
    return esc(line);
  });
  return `<pre class="codebox">${lines.join("\n")}</pre>`;
}

function openDrawer(title, html) {
  $("#drawer-title").textContent = title;
  $("#drawer-content").innerHTML = html;
  $("#drawer").classList.remove("hidden");
}
function closeDrawer() { $("#drawer").classList.add("hidden"); }

/* ---------- 记录 ---------- */

async function loadRuns() {
  const params = new URLSearchParams({ limit: "50" });
  if (state.runFilters.workflow_key) params.set("workflow_key", state.runFilters.workflow_key);
  if (state.runFilters.outcome) params.set("outcome", state.runFilters.outcome);
  if (state.runFilters.verified_only) params.set("verified_only", "true");
  const { runs } = await api(`/api/runs?${params}`);

  const panel = $("#tab-runs");
  const option = (value, text) => `<option value="${value}" ${state.runFilters.outcome === value ? "selected" : ""}>${text}</option>`;
  panel.innerHTML = `
    <div class="toolbar">
      <div class="filters">
        <input id="f-wf" placeholder="工作流" value="${esc(state.runFilters.workflow_key)}" />
        <select id="f-outcome">${option("", "全部结果")}${option("success", "成功")}${option("partial", "部分完成")}${option("failed", "失败")}${option("in_progress", "进行中")}</select>
        <label class="row"><input type="checkbox" id="f-verified" ${state.runFilters.verified_only ? "checked" : ""} /> 只看黄金样本</label>
        <button id="f-apply" class="btn small">筛选</button>
      </div>
      <span class="muted">${runs.length} 条</span>
    </div>
    ${
      runs.length === 0
        ? `<div class="card"><p class="muted">还没有记录</p></div>`
        : `<div class="card scroll-x"><table class="table">
            <thead><tr><th>编号</th><th>工作</th><th>结果</th><th>过程</th><th>技能</th><th></th></tr></thead>
            <tbody>
              ${runs
                .map((r) => {
                  const skills = (r.skills_used || []).map((s) => `${s.skill}${s.digest ? "@" + s.digest : ""}`).join(", ");
                  const m = r.metrics || {};
                  const mine = r.actor_id === state.me.user;
                  const canConfirm = (mine || manages()) && r.status === "finished" && r.outcome === "success";
                  return `<tr>
                    <td><code>${esc(r.id)}</code><div class="muted">${esc(r.actor_id)}</div></td>
                    <td><strong>${esc(r.title)}</strong><div class="muted">${esc(r.workflow_key)}${r.hub?.task_id ? " · " + esc(r.hub.task_id) : ""}</div><div>${esc(r.l0_one_liner)}</div></td>
                    <td>${outcomeBadge(r.outcome, r.verified)}</td>
                    <td class="muted nowrap">工具 ${m.tool_call_count || 0} · 出错 ${m.tool_error_count || 0}<br/>纠正 ${m.user_correction_count || 0} · 卡点 ${m.friction_count || 0}</td>
                    <td><code>${esc(skills || "-")}</code></td>
                    <td class="row">
                      <button class="btn small" data-inspect-run="${esc(r.id)}">详情</button>
                      ${canConfirm ? `<button class="btn small ${r.verified ? "" : "ok"}" data-verify-run="${esc(r.id)}" data-next="${!r.verified}">${r.verified ? "取消黄金" : "确认黄金"}</button>` : ""}
                      ${mine || isAdmin() ? `<button class="btn small danger" data-del-run="${esc(r.id)}">删除</button>` : ""}
                    </td>
                  </tr>`;
                })
                .join("")}
            </tbody>
          </table></div>`
    }
  `;

  $("#f-apply").onclick = guard(async () => {
    state.runFilters.workflow_key = $("#f-wf").value.trim();
    state.runFilters.outcome = $("#f-outcome").value;
    state.runFilters.verified_only = $("#f-verified").checked;
    await loadRuns();
  });
  on(panel, "[data-inspect-run]", (btn) => inspectRun(btn.dataset.inspectRun));
  on(panel, "[data-verify-run]", async (btn) => {
    const next = btn.dataset.next === "true";
    const answer = await ask({
      title: next ? `把 ${btn.dataset.verifyRun} 确认为黄金样本` : `取消 ${btn.dataset.verifyRun} 的黄金样本`,
      fields: [{ name: "note", label: "说明", value: next ? "结果已验收" : "" }],
    });
    if (!answer) return;
    await post(`/api/runs/${path(btn.dataset.verifyRun)}/verify`, { verified: next, note: answer.note });
    toast(next ? "已确认" : "已取消");
    await loadRuns();
  });
  on(panel, "[data-del-run]", async (btn) => {
    const answer = await ask({ title: `删除 ${btn.dataset.delRun}`, note: "过程内容会被清空，不能恢复。", ok: "删除", danger: true });
    if (!answer) return;
    await api(`/api/runs/${path(btn.dataset.delRun)}`, { method: "DELETE" });
    toast("已删除");
    await loadRuns();
  });
}

async function inspectRun(runId) {
  // Someone else's golden run is readable up to the summary only.
  const run = await api(`/api/runs/${path(runId)}?layer=L2`).catch(() => api(`/api/runs/${path(runId)}?layer=L1`));
  const s = run.summary || {};
  const events = run.events || [];
  const eventsHtml = events
    .map(
      (ev) => `<tr>
      <td>${ev.seq}</td>
      <td><span class="badge">${esc(ev.source)}</span> <code>${esc(ev.kind)}</code></td>
      <td>${esc(ev.phase || "-")}</td>
      <td>${esc(ev.summary)}${ev.tool_name ? ` <code>[${esc(ev.tool_name)}]</code>` : ""}</td>
    </tr>`
    )
    .join("");
  openDrawer(
    `${run.id} · ${run.title}`,
    `
    <div class="row gap-below">${outcomeBadge(run.outcome, run.verified)} <span class="badge">${esc(run.workflow_key)}</span> <span class="muted">${esc(run.agent || "")}</span></div>
    <div class="card">
      <p><b>完成了什么：</b>${esc(s.what_done || "-")}</p>
      <p><b>卡点与解法：</b>${esc(s.friction_and_fix || "-")}</p>
      <p><b>技能反馈：</b>${esc(s.skill_feedback || "-")}</p>
      <p><b>验证依据：</b>${esc(s.verification_evidence || "-")}</p>
      <p><b>可复用步骤：</b>${(s.reusable_steps || []).map((x) => `<span class="badge info">${esc(x)}</span>`).join(" ") || "-"}</p>
    </div>
    ${
      events.length
        ? `<div class="card scroll-x">
            <strong>过程（${events.length}）</strong>
            <table class="table"><thead><tr><th>#</th><th>类型</th><th>阶段</th><th>摘要</th></tr></thead><tbody>${eventsHtml}</tbody></table>
          </div>`
        : ""
    }
  `
  );
}

/* ---------- 技能 ---------- */

async function loadSkills() {
  const { skills } = await api("/api/skills");
  const panel = $("#tab-skills");
  panel.innerHTML = `
    ${state.me?.skills_dir ? `<div class="toolbar"><span class="muted">目录 <code>${esc(state.me.skills_dir)}</code>${state.me.publish_dir ? ` · 发布到 <code>${esc(state.me.publish_dir)}</code>` : ""}</span></div>` : ""}
    ${
      skills.length === 0
        ? `<div class="card"><p class="muted">技能库是空的</p></div>`
        : `<div class="grid">
            ${skills
              .map(
                (s) => `<div class="card">
                  <div class="card-head">
                    <strong>${esc(s.name)}</strong>
                    ${maturityBadge(s.maturity)}
                  </div>
                  <p class="muted">${esc(s.description || "")}</p>
                  <div class="row muted small-text gap-below">
                    <span>版本 <code>${esc(s.current_digest || "-")}</code></span>
                    <span>${s.entry_lines}/${s.line_limit} 行</span>
                    <span>用过 ${s.run_count} 次 · 黄金 ${s.verified_golden_count}</span>
                    <span>考题 ${s.active_eval_cases}</span>
                    ${s.open_proposals ? `<span class="badge info">${s.open_proposals} 份提案</span>` : ""}
                  </div>
                  <div class="row">
                    <button class="btn small" data-health="${esc(s.name)}">体检</button>
                    ${manages() ? `<button class="btn small" data-promote="${esc(s.name)}" data-now="${esc(s.maturity)}">改成熟度</button>` : ""}
                  </div>
                </div>`
              )
              .join("")}
          </div>`
    }
  `;
  on(panel, "[data-health]", (btn) => inspectSkill(btn.dataset.health));
  on(panel, "[data-promote]", async (btn) => {
    const answer = await ask({
      title: `${btn.dataset.promote} 的成熟度`,
      fields: [
        { name: "target", options: Object.entries(MATURITY), value: btn.dataset.now },
        { name: "note", label: "说明" },
      ],
    });
    if (!answer) return;
    const res = await post(`/api/skills/${path(btn.dataset.promote)}/promote`, { target_maturity: answer.target, note: answer.note });
    toast(res.published_path ? "已发布" : "已更新");
    await loadSkills();
  });
}

async function inspectSkill(name) {
  const [health, { snapshots }, { cases }] = await Promise.all([
    api(`/api/skills/${path(name)}/health`),
    api(`/api/skills/${path(name)}/snapshots`),
    api(`/api/skills/${path(name)}/evals`),
  ]);
  const cmp = health.version_comparison;
  const cmpHtml = cmp
    ? `<div class="card">
        <strong>新版 <code>${esc(cmp.newer_digest)}</code> 对比旧版 <code>${esc(cmp.older_digest)}</code></strong>
        ${cmp.regression_warning ? `<span class="badge bad">新版变差</span>` : ""}
        <p class="muted">成功率 ${cmp.delta_success_rate ?? "-"} · 一次通过率 ${cmp.delta_first_pass_rate ?? "-"} · 人工纠正 ${cmp.delta_avg_user_corrections ?? "-"}</p>
      </div>`
    : "";
  const pct = (v) => (v != null ? Math.round(v * 100) + "%" : "-");
  const versionsRows = (health.versions || [])
    .map(
      (v) => `<tr>
      <td><code>${esc(v.digest)}</code> ${esc(v.version_tag || "")}</td>
      <td>${v.stats.finished_count}（黄金 ${v.stats.verified_golden_count}）</td>
      <td>${pct(v.stats.success_rate)}</td>
      <td>${pct(v.stats.first_pass_rate)}</td>
      <td>${v.stats.avg_user_corrections ?? "-"}</td>
    </tr>`
    )
    .join("");
  const snapRows = snapshots
    .map(
      (s) => `<tr>
      <td><strong>${esc(s.version_tag)}</strong> <code>${esc(s.entry_digest)}</code>${s.entry_digest === health.current_digest ? ` <span class="badge ok">当前</span>` : ""}<div class="muted">${day(s.created_at)}</div></td>
      <td>${esc(s.note || "-")}</td>
      <td>${manages() ? `<button class="btn small danger" data-rb-id="${s.id}" data-rb-tag="${esc(s.version_tag)}">退回这一版</button>` : ""}</td>
    </tr>`
    )
    .join("");
  const evalRows = cases
    .map(
      (c) => `<li><strong>${esc(c.id)} · ${esc(c.title)}</strong>
        ${c.verified_by ? `<span class="badge ok">已确认</span>` : manages() ? `<button class="btn small" data-case="${esc(c.id)}">确认</button>` : `<span class="badge warn">待确认</span>`}
        <div class="muted">${esc(c.scenario_prompt.slice(0, 160))}</div></li>`
    )
    .join("");

  openDrawer(
    name,
    `
    ${cmpHtml}
    <div class="card scroll-x">
      <strong>各版本</strong>
      <table class="table"><thead><tr><th>版本</th><th>完成</th><th>成功率</th><th>一次通过</th><th>人工纠正</th></tr></thead><tbody>${versionsRows || '<tr><td colspan="5" class="muted">还没有数据</td></tr>'}</tbody></table>
    </div>
    <div class="card scroll-x">
      <strong>历史版本（${snapshots.length}）</strong>
      <table class="table"><tbody>${snapRows || '<tr><td class="muted">还没有</td></tr>'}</tbody></table>
    </div>
    <div class="card">
      <strong>考题（${cases.length}）</strong>
      <ul class="plain">${evalRows || '<li class="muted">还没有</li>'}</ul>
    </div>
  `
  );

  const drawer = $("#drawer-content");
  on(drawer, "[data-rb-id]", async (btn) => {
    const answer = await ask({
      title: `把 ${name} 退回 ${btn.dataset.rbTag}`,
      fields: [{ name: "reason", label: "原因", required: true }],
      ok: "退回",
      danger: true,
    });
    if (!answer) return;
    await post(`/api/skills/${path(name)}/rollback`, { snapshot_id: Number(btn.dataset.rbId), reason: answer.reason });
    toast("已退回");
    await Promise.all([inspectSkill(name), loadSkills()]);
  });
  on(drawer, "[data-case]", async (btn) => {
    await post(`/api/skills/${path(name)}/evals/${path(btn.dataset.case)}/verify`);
    toast("已确认");
    await inspectSkill(name);
  });
}

/* ---------- 提案 ---------- */

const isOpen = (p) => !["applied", "rejected", "rolled_back"].includes(p.status);

async function loadProposals() {
  const { proposals } = await api("/api/proposals");
  const panel = $("#tab-proposals");
  panel.innerHTML =
    proposals.length === 0
      ? `<div class="card"><p class="muted">还没有提案</p></div>`
      : proposals
          .map((p) => {
            const g = p.guardrail_report || {};
            const latest = (p.evaluations || [])[0];
            const tone = p.status === "applied" ? "ok" : p.status === "rejected" || p.status === "rolled_back" ? "bad" : "info";
            return `<div class="card">
              <div class="card-head">
                <div>
                  <code>${esc(p.id)}</code> <strong>${esc(p.skill_name)}</strong> · ${esc(p.title)}
                  <span class="badge">${esc(KIND[p.kind] || p.kind)}</span>
                  <span class="badge ${tone}">${esc(STATUS[p.status] || p.status)}</span>
                  ${isOpen(p) && !g.passed ? `<span class="badge bad">检查未过</span>` : ""}
                  ${isOpen(p) && latest ? verdictBadge(latest) : ""}
                </div>
                <button class="btn small ${isOpen(p) && manages() ? "primary" : ""}" data-open-prop="${esc(p.id)}">${isOpen(p) && manages() ? "审阅" : "查看"}</button>
              </div>
              <p class="muted tight">${esc(p.rationale.slice(0, 180))}</p>
            </div>`;
          })
          .join("");
  on(panel, "[data-open-prop]", (btn) => inspectProposal(btn.dataset.openProp));
}

async function inspectProposal(id) {
  const p = await api(`/api/proposals/${path(id)}`);
  const g = p.guardrail_report || {};
  const latest = (p.evaluations || [])[0];
  const evaluated = latest && ["pass", "warn"].includes(latest.verdict);
  const errs = (g.errors || []).map((e) => `<li class="error">${esc(e)}</li>`).join("");
  const warns = (g.warnings || []).map((w) => `<li class="warn-text">${esc(w)}</li>`).join("");
  const evals = (p.evaluations || [])
    .map((e) => `<li>${verdictBadge(e)} <span class="muted">${esc(e.evaluator_actor || "")} ${day(e.created_at)}</span><div>${esc(e.summary)}</div></li>`)
    .join("");
  const blocked = !g.passed ? "检查未过，不能采纳" : !latest ? "还没有评估，不能采纳" : !evaluated ? "最近一次评估未过，不能采纳" : "";

  openDrawer(
    `${p.id} · ${p.skill_name}`,
    `
    <div class="card">
      <p>${esc(p.rationale)}</p>
      <p class="muted">依据 ${(p.evidence_run_ids || []).map((x) => `<code>${esc(x)}</code>`).join(" ") || "-"} · 提出 ${esc(p.created_by || "")}${p.created_agent ? "（" + esc(p.created_agent) + "）" : ""}</p>
      <p class="muted">改 ${(p.proposed_files || []).map((x) => `<code>${esc(x)}</code>`).join(" ") || "-"}${(p.deleted_files || []).length ? " · 删 " + p.deleted_files.map((x) => `<code>${esc(x)}</code>`).join(" ") : ""}</p>
      ${errs || warns ? `<ul class="plain">${errs}${warns}</ul>` : ""}
    </div>
    <div class="card">${renderDiff(p.diff_text)}</div>
    <div class="card">
      <strong>评估（${(p.evaluations || []).length}）</strong>
      <ul class="plain">${evals || '<li class="muted">还没有</li>'}</ul>
    </div>
    ${p.decision_note ? `<div class="card"><span class="badge">${esc(STATUS[p.status] || p.status)}</span> ${esc(p.decided_by || "")} ${day(p.decided_at)}<div>${esc(p.decision_note)}</div></div>` : ""}
    ${
      isOpen(p) && manages()
        ? `<div class="decide">
            ${blocked ? `<span class="muted">${blocked}</span>` : `<button class="btn ok" id="prop-apply">采纳并写入技能库</button>`}
            <button class="btn danger" id="prop-reject">驳回</button>
          </div>`
        : ""
    }
  `
  );

  const apply = $("#prop-apply");
  if (apply)
    apply.onclick = guard(async () => {
      const answer = await ask({ title: `采纳 ${p.id}`, fields: [{ name: "note", label: "说明", value: "已核对改动和依据", required: true }], ok: "采纳" });
      if (!answer) return;
      await post(`/api/proposals/${path(p.id)}/apply`, { decision_note: answer.note });
      toast("已写入技能库");
      closeDrawer();
      await loadProposals();
    });
  const reject = $("#prop-reject");
  if (reject)
    reject.onclick = guard(async () => {
      const answer = await ask({ title: `驳回 ${p.id}`, fields: [{ name: "reason", label: "原因", required: true, long: true }], ok: "驳回", danger: true });
      if (!answer) return;
      await post(`/api/proposals/${path(p.id)}/reject`, { reason: answer.reason });
      toast("已驳回");
      closeDrawer();
      await loadProposals();
    });
}

/* ---------- 成员 ---------- */

function tokenRows(tokens, memberId) {
  if (!tokens.length) return `<tr><td class="muted">还没有令牌</td></tr>`;
  return tokens
    .map(
      (t) => `<tr>
      <td><code>${esc(t.digest_prefix)}</code> ${esc(t.label || "")}</td>
      <td class="muted">${day(t.created_at)}</td>
      <td>${t.revoked_at ? `<span class="badge">已吊销</span>` : `<button class="btn small danger" data-revoke="${esc(t.digest_prefix)}" data-member="${esc(memberId)}">吊销</button>`}</td>
    </tr>`
    )
    .join("");
}

async function issueToken(memberId) {
  const answer = await ask({ title: `给 ${memberId} 发令牌`, fields: [{ name: "label", label: "用在哪台机器" }], ok: "生成" });
  if (!answer) return false;
  const res = await post(`/api/members/${path(memberId)}/tokens`, { label: answer.label });
  openDrawer(
    `${memberId} 的新令牌`,
    `<div class="card">
      <p>只显示这一次。交给本人，存到 <code>~\\.aipm-memory\\token</code>。</p>
      <pre class="codebox" id="new-token">${esc(res.token)}</pre>
      <button class="btn small" id="copy-token">复制</button>
    </div>`
  );
  $("#copy-token").onclick = guard(async () => {
    try {
      await navigator.clipboard.writeText(res.token);
      toast("已复制");
    } catch {
      // Some browsers refuse the clipboard on plain http; select the text so Ctrl+C works.
      const range = document.createRange();
      range.selectNodeContents($("#new-token"));
      const selection = getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      toast("已选中，按 Ctrl+C 复制");
    }
  });
  return true;
}

async function revokeToken(btn) {
  const answer = await ask({ title: `吊销令牌 ${btn.dataset.revoke}`, note: "用这个令牌的 Agent 会立刻连不上。", ok: "吊销", danger: true });
  if (!answer) return false;
  await api(`/api/members/${path(btn.dataset.member)}/tokens/${path(btn.dataset.revoke)}`, { method: "DELETE" });
  toast("已吊销");
  return true;
}

async function loadMembers() {
  const me = state.me.user;
  const [{ members }, { tokens }] = await Promise.all([api("/api/members"), api(`/api/members/${path(me)}/tokens`)]);
  const panel = $("#tab-members");
  const roleOptions = (now) => Object.entries(ROLE).map(([v, text]) => `<option value="${v}" ${v === now ? "selected" : ""}>${text}</option>`).join("");
  panel.innerHTML = `
    <div class="card">
      <div class="card-head"><strong>我的令牌</strong><button class="btn small" id="my-token">新令牌</button></div>
      <table class="table"><tbody>${tokenRows(tokens, me)}</tbody></table>
    </div>
    <div class="card scroll-x">
      <div class="card-head"><strong>成员（${members.length}）</strong>${isAdmin() ? `<button class="btn small primary" id="add-member">添加成员</button>` : ""}</div>
      <table class="table"><tbody>
        ${members
          .map(
            (m) => `<tr>
            <td><strong>${esc(m.name)}</strong> <span class="muted">${esc(m.id)}</span>${m.active === false ? ` <span class="badge bad">已停用</span>` : ""}${m.recording_paused ? ` <span class="badge warn">暂停记录中</span>` : ""}</td>
            <td>${isAdmin() ? `<select data-role="${esc(m.id)}">${roleOptions(m.role)}</select>` : esc(ROLE[m.role] || m.role)}</td>
            <td class="row">${
              isAdmin()
                ? `<button class="btn small" data-tokens="${esc(m.id)}">令牌</button>
                   <button class="btn small ${m.active === false ? "" : "danger"}" data-active="${esc(m.id)}" data-next="${m.active === false}">${m.active === false ? "启用" : "停用"}</button>`
                : ""
            }</td>
          </tr>`
          )
          .join("")}
      </tbody></table>
    </div>
  `;

  $("#my-token").onclick = guard(async () => {
    if (await issueToken(me)) await loadMembers();
  });
  on(panel, "[data-revoke]", async (btn) => {
    if (await revokeToken(btn)) await loadMembers();
  });
  const add = $("#add-member");
  if (add)
    add.onclick = guard(async () => {
      const answer = await ask({
        title: "添加成员",
        fields: [
          { name: "id", label: "编号（字母数字）", required: true },
          { name: "name", label: "姓名", required: true },
          { name: "role", label: "角色", options: Object.entries(ROLE), value: "member" },
        ],
        ok: "添加",
      });
      if (!answer) return;
      await post("/api/members", answer);
      toast("已添加");
      await loadMembers();
    });
  panel.querySelectorAll("[data-role]").forEach((select) => {
    select.onchange = guard(async () => {
      try {
        await api(`/api/members/${path(select.dataset.role)}`, { method: "PATCH", body: JSON.stringify({ role: select.value }) });
        toast("已更新");
      } finally {
        await loadMembers();
      }
    });
  });
  on(panel, "[data-active]", async (btn) => {
    const next = btn.dataset.next === "true";
    if (!next) {
      const answer = await ask({ title: `停用 ${btn.dataset.active}`, note: "这个人的令牌会立刻失效。", ok: "停用", danger: true });
      if (!answer) return;
    }
    await api(`/api/members/${path(btn.dataset.active)}`, { method: "PATCH", body: JSON.stringify({ active: next }) });
    toast(next ? "已启用" : "已停用");
    await loadMembers();
  });
  on(panel, "[data-tokens]", (btn) => memberTokens(btn.dataset.tokens));
}

async function memberTokens(memberId) {
  const { tokens } = await api(`/api/members/${path(memberId)}/tokens`);
  openDrawer(
    `${memberId} 的令牌`,
    `<div class="card"><table class="table"><tbody>${tokenRows(tokens, memberId)}</tbody></table></div>
     <button class="btn primary" id="issue-for">发新令牌</button>`
  );
  $("#issue-for").onclick = guard(() => issueToken(memberId));
  on($("#drawer-content"), "[data-revoke]", async (btn) => {
    if (await revokeToken(btn)) await memberTokens(memberId);
  });
}

/* ---------- 接入 ---------- */

function loadInstall() {
  const origin = esc(window.location.origin);
  const home = "$env:USERPROFILE\\.aipm-memory";
  $("#tab-install").innerHTML = `
    <div class="card">
      <strong>1. 存好自己的令牌</strong>
      <p class="muted">在「成员」页生成，每人用自己的。</p>
      <pre class="codebox">New-Item -ItemType Directory -Force "${home}" | Out-Null
Read-Host "粘贴令牌" | Set-Content "${home}\\token" -NoNewline -Encoding ascii</pre>
    </div>
    <div class="card">
      <strong>2. 安装</strong>
      <pre class="codebox">$env:AIPM_MEMORY_URL = "${origin}"
Invoke-WebRequest "$env:AIPM_MEMORY_URL/client/launcher.py" -OutFile "$env:TEMP\\aipm-memory-launcher.py"
python "$env:TEMP\\aipm-memory-launcher.py" install</pre>
    </div>
    <div class="card">
      <strong>3. 登记到 Agent</strong>
      <p class="muted">Claude Code</p>
      <pre class="codebox">claude mcp add --scope local aipm-memory --env AIPM_MEMORY_URL=${origin} --env AIPM_MEMORY_TOKEN_FILE="${home}\\token" -- python "${home}\\launcher.py" mcp</pre>
      <p class="muted">Codex</p>
      <pre class="codebox">codex mcp add aipm-memory --env AIPM_MEMORY_URL=${origin} --env AIPM_MEMORY_TOKEN_FILE="${home}\\token" -- python "${home}\\launcher.py" mcp</pre>
      <p class="muted">Antigravity：并进工作区 <code>.agents/mcp_config.json</code>，路径换成自己的</p>
      <pre class="codebox">{
  "mcpServers": {
    "aipm-memory": {
      "command": "python",
      "args": ["C:/Users/你的用户名/.aipm-memory/launcher.py", "mcp"],
      "env": {
        "AIPM_MEMORY_URL": "${origin}",
        "AIPM_MEMORY_TOKEN_FILE": "C:/Users/你的用户名/.aipm-memory/token"
      }
    }
  }
}</pre>
    </div>
    <div class="card">
      <strong>4. 可选：自动记录每次工具调用</strong>
      <p class="muted">把第二条命令打印的内容贴进 Agent 的 hooks 配置。</p>
      <pre class="codebox">$env:AIPM_MEMORY_URL = "${origin}"
python "${home}\\launcher.py" install --hook
python "${home}\\launcher.py" hook-config</pre>
    </div>
  `;
}

/* ---------- 外壳 ---------- */

const LOADERS = { runs: loadRuns, skills: loadSkills, proposals: loadProposals, members: loadMembers, install: loadInstall };

async function showTab(name) {
  state.tab = name;
  document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
  document.querySelectorAll(".panel").forEach((p) => p.classList.toggle("hidden", p.id !== `tab-${name}`));
  try {
    await LOADERS[name]();
  } catch (err) {
    $(`#tab-${name}`).innerHTML = `<div class="card"><p class="error">${esc(err.message)}</p></div>`;
  }
}

function renderMe() {
  $("#me-label").textContent = `${state.me.name} · ${ROLE[state.me.role] || state.me.role}`;
  const btn = $("#pause-btn");
  btn.textContent = state.me.recording_paused ? "恢复记录" : "暂停记录";
  btn.className = `btn small ${state.me.recording_paused ? "ok" : ""}`;
}

function showLogin(message = "") {
  $("#login-view").classList.remove("hidden");
  $("#app-view").classList.add("hidden");
  $("#login-error").textContent = message;
  $("#login-error").classList.toggle("hidden", !message);
}

async function boot() {
  if (!state.token) return showLogin();
  try {
    state.me = await api("/api/me");
  } catch (err) {
    localStorage.removeItem(STORAGE_KEY);
    state.token = "";
    return showLogin(err.message);
  }
  $("#login-view").classList.add("hidden");
  $("#app-view").classList.remove("hidden");
  renderMe();
  await showTab(state.tab);
}

$("#login-btn").onclick = () => {
  const val = $("#token-input").value.trim();
  if (!val) return;
  $("#token-input").value = "";
  state.token = val;
  localStorage.setItem(STORAGE_KEY, val);
  boot();
};
$("#token-input").onkeydown = (e) => { if (e.key === "Enter") $("#login-btn").click(); };
$("#logout-btn").onclick = () => { localStorage.removeItem(STORAGE_KEY); state.token = ""; state.me = null; boot(); };
$("#pause-btn").onclick = guard(async () => {
  const next = !state.me.recording_paused;
  await post("/api/me/recording", { paused: next });
  state.me.recording_paused = next;
  renderMe();
  toast(next ? "已暂停记录" : "已恢复记录");
});
$("#nav-tabs").querySelectorAll(".tab").forEach((btn) => { btn.onclick = () => showTab(btn.dataset.tab); });
$("#drawer-close").onclick = closeDrawer;
$("#drawer-x").onclick = closeDrawer;

boot();
