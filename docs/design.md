# AIPM-MEMORY 架构与方案设计（v0.2）

> 接入指南：[host-connections.md](host-connections.md)

## 1. 定位与已确认口径

`AIPM-MEMORY` 是面向 **SKILL 专门培养与日常工作流复盘** 的独立 MCP 服务，**按需安装**在参与技能培养或试点的成员机器/项目中；普通成员无需安装，直接消费培养成熟并发布出去的 SKILL。

和 `AIPM-HUB` 的界限：不装本服务时，平台不记录工作流，也不要求 Agent 沉淀技能；装了，Agent 每件活都记录，并在结束时自己起草技能改进提案。提案是否生效始终由管理者在网页上决定。

| 决策项 | 已定口径 |
| --- | --- |
| 运行与存储形态 | 独立 HTTP 服务：FastAPI + PostgreSQL 16 + Streamable HTTP (`/mcp`) + stdlib 冷更新 stdio 桥接（与 `AIPM-HUB` 同技术栈，默认端口 `18766`，数据库 `15433`） |
| 打点方式 | 双通道：MCP 显式打点（全宿主通用、定边界与成功结论） + Claude Code / Codex 本地轻量 Hook 自动采工具、技能指纹与文件轨迹（`< 2s` 返回、本地脱敏、断网补传） |
| 记录范围 | 日常任意工作流均可打点；可选关联 `AIPM-HUB` 的 `hub_task_id`、`hub_pipeline_id`、`hub_pipeline_step` 与技能目录 |
| 智能提炼与落盘 | 复用当前宿主 Agent（Claude Code / Codex / Antigravity）调用 MCP 完成轨迹挖掘、小步 Diff 提案与独立评估，不另配模型 API Key；管理者在网页上确认后落盘到目标技能库，旧版自动留底可回滚 |

## 2. 核心闭环

```
日常工作流执行
  ├─ 自动层（Hook）：工具序列 / 报错重试 / 读过的 SKILL 指纹 / 改动文件（本机脱敏）
  └─ 显式层（MCP）：每件活 start_run → log_event（卡点/纠正/技能缺漏）→ finish_run（结论+小结，返回下一步提示）
          │
          ▼  本人或管理者在网页上确认 → 黄金样本（Golden Run）
复盘与挖掘（list_runs / get_run(L0/L1/L2) / skill_health / mine_workflow）
  ├─ 0→1：对齐同一类任务的多次成功轨迹，抽取稳定步骤与防坑检查项 → 起草新 SKILL
  └─ 1→N：按技能版本指纹统计通过率、用户打断率、摩擦热点、死条文 → 起草小步 Diff
          │
          ▼  propose_skill_change（绑定 run_id 证据 + 静态守门）
独立评审与考题回归（manage_eval_cases / evaluate_proposal）
  ├─ 留出案例（Holdout）必须是已结束的记录，且不能与起草证据重叠
  └─ 沉淀 3~10 个脱敏验收考题（evals/），防越改越差
          │
          ▼  管理者在网页「优化提案」采纳（Agent 没有落盘工具）；前提：静态检查通过、
          │  最近一次评估为通过或有保留、起草后被改的文件没有再变
原子落盘 + 旧版全文件快照（skill_snapshots）+ 审计留痕（audit_decisions）
  ├─ 上线后按新旧版本指纹继续自动对比效果；变差由管理者在网页退回任一历史版本
  └─ 达标后由管理者改成熟度：draft → incubating → reusable → published（配了发布目录时复制过去）
```

## 3. 借鉴与取舍

- **目录式逻辑地址 + 三层渐进摘要**：每条运行轨迹、每个技能都支持 `L0`（一句话 + 核心指标）、`L1`（阶段轨迹、摩擦点、五栏小结）、`L2`（完整事件流），导出时按 `memory://runs/`、`memory://skills/`、`memory://proposals/` 落成纯 Markdown/JSON，数据随时可搬走。
- **小步增量 + 防退化守门**：`propose_skill_change` 强制绑定 `evidence_run_ids`，自动计算 unified diff，拦截密钥泄露、非法 frontmatter、超出行数上限（默认 500 行），并提示疑似本机绝对路径或硬编码任务号。
- **版本指纹与 `AIPM-HUB` 完全同口径**：文件版本一律为 UTF-8 内容 `SHA-256` 前 12 位；技能版本为 `SKILL.md` 指纹，可直接与 `AIPM-HUB-next` 的 `skill_file_versions` 对齐。
- **隐私与故障隔离**：成员可随时在网页/API 暂停自己的记录或删除某次运行记录；`AIPM-MEMORY` 停服不影响任何 Agent 日常工作，也不影响 `AIPM-HUB`。

## 4. 数据模型（PostgreSQL）

| 表 | 职责 |
| --- | --- |
| `members` / `member_tokens` | 独立身份与个人 Bearer 令牌（仅存 SHA-256 摘要），含成员级 `recording_paused` 开关 |
| `workflow_runs` | 一次工作流打点主记录（`MR-1` 起）：工作流标识、目标、结果、黄金样本标记、可选 HUB 关联字段、聚合指标、五栏小结、L0 一句话摘要 |
| `run_events` | 轨迹明细事件（来自 MCP 或 Hook）：序号、来源、类型、阶段、工具、技能与版本指纹、耗时、脱敏摘要与附加 JSONB |
| `skills_catalog` | 技能培养台账：成熟度（`draft` / `incubating` / `reusable` / `published` / `archived`）、当前指纹、行数上限、负责人 |
| `skill_snapshots` | 不可变全文件版本快照（`SKILL.md` + `references/` + `scripts/` + `evals/`），用于对比与一键无损回滚 |
| `skill_proposals` | 新建/优化/精简提案（`SP-1` 起）：基准指纹、拟改文件、unified diff、绑定证据、逐项改动说明、静态守门报告、决策状态 |
| `skill_eval_cases` | 技能配套的脱敏回归考题（`EC-1` 起）：场景、检查项、反模式、来源 `run_id` |
| `proposal_evaluations` | 独立评估记录（回看/重放/AB 对比）：留出样本校验、逐题结果、结论 |
| `audit_decisions` | 不可变治理审计日志：谁、经哪个入口、何时做了确认/采纳/驳回/回滚/晋升/删记录 |

## 5. MCP 工具清单（12 个）

- **状态与目录**：`memory_status`、`list_skills`
- **打点采集**：`start_run`、`log_event`、`finish_run`
- **复盘与挖掘**：`list_runs`、`get_run`、`skill_health`、`mine_workflow`
- **培养与评估**：`propose_skill_change`、`manage_eval_cases`、`evaluate_proposal`

采纳、驳回、退回版本、改成熟度、确认考题、确认黄金样本都不是 MCP 工具，只能由人在网页上做（接口按令牌角色和入口两样一起判断）。

### 写技能文件的规则

- 只管 UTF-8 文本文件；图片、超过 512 KB 的文件、以点开头的文件原样保留，提案不能改也不能删它们。
- 写入是整目录换入：先完整复制一份，改好后再换上去，失败时把原目录放回。
- 已有文件保持原来的换行风格，新文件用 LF。
- 提案记下起草时每个文件的指纹，采纳时逐个核对；`expected_base_digest` 只是额外一道核对。
- 同一个技能的采纳、退回、改成熟度互相排队；先记数据库，最后才写盘。
- 退回按整套文件的指纹认版本，只改了 `references/` 的版本也能退。

## 6. 环境变量配置

支持写入 `.local/env`（一行一个 `AIPM_MEMORY_xxx=值`，环境变量优先）：

| 变量 | 说明 | 默认值 |
| --- | --- | --- |
| `AIPM_MEMORY_DATABASE_URL` | PostgreSQL 连接串（`postgresql+psycopg://...`） | 本机 Compose `127.0.0.1:15433/aipm_memory` |
| `AIPM_MEMORY_TOKEN` | 管理员/搭建者启动令牌 | 首次运行自动生成 `.local/token` |
| `AIPM_MEMORY_ACTOR` | 搭建者成员编号 | `local-dev` |
| `AIPM_MEMORY_SKILLS_DIR` | 培养读写的主技能库目录 | `<仓库>/skills`（可指向项目 `.agents/skills` 或 `../AIPM-HUB/skills`） |
| `AIPM_MEMORY_PUBLISH_DIR` | 可选发布目录（成熟度改为 `published` 时复制过去；与主目录相同时不复制） | 空（不另行复制） |
| `AIPM_MEMORY_PORT` | HTTP 服务端口 | `18766` |
| `AIPM_MEMORY_HOST` | 监听地址 | `127.0.0.1` |
