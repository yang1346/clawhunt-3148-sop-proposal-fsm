# 交付说明 · 状态机交付套件（工单 2825 / 3148 / 2563 / 3057）

本文回答两个问题：
1. **每个工单的哪条验收标准，由本套件的哪个文件/哪条用例兜住**（可点验）；
2. **本套件没做的、工单交付前还必须补什么**（如实列出，不夸大）。

配套材料：`README.md`（运行方式、状态图、流转表、SQLite/PostgreSQL 差异）、
`fixtures/*.json`（状态机定义，代码生成）、`tests/`（328 条用例）。

> 实测结论：`python -m pytest` → **328 passed**；`alembic upgrade head` /
> `downgrade -1` 在 SQLite 上均成功；`uvicorn app.main:app` **真实启动**并完成
> 五步流转、审计查询、409/403/422 实测（见文末「实测记录」）。

---

## 0. 先讲清楚：这套东西在项目里的定位

四个工单都是**同一个技术母题的不同业务皮肤**：声明式状态机 + 每次流转一条审计 +
幂等 + 权限闸门 + 整数分金额 + 软删除 + `org_id`/`site_id` 隔离。

本套件把这层母题抽成 **可复用内核**（`fsm.py` / `audit.py` / `money.py` /
`app/` / `alembic/`），再把四个工单的状态机**各自声明成一张表**（`machines.py`）。
因此：

- 需要**新工单**时：在 `machines.py` 加一张表 + 在 `app/resources.py` 加一个
  `ResourceSpec`，路由/审计/幂等/权限全部自动具备；
- 单个工单交付时：把对应机器与业务字段接进该项目自己的模型层即可，
  不需要重写流转逻辑。

**注意**：本套件是「内核 + 演示应用」，**不是**四个工单的完整业务系统。每个工单仍
需要它自己的业务表、聚合校验、报表、定时任务等——第 3 节逐条列出。

---

## 1. 工单 3148（S6-SOPR-013）· 改进提案登记与评审流转

### 1.1 验收标准 → 文件 → 用例

| # | 验收标准（原文） | 实现位置 | 证据（pytest 用例） |
| --- | --- | --- | --- |
| 1 | 状态机的每条合法流转各有一条测试通过，另有至少 5 条非法流转返回 409 | `machines.py::SOP_PROPOSAL`（10 条流转）；`app/routers/resources.py::transition` | `tests/test_transitions_legal.py::TestSopProposalLegalTransitions`（**10 条，每条一个用例**）；`tests/test_transitions_illegal.py::TestIllegalTransitions409`（该工单 **7 条**显式断言 `409`，全项目 **11 条**显式断言 `409`，另 2 条断言 409 响应体与"不写审计"） |
| 2 | 非 SOP 负责人执行 accept 返回 403（有测试） | `machines.py`：`accept/reject/needs_revision/start_review/schedule/release` 的 `required_roles={sop_owner, admin}`；`fsm.py::Forbidden` → 403 | `tests/test_transitions_illegal.py::test_non_owner_accept_returns_403`（及 `_reject_`、`_schedule_` 各一条） |
| 3 | 每次流转后 `sop_proposal_event` 新增一条记录，`from_status`/`to_status` 正确 | `app/services.py::apply_transition`（同事务写事件）；`app/models.py::SopProposalEvent`；`audit.py::verify_chain` | `tests/test_audit_trail_api.py`（9 条：单条事件、逐步 from/to、note、seq 连续、事件数=流转数、篡改检测） |
| 4 | `alembic upgrade head` 与 `downgrade -1` 均成功 | `alembic/versions/0001_demo_tables.py` | `tests/test_alembic.py`（10 条：up、down、往返、head 版本、零漂移、列契约、CLI 子进程） |

其他已覆盖的工单要求：

| 要求 | 实现 | 用例 |
| --- | --- | --- |
| `PATCH` 仅 draft 与 needs_revision 可改 | `Transition.editable_fields` → `Machine.editable_fields()` → `services.patch_resource` | `test_patch_in_non_editable_state_is_422`、`test_patch_in_draft_is_ok` |
| 创建/修改按 JSON Schema 校验，不过则 422 | `schemas.py`（pydantic v2，`extra="forbid"`、金额 `strict int`、payload 形状） | `TestInvalidPayload422`（缺字段、类型错、浮点金额、未知字段、payload 未知键） |
| 非法流转 409、越权 403 | `fsm.py` 类型化结果 → 路由映射 | `TestIllegalTransitions409` / `TestPermissionGates403` |
| `needs_revision` 可重新 submitted；accepted→scheduled→released；draft/submitted 可 withdrawn | `SOP_PROPOSAL` 表 | 每条对应一个合法流转用例 |
| 列表过滤 `template_id/status/priority/site_id/page/page_size` | `routers/resources.py::list_` | `TestListing`（status、分页、越界页、非法分页 422）；`site_id` 见 `tests/test_isolation.py` |

### 1.2 本套件之外、本工单交付前仍需要补的

1. **`template_id` 与 `priority` 过滤参数**：当前通用列表支持 `status` / `site_id` /
   `page` / `page_size`；3148 还要求 `template_id`、`priority` 两个过滤条件。需要在
   `ResourceSpec` 上增加「可过滤字段」声明（约 20 行），或对该资源单独写列表接口。
2. **S6-SOPR-012 的完整 JSON Schema**：现在的 `payload` 只做了形状校验（允许键集合 +
   `problem` 类型）。真实 Schema 到位后替换 `schemas.SopProposalCreate.payload` 的
   validator 即可，错误信封不用改（仍是 422 + `details.errors`）。
3. **「提交人可创建/修改/撤回**自己的**提案」**：当前角色闸门只看角色，未比较
   `row.submitter_id == principal.actor_id`。需要加一条两句的守卫
   （`Prerequisite`/`Forbidden`），并补 3 条用例（他人撤回 → 403）。
4. **SOP 负责人按模板判定**：「只有**该模板**的 SOP 负责人」→ 现在只校验角色
   `sop_owner`，未校验"该模板"。需要 IAM 提供「某人是否某模板负责人」的查询，
   接入 `app/deps.py`。
5. **OpenAPI 文档的正式产出**：`/openapi.json` 已自动可用（8 条路径），但工单交付物
   要求「OpenAPI 文档」，需导出为文件并附在 PR 中。
6. **真实 IAM 接入**：`app/deps.get_principal` 目前是接口桩（信任请求头）。

---

## 2. 工单 2563（S6-POD-004）· 节目发布状态机、流转日志与定时发布

### 2.1 验收标准 → 文件 → 用例

| # | 验收标准（原文） | 实现位置 | 证据 |
| --- | --- | --- | --- |
| 1 | Mermaid 状态图中的每条合法边各有一个测试用例且全部通过 | `machines.py::PODCAST_EPISODE`（12 条）；README 第 5 节由 `scripts/gen_readme.py` 从同一张表生成 Mermaid | `tests/test_transitions_legal.py::TestPodcastEpisodeLegalTransitions`（12 条，逐一覆盖全部 12 条边，含两个内部专用边） |
| 2 | 非法流转（如 draft 直接 publish）返回 409，响应体含 `current_status` | `fsm.IllegalTransition.allowed_actions` + 路由把 `current_status` 放进 `details` | `test_podcast_draft_publish_is_409`（显式断言 `details.current_status == "draft"`）、`test_409_body_carries_current_status_and_allowed_actions` |
| 3 | 两个定时任务实例并发运行，同一节目只发布一次、只写一条日志（有测试） | **部分**：`fsm` 的 `internal_only` + `scheduled_publish` 边；幂等键 + 唯一索引 `(episode_id, idempotency_key)`；PG 上 `SELECT ... FOR UPDATE` | `tests/test_idempotency.py`（重放不写第二条、10 次重试仍 1 条）；**真正的双实例并发测试未做**，见 2.2 第 1 条 |
| 4 | 闸门桩返回不通过时 publish 返回 422，响应体列出原因 | `machines.check_publish_gate_stub` + `_gate_passed` 守卫 → `Prerequisite(code="POD_PUBLISH_GATE_FAILED", http_status=422, reasons=[...])` | `TestPublishGate::test_publish_without_audio_is_422_with_reasons`（断言 `details.reasons == ["音频尚未上传"]`）、`test_gate_failure_keeps_status_and_writes_no_event` |

其他已覆盖的工单要求：

| 要求 | 实现 | 用例 |
| --- | --- | --- |
| 请求体 `{action, comment, scheduled_at?}` | `schemas.TransitionRequest`（`note`/`reason` 互为别名，落库列名按工单为 `comment`） | `test_podcast_transitions_table_is_written`（断言 `comment` 列） |
| 嘉宾确认两个动作只能内部触发，接口拒绝外部调用 | `Transition.internal_only=True` → `Forbidden`(403) | `test_podcast_guest_action_is_403_over_http`（两个动作都测） |
| 非法流转带 `current_status` | 同上 | 同上 |
| `schedule` 需未来时间 | `machines.validate_scheduled_at` → 422 | `test_podcast_schedule_with_past_time_is_422` |
| `episode_transitions` 表（from/to/action/actor_id/comment/created_at） | `app/models.py::PodcastEpisodeTransition` + 迁移 | `test_podcast_transitions_table_is_written`、`tests/test_alembic.py` |
| publish/republish/定时发布前调用 `check_publish_gate` | `_gate_passed` 守卫挂在 3 条边上 | `TestPublishGate` + 3 条合法流转用例 |

### 2.2 本套件之外、本工单交付前仍需要补的

1. **双实例并发发布的真实测试（最重要的缺口）**：需要两个进程/线程同时触发
   `scheduled_publish`，并断言只发布一次、只写一条日志。**PostgreSQL 上**可用
   `SELECT ... FOR UPDATE` + 唯一索引验证；**SQLite 无法验证行锁语义**（`FOR UPDATE`
   被忽略），所以这条只能在 PG 环境补。建议用 `pytest-xdist` 或
   `concurrent.futures.ThreadPoolExecutor` + 两个 DB 连接写。
2. **每分钟扫描的定时发布任务本体**：本套件提供的是
   `apply_transition(..., internal=True)` 这个**可被任务调用的入口**和状态机边，
   没有实现调度器（APScheduler/Celery/系统 cron 均可，取决于项目选型）。
3. **`production_stage` 变化的 `action=stage_change` 日志**：状态机支持
   `stage_change` 作为允许的 no-op 动作（`audit.NOOP_ACTIONS`），但**没有**把
   `PATCH production_stage` 自动转成一条日志。需要挂一个 SQLAlchemy `after_update`
   事件或服务层钩子，并补用例。
4. **真实 `check_publish_gate`**：现在是桩（缺 `audio_url` 或嘉宾未确认即不通过）。
   真实闸门返回 `{passed, reasons}` 即可直接替换，守卫与 422 信封不用改。
5. **嘉宾确认任务**：本套件只提供了内部调用路径（`internal=True`），嘉宾端的
   确认/改稿动作与鉴权属另一工单。
6. **Mermaid 状态图作为交付物文件**：目前渲染在 README 里（由代码生成）。若验收方
   要求单独的 `.mmd`/图文件，`scripts/gen_readme.py::mermaid_state()` 可直接复用。

---

## 3. 工单 2825（S2-CRM-024）· 回款计划合计校验、状态派生与开票流转

### 3.1 验收标准 → 文件 → 用例

| # | 验收标准（原文） | 实现位置 | 证据 |
| --- | --- | --- | --- |
| 1 | `derive_payment_status` 有 ≥12 条参数化用例覆盖宽限期边界（到期当天、第 7 天、第 8 天）与部分回款，全部通过 | `machines.py::derive_payment_status`（纯函数，规则顺序与工单原文一致） | `tests/test_payment_status.py`：**17 条**参数化用例（到期当天 / `due_plus_6` / **第 7 天** / **第 8 天** / 部分回款 3 条 / 1 分回款 / 已结清 3 条 / written_off 粘性等） |
| 2 | 期次合计与合同金额相差 1 分时批量建期次返回 422，`details.diff_fen=1`（测试断言） | **算术与信封已给**：`money.sum_cents` / `money.sub` / `money.allocate`；422 信封在 `app/errors.py` | `tests/test_payment_status.py::test_one_cent_mismatch_is_detectable_with_diff_fen`（断言 `diff_fen == 1`）、`test_allocating_contract_across_periods_sums_exactly`；**批量建期次接口本身未实现**，见 3.2 第 1 条 |
| 3 | 对 pending 期次核销返回 409；对 overdue 期次核销后状态为 `written_off` | `machines.py::PAYMENT_PLAN_STATUS`（`write_off` 仅 `overdue` 可出边）；`POST /api/payment-plans/{id}/write-off` | `test_write_off_pending_plan_is_409`、`test_write_off_overdue_plan_becomes_written_off`（断言 `to_status == "written_off"` 且回读行状态一致） |
| 4 | 开票合法与非法流转用例通过；`issue` 时 `invoice_no` 为 10 位数字返回 422 | `machines.py::PAYMENT_PLAN_INVOICE` + `validate_invoice_issue`（8 或 20 位数字、日期不晚于今天） | `TestPaymentPlanInvoiceLegalTransitions`（4 条合法边 + 20 位数字）；`test_issue_with_wrong_invoice_no_is_422`（**10 位**、7 位、9 位、字母 4 条全都 422）、`test_issue_with_future_invoice_date_is_422` |

其他已覆盖的工单要求：

| 要求 | 实现 | 用例 |
| --- | --- | --- |
| 每次到账登记 / 修改 due_date 后立即重算状态 | `services._rederive_payment_status`（走机器 `rederive` 派生边，并按需写审计） | `test_patch_received_fully_marks_paid`、`test_patch_due_date_moves_status_back_to_pending`、`test_created_plan_status_is_derived` |
| 宽限天数来自 `CRM_PAYMENT_GRACE_DAYS`（默认 7） | `app/resources.grace_days_from_env` | `test_grace_days_env_var_is_honoured`（含非法值回退） |
| 金额一律整数分、不得出现浮点 | `money.py` + schema `strict int` + `assert_no_float` | `tests/test_money.py`（67 条）、`test_create_float_amount_is_422`、`test_amounts_survive_as_integers` |
| `written_off` 保持不变 | `derive_payment_status` 第一条规则 | `test_written_off_is_sticky_even_when_settled`、`test_derive_payment_status_cases[written_off_sticky]` |
| 开票 `red_reversed` 可再次 apply | `PAYMENT_PLAN_INVOICE` 表 | `test_red_reversed_apply_applied_again` |

> **设计说明（重要）**：2825 在**同一行上跑两台状态机**（回款状态、开票状态）。
> 因此审计也分两张表：`crm_payment_plan_invoice_event`（开票）与
> `crm_payment_plan_status_event`（回款派生/核销）。若合并成一张，两个机器的 `seq`
> 会交错，`verify_chain` 的重放将无法判定某行 `status` 的历史是否自洽。

### 3.2 本套件之外、本工单交付前仍需要补的

1. **批量建期次接口（合计校验的主体）**：需要 `POST /api/crm/payment-plans/batch`，
   在事务内：期次号从 1 连续 → `due_date` 随期次号不递减 → 落在合同
   `start_date-30` 至 `end_date+90` 之间 → 合计等于 `contract_amount_fen`。
   **本套件已提供**：`money.allocate()`（分文不差地拆分）、`money.sub()` 算
   `diff_fen`、422 信封。缺的是这三条几何规则与合同表。
2. **`CRM_PAYMENT_SUM_MISMATCH` 的 `details` 三件套**：`contract_amount_fen` /
   `plan_total_fen` / `diff_fen` 的取值与整数性已有测试固化；但返回该错误的**接口**
   未实现（同上）。
3. **修改应收金额、删除期次时的合计校验**：`PATCH` 已能改 `amount_due_fen` 并即时
   重算状态，但**没有**在修改时校验「所有未删除期次之和 == 合同金额」。
4. **`crm.payment.write_off` 权限码**：当前用角色 `finance` 表达。若项目里是权限码
   体系，需把 `required_roles` 换成权限码映射（`fsm` 只认「角色集合」这一抽象，
   接入时在 `app/deps.py` 把权限码展开成角色即可）。
5. **日终批量刷新任务**：工单说「日终批量刷新由另一单调用同一函数」。函数已就绪
   （`derive_payment_status` + `_rederive_payment_status`），任务本体属另一单。
6. **合同表与 `start_date`/`end_date`**：本套件只有 `crm_payment_plan` 演示表与
   `contract_amount_fen` 冗余列，没有合同实体。
7. **`red_reverse` 的红冲业务字段**（红冲原因、红票号）未建模，只记录审计动作。

---

## 4. 工单 3057（S6-SOPR-003）· SOP 步骤级超时率与耗时分位数

### 4.1 验收标准 → 文件 → 用例

| # | 验收标准（原文） | 实现位置 | 证据 |
| --- | --- | --- | --- |
| 1 | pytest 通过，5 类用例各至少 1 个，断言值与手算一致 | `tests/test_sla_snapshot.py`（口径参考实现：`is_overdue` / `duration_minutes` / `is_anomalous` / `month_of` / `percentile_cont`） | `test_pause_deduction`（+ 越界裁剪）、`test_cross_month_attribution_uses_started_at`、`test_step_without_due_at_is_never_overdue`、`test_anomalous_durations_excluded_from_quantiles`、`test_as_of_backfill_changes_overdue_count` |
| 2 | 同一批虚构数据用两个不同 as_of 刷新，`overdue_runs` 按预期变化（测试中断言） | 同上 `is_overdue(..., as_of=...)` | `test_as_of_backfill_changes_overdue_count`（`as_of=day4` → 1，`as_of=day10` → 2） |
| 3 | 异常耗时记录不影响 p50/p90，`anomaly_count` 数值正确 | 同上 `is_anomalous` + `percentile_cont` | `test_anomalous_durations_excluded_from_quantiles`（负数与 >30 天被剔除，`anomaly_count == 2`） |

附加交付：`machines.py::SLA_SNAPSHOT` + 表 `sop_sla_snapshot`，让每次刷新（含
`as_of` 回溯刷新）都留下可审计的生命周期记录：
`stale → refreshing → fresh / refresh_failed`（失败可重试）。用例见
`TestSlaSnapshotMachine`（4 条，含"逐条走完全部合法边"）。

### 4.2 本套件之外、本工单交付前仍需要补的（这台差得最多，务必看清）

1. **物化视图 `mv_sop_step_sla` 本体未实现**：列（`org_id, site_id, template_id,
   version_no, step_key, month, step_runs, overdue_runs, overdue_rate, p50_minutes,
   p90_minutes, max_minutes, anomaly_count`）、`percentile_cont`、
   `CREATE MATERIALIZED VIEW` 全部属 PostgreSQL 专有；**SQLite 不支持物化视图，也不支持
   `percentile_cont`**，本环境无法真实验证——本套件只给了同口径的 Python 参考实现
   （可与 PG 结果逐值对拍），没有伪造一个"能跑"的假视图。
2. **刷新函数 `refresh_mv_sop_step_sla(as_of)`** 未实现（需 `REFRESH MATERIALIZED
   VIEW`/`CONCURRENTLY` + 唯一索引前提）。
3. **真实表结构映射**：步骤表、暂停记录（`paused_at`/`resumed_at`）在本环境不存在，
   README 要求的「暂停记录与实际表结构的映射」需在项目内写。
4. **跨月归属、宽限/超时口径的 SQL 落地**：参考实现已定义清楚（按 `started_at`
   归月、`finished_at > due_at` 严格大于、无 `due_at` 不进超时分母），需翻译成 SQL
   并在 PG 16 上用同一批虚构数据对拍。

> 本工单与本套件的关系是「**共享交付契约（迁移 + 口径 + 测试）**」，而不是
> 「本套件就是 3057 的交付物」。请勿把它当作 3057 已完成。

---

## 5. 全项目层面的已知限制（诚实清单）

| # | 限制 | 影响 | 建议 |
| --- | --- | --- | --- |
| 1 | **测试只跑 SQLite**，生产是 PostgreSQL 16 | 行锁并发、`jsonb` 索引、`uuid` 原生类型、物化视图均未在 PG 上验证 | 交付前在 PG 16 上跑一遍同一套 `pytest`（把 `STATEMACHINE_DATABASE_URL` 指向 PG 即可，需把测试库的建表方式改成迁移，已如此设计） |
| 2 | **SQLite 上 `SELECT ... FOR UPDATE` 被忽略** | 「同节目只发布一次」的严格互斥只在 PG 成立 | 见 2.2 第 1 条 |
| 3 | 身份是**接口桩**（信任 `X-Actor-Id` 等头） | 无鉴权 | 替换 `app/deps.get_principal` |
| 4 | 结构校验先于角色校验 | 结构非法的请求，未授权用户也会拿到 422 | 已在 README §6.1 与用例 `test_403_wins_over_semantic_payload_failure` 中如实说明；如需严格「403 先于一切」，应在路由入口先做角色预检 |
| 5 | FSM 的 `attempt()` 要求成功路径必须传 `actor_id` | 遗漏时报 `TypeError`（编程错误，不是请求错误） | 有意为之：无归属的流转不可接受 |
| 6 | 只带了 1 条 Alembic 迁移 | 后续加字段需自己写第 2 条 | `alembic revision --autogenerate` 已可用（`alembic check` 目前零漂移） |

---

## 6. 实测记录（本机真实运行，非声称）

**环境**：Windows，Python 3.13.15（`E:\ClawHunt_Workspace\Environments\venv-clawhunt`），
fastapi 0.167.0 / SQLAlchemy 2.1.10 / alembic 1.20.1 / pydantic 2.14.4 / pytest 9.2.0。

```text
$ python -m pytest -q
328 passed, 1 warning in 22.11s
（唯一的 warning 来自 starlette 自身的 httpx 弃用提示，非本套件代码）

$ python -m doctest fsm.py money.py audit.py machines.py
（无输出 = 全部通过）

$ python -m alembic upgrade head      -> Running upgrade  -> 0001_demo_tables
$ python -m alembic downgrade -1      -> Running downgrade 0001_demo_tables -> 
$ python -m alembic check             -> No new upgrade operations detected.
$ STATEMACHINE_DATABASE_URL=postgresql+psycopg://... python -m alembic upgrade head --sql
                                      -> 生成 UUID / JSONB 的原生 PostgreSQL DDL（离线，不连库）

$ python -m uvicorn app.main:app --port 8731   (真实启动)
GET  /api/health                      -> 200 {"status":"ok","dialect":"sqlite"}
GET  /api/machines/podcast_episode    -> 200（12 条流转）
GET  /openapi.json                    -> 8 条路径
POST /api/sop-proposals               -> 201 draft
POST .../transitions submit           -> 200 draft->submitted
POST .../transitions start_review     -> 200 submitted->in_review
POST .../transitions accept           -> 200 in_review->accepted
POST .../transitions schedule         -> 200 accepted->scheduled
POST .../transitions release          -> 200 scheduled->released
GET  .../events                       -> 200 共 5 条，action 顺序正确
POST .../transitions（已终态再 accept） -> 409 FSM_ILLEGAL_TRANSITION
POST /api/sop-proposals（空标题）       -> 422 SCHEMA_VALIDATION_ERROR
```

> 上述 409/403/422 的**逐条断言**在 `tests/test_transitions_illegal.py`（41 条）与
> `tests/test_transitions_legal.py`（32 条）中，不依赖手工 curl。

---

## 7. 一句话结论

- **可直接复用**：状态机内核、审计链、幂等、权限闸门、整数分、多租户隔离、迁移框架
  ——已被 328 条用例覆盖，且 FastAPI 应用真实可跑。
- **不可当作已完成**：2825 的批量建期次接口与合计校验落地、2563 的双实例并发与定时
  任务、3148 的按模板负责人与 `template_id/priority` 过滤、3057 的物化视图本体
  （这几项在 PostgreSQL 16 上做，并需要项目内的真实表结构）。
