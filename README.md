# 会员空间平台 · 改进提案登记与评审状态流转接口（S6-SOPR-013）

本交付实现工单 **#3148（S6-SOPR-013）**：改进提案的**登记**与**评审状态流转**。

一句话概括：一张**声明式流转表**同时驱动了校验、HTTP 状态码（409/403/422）、
审计事件、可编辑字段白名单，以及下面这张状态图与流转表——改流转只改表，不改逻辑分支。

| 项 | 内容 |
| --- | --- |
| 后端 | Python 3.11+ / FastAPI / SQLAlchemy 2 / Alembic / Pydantic v2 |
| 生产数据库 | PostgreSQL 16（本仓库的类型装饰器按方言渲染 `JSONB` / `UUID`） |
| 测试数据库 | SQLite（本环境没有 PostgreSQL 服务；差异见 §7） |
| 资源 | `sop_improvement_proposal` / `sop_proposal_event` / `sop_template_owner` |
| 示例数据 | **全部虚构**，不含任何真实企业或个人数据 |

**交付仓库（公开，可直接浏览与复跑）**：<https://github.com/yang1346/clawhunt-3148-sop-proposal-fsm>

---

## 1. 状态机

### 1.1 状态图（Mermaid，可直接渲染）

```mermaid
stateDiagram-v2
    [*] --> draft
    draft --> submitted: submit（提交人）
    draft --> withdrawn: withdraw（提交人）
    submitted --> in_review: start_review（该模板 SOP 负责人）
    submitted --> withdrawn: withdraw（提交人）
    in_review --> accepted: accept（该模板 SOP 负责人）
    in_review --> rejected: reject（该模板 SOP 负责人）
    in_review --> needs_revision: needs_revision（该模板 SOP 负责人）
    needs_revision --> submitted: resubmit（提交人）
    accepted --> scheduled: schedule（该模板 SOP 负责人，绑定目标版本号）
    scheduled --> released: release（该模板 SOP 负责人）
    rejected --> [*]
    released --> [*]
    withdrawn --> [*]
```

### 1.2 同一台状态机的纯文本形态（无 Mermaid 时看这张）

```text
                    ┌────────────────────────── withdraw ──┐
                    │                                      ▼
   [*] ──► draft ──submit──► submitted ──withdraw──► withdrawn  (终态)
            │                     │
            │                     └──start_review──► in_review
            │                                          │    │
            │                            accept ───────┘    │
            │                              ▼                │
            │                          accepted             │ reject
            │                              │                ▼
            │                     schedule │           rejected  (终态)
            │                     (绑定版本) ▼
            │                        scheduled ──release──► released (终态)
            │
            └── withdraw ──► withdrawn (终态)

   needs_revision ──resubmit──► submitted    ◄── needs_revision（in_review 退回）
```

### 1.3 流转表（10 条合法流转）

| # | 当前状态 | 动作 | 目标状态 | 谁能做 | 备注 |
| ---: | --- | --- | --- | --- | --- |
| 1 | `draft` | `submit` | `submitted` | 提交人本人 | |
| 2 | `draft` | `withdraw` | `withdrawn` | 提交人本人 | 终态 |
| 3 | `submitted` | `start_review` | `in_review` | 该模板 SOP 负责人 | |
| 4 | `submitted` | `withdraw` | `withdrawn` | 提交人本人 | 终态 |
| 5 | `in_review` | `accept` | `accepted` | 该模板 SOP 负责人 | 可带 `note` 记决策说明 |
| 6 | `in_review` | `reject` | `rejected` | 该模板 SOP 负责人 | 终态 |
| 7 | `in_review` | `needs_revision` | `needs_revision` | 该模板 SOP 负责人 | 退回修改 |
| 8 | `needs_revision` | `resubmit` | `submitted` | 提交人本人 | 改完重新提交 |
| 9 | `accepted` | `schedule` | `scheduled` | 该模板 SOP 负责人 | **必须带 `target_version_no`** |
| 10 | `scheduled` | `release` | `released` | 该模板 SOP 负责人 | 终态 |

「提交人」= `submitter_id == 调用人`；「该模板 SOP 负责人」= 持有 `sop_owner` 角色
**且**在 `sop_template_owner` 里是该 `template_id` 的负责人。两种情况都不满足 → **403**。

**可修改字段**：仅 `draft` 与 `needs_revision` 可 PATCH（`title` / `body` / `priority` /
`estimate_fen` / `template_id` / `payload`），其它状态修改 → **422**。

---

## 2. 接口

| 方法 | 路径 | 说明 | 主要状态码 |
| --- | --- | --- | --- |
| `POST` | `/api/sop-proposals` | 登记提案，初始状态 `draft` | `201` / `422` / `403` |
| `PATCH` | `/api/sop-proposals/{id}` | 修改（仅 `draft`、`needs_revision`） | `200` / `422` / `403` / `404` |
| `POST` | `/api/sop-proposals/{id}/transitions` | 流转，请求体 `{action, note}`（`schedule` 另需 `target_version_no`） | `200` / `409` / `403` / `422` / `404` |
| `GET` | `/api/sop-proposals` | 列表：`template_id` `status` `priority` `site_id` `page` `page_size` | `200` / `422` |
| `GET` | `/api/sop-proposals/{id}` | 详情 | `200` / `404` |
| `GET` | `/api/sop-proposals/{id}/events` | 审计轨迹（`sop_proposal_event`） | `200` / `404` |
| `GET` | `/api/health` | 健康检查（报告后端方言） | `200` |
| `GET` | `/api/machines/sop_improvement_proposal` | 状态机定义（JSON） | `200` |
| `GET` | `/docs`、`/openapi.json` | OpenAPI 文档 | `200` |

### 2.1 状态码约定

| 情形 | HTTP | `error.code` |
| --- | --- | --- |
| 流转成功 | `200` | — |
| 幂等重放（同键同体） | `200` + `replayed: true` | — |
| **非法流转**（当前状态不允许该动作） | **`409`** | `FSM_ILLEGAL_TRANSITION` |
| **越权**（非该模板 SOP 负责人 / 非提交人本人） | **`403`** | `FSM_FORBIDDEN` |
| **JSON Schema / 语义校验失败** | **`422`** | `SCHEMA_VALIDATION_ERROR` / `FSM_INVALID_PAYLOAD` |
| 不存在 / 跨租户 | `404` | `RESOURCE_NOT_FOUND` |
| 缺身份头 | `401` | `IAM_UNAUTHENTICATED` |
| 幂等键复用 | `409` | `IDEMPOTENCY_KEY_REUSED` |

**409 响应体带当前状态与可用动作**，前端可以直接渲染按钮：

```json
{"error": {"code": "FSM_ILLEGAL_TRANSITION",
           "message": "当前状态 'draft' 不允许执行动作 'accept'；可用动作：['submit', 'withdraw']",
           "details": {"current_status": "draft", "allowed_actions": ["submit", "withdraw"]}}}
```

**403 有两种，靠 `details` 里的字段区分**（状态码与 `code` 相同）：

```json
{"error": {"code": "FSM_FORBIDDEN", "message": "...",
           "details": {"required_roles": ["sop_owner"], "actor_roles": ["submitter"],
                       "current_status": "in_review"}}}          ← 角色闸门

{"error": {"code": "FSM_FORBIDDEN", "message": "...",
           "details": {"template_id": "cccc...", "template_owners": [],
                       "current_status": "submitted"}}}          ← 模板归属守卫
```

> **为什么越权判定先于非法流转判定**：工单要求「非 SOP 负责人执行 accept 返回 403」。
> 普通提交人在 `draft` / `submitted` 调 `accept`，若先判流转合法性会得到 409，
> 验收标准就无法满足。因此对受限动作（`start_review`/`accept`/`reject`/
> `needs_revision`/`schedule`/`release`）**先按角色拒绝**；有权限的人做非法流转仍是 409。

---

## 3. 如何运行

### 3.1 安装依赖

```bash
python -m pip install -r requirements.txt
```

`requirements.txt` 是随交付提供的文件；实测版本：
fastapi 0.167.0 / SQLAlchemy 2.1.10 / alembic 1.20.1 / pydantic 2.14.4 / httpx 0.29.0 / pytest 9.2.0。

### 3.2 迁移数据库

在 `solution/` 目录下执行（`alembic.ini` 与 `alembic/` 在那里）：

```text
cd solution
python -m alembic -c alembic.ini upgrade head
python -m alembic -c alembic.ini downgrade -1
```

> 不需要外部数据库时它们走本地 SQLite；连 PostgreSQL 时设置 `DATABASE_URL`（见 §4）。
> 这两条命令也可以在仓库根目录用 `alembic -c solution/alembic.ini` + 设
> `-x` 或环境变量指定脚本目录的方式来跑；上面是从 `solution/` 出发的最短路径。

### 3.3 启动 API

在 `solution/` 目录下（**长期运行**，请在前台终端里手动执行，不要放进自动化流程）：

```text
cd solution
python -m uvicorn app.main:app --reload --port 8000
```

文档：<http://127.0.0.1:8000/docs> · 健康检查：`GET /api/health`

### 3.4 运行测试

在**交付根目录**（本 README 所在目录）执行：

```bash
python -m pytest -q tests
```

- `tests/` —— **验收标准**证据（4 个文件对应 4 条标准，104 个用例）

套件自身的单元测试（249 个用例）在 `solution/tests/`，**只存在于项目源目录**
（`Projects/3148/solution/tests/`），随交付树不重复携带；在项目根目录下这样跑：

```text
cd solution
python -m pytest -q tests
```

测试**不需要**网络、PostgreSQL 或 Redis：每个用例在临时目录建一个独立 SQLite 文件，
并跑**真实 Alembic 迁移**建表（因此接口测试同时验证了迁移）。

---

## 4. 环境变量

密钥只从环境变量读取，仓库里没有任何密钥。

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `DATABASE_URL` | 未设置 | 生产库，例：`postgresql+psycopg://user:pass@host:5432/db` |
| `SOP_PROPOSAL_DATABASE_URL` | 未设置 | 本单专用覆盖（优先于 `DATABASE_URL`；测试用它指向临时 SQLite） |
| `SQL_ECHO` | 未设置 | 设为 `1` 打印 SQL，便于排查 |
| `PYTHONIOENCODING` | — | Windows 上建议设 `utf-8`，避免中文输出乱码 |

`alembic.ini` 里的 `sqlalchemy.url` 只是占位符，`alembic/env.py` 运行时会用环境变量覆盖。

### 4.1 身份头（S2-IAM 接口桩）

```text
X-Actor-Id: 调用人 id（必填）
X-Org-Id:   组织 id（必填，租户隔离）
X-Site-Id:  站点范围（可选；设置后只可见该站点数据）
X-Roles:    逗号分隔角色，如 sop_owner,submitter,admin
```

> **对接点**：`app/deps.py::get_principal` 目前信任请求头。接入真实 S2-IAM 时替换它
> （校验 JWT、把 claims 映射成 `Principal`），保持 `Principal` 结构与 `scope` 语义即可，
> 路由与状态机都不用改。

---

## 5. 数据模型

### 5.1 `sop_improvement_proposal`（提案主表）

| 列 | 类型 | 说明 |
| --- | --- | --- |
| `id` | UUID | 主键 |
| `org_id` / `site_id` | varchar(36) | 租户 / 站点（来自身份头，绝不来自请求体） |
| `status` | varchar(32) | 状态（由状态机驱动） |
| `template_id` | varchar(36) | 所属 SOP 模板 |
| `title` / `body` | varchar(200) / text | 标题 / 正文 |
| `priority` | varchar(16) | `low` / `medium` / `high` / `urgent` |
| `estimate_fen` | bigint | 预计收益，**单位：分（整数）** |
| `submitter_id` | varchar(64) | 提交人 |
| `reviewer_id` | varchar(64) | 评审人（负责人动作时写入） |
| `decision_note` | text | 评审意见（`accept`/`reject`/`needs_revision` 的 `note`） |
| `target_version_no` | integer | `schedule` 绑定的目标版本号 |
| `payload` | jsonb | S6-SOPR-012 的 JSON Schema 子文档 |
| `created_at` / `created_by` / `updated_at` / `deleted_at` | — | 统一技术约定 |

### 5.2 `sop_proposal_event`（审计表）

| 列 | 说明 |
| --- | --- |
| `proposal_id` | 所属提案（外键，级联删除） |
| `seq` | 该提案内连续序号，唯一约束 `(proposal_id, seq)` |
| `from_status` / `to_status` | 本次流转的旧 / 新状态 |
| `action` | 动作名 |
| `actor_id` | 执行人 |
| `note` | 备注 |
| `created_at` | 时间（UTC） |
| `idempotency_key` / `request_fingerprint` | 幂等键与请求指纹 |

**不变量**：每次**成功**流转恰好插入一条；失败（409/403/422/404）与幂等重放**不插入**。

### 5.3 `sop_template_owner`（S3-SOP 接口桩：模板 → 负责人）

| 列 | 说明 |
| --- | --- |
| `org_id` / `site_id` | 租户 / 站点 |
| `template_id` | 模板 id（`*` 表示组织级兜底负责人） |
| `actor_id` | 负责人 |
| `role` | `sop_owner` / `admin` |

> **对接点**：真实系统里「谁负责哪个模板」由 S3-SOP 与 S2-IAM 提供。
> 接入时把 `app/resources.py::template_owner_index()` 换成一次远程查询即可，
> 返回值保持 `{template_id: {actor_id, ...}}` 的形状，守卫与路由都不用改。

---

## 6. 测试与验收标准的对应

| # | 验收标准（工单原文） | 测试文件 | 关键节点 |
| ---: | --- | --- | --- |
| 1 | 每条合法流转各有一条测试通过，另有至少 5 条非法流转返回 409 | `tests/test_criteria_01.py` | `test_c01_api_contract_state_transition` |
| 2 | 非 SOP 负责人执行 accept 返回 403（有测试） | `tests/test_criteria_02.py` | `test_c02_api_contract` |
| 3 | 每次流转后 `sop_proposal_event` 新增一条记录，from/to 正确 | `tests/test_criteria_03.py` | `test_c03_state_transition` |
| 4 | `alembic upgrade head` 与 `downgrade -1` 均成功 | `tests/test_criteria_04.py` | `test_c04` |

非法流转覆盖 **14 组**（工单要求 ≥5），每组都断言 409 + `current_status` +
`allowed_actions` + **不写审计行** + **状态不变**。

---

## 7. SQLite 与 PostgreSQL 的差异（如实说明）

本仓库的测试跑在 **SQLite** 上，生产目标是 **PostgreSQL 16**。两者的差异我们都处理了，
但**没有**在真实 PostgreSQL 上跑过集成测试（本环境没有 PG 服务），这点必须说清楚：

| 差异 | SQLite 行为 | PostgreSQL 行为 | 我们的处理 |
| --- | --- | --- | --- |
| `UUID` 类型 | 存 `VARCHAR(36)` | 原生 `UUID` | `app/types.py::UUIDType` 按方言渲染；**不用** `sa.Uuid(native_uuid=False)`（它两边都渲染成 `CHAR(32)`，会截断 36 位 UUID，SQLite 不校验长度所以测试发现不了） |
| `JSONB` | 只有 `JSON` | 有 `JSONB`（可索引、键去重） | `app/types.py::JSONBDoc` 按方言渲染；已用离线 DDL 验证 PG 下确实发出 `JSONB` |
| `SELECT ... FOR UPDATE` | **被忽略**（无行锁） | 真实行锁 | `app/services.py` 只在非 SQLite 后端发出；SQLite 上靠全局写串行 + `UNIQUE(proposal_id, seq)` 兜底 |
| 时区 | `DateTime` 丢偏移 | `timestamptz` 保留 | `app/models.py::as_utc` 读回时补 UTC；接口输出的时间在两个后端上一致（`+00:00`） |
| `BIGINT` 范围 | 不校验 | 校验 | Python 侧先用 `money.require_cents` 保证整数 |
| `ALTER TABLE` | 支持有限 | 完整 | `alembic/env.py` 在 SQLite 上开 `render_as_batch` |

**并发方面**：本交付**没有**做双实例并发测试。PostgreSQL 上「两个请求同时 accept 同一条提案」
由 `SELECT ... FOR UPDATE` 串行化，后到者会读到新状态并得到 409；SQLite 上这条路径
无法真实验证（没有行锁），需要接 PG 后用两个进程各持一个连接补测。这属于**未验证项**，
不作为「已验证」声明。

**迁移方面**：`alembic upgrade head` / `downgrade -1` 在 SQLite 上通过进程内命令 API 与
真实 CLI 子进程两种方式验证；PG 上只验证到**离线 DDL**（`alembic upgrade head --sql`
的 PostgreSQL 方言输出里有 `JSONB` / `UUID`），**没有**在真实 PG 实例上执行过。

---

## 8. 已知边界

- **不声称对接真实客户系统**：S2-IAM（身份/角色/数据范围）与 S3-SOP（模板负责人）都是
  接口桩，对接点见 §4.1 与 §5.3。
- **JSON Schema 只覆盖确定部分**：`payload` 按 S6-SOPR-012 校验允许键、类型、`problem` 必填；
  该 Schema 的完整原文由兄弟工单提供，到位后替换
  `app/schemas.py::validate_payload_document` 一个函数即可，422 信封不变。
- **`admin` 是组织级旁路而不是逐模板授权**：当前 `admin` 角色可代为执行提交人动作，
  并可通过 `sop_template_owner` 的 `template_id='*'` 行成为组织级兜底负责人。
  若要「管理员也必须逐模板授权」的严格模型，改 `gate_template_ownership` 的
  `owners["*"]` 展开逻辑即可。
- **未开放删除接口**：工单只要求 `POST` / `PATCH` / `POST .../transitions` /
  `GET` 列表，因此 `DELETE` 返回 405，避免绕过状态机的硬删除（表里保留 `deleted_at` 列）。
- **未做性能压测**：不给 QPS / 并发 / 时延数字。
- **全部数据虚构**：示例与测试中的模板 id、人员 id 均为字面常量，不含真实信息。
- 证据只使用文本 / JSON / 日志，**不使用任何图像类证据**。

## 测试与证据

- 测试源码随交付提供在 `tests/`（同一份也留在项目源目录 `Projects/3148/tests/`），已真实执行；每条验收标准对应的测试节点见第 4 节与 `PLAN.md` 第 5 节。
- 真实执行记录：项目 `evidence/RUNLOG.json`；逐条证据表：`evidence/CRITERIA_EVIDENCE.md`；质量门禁：`evidence/QUALITY_REPORT.md`。
- 交付树自校验：`SHA256SUMS` 列出交付树内每个文件的 SHA-256（`evidence/MANIFEST.md` 同源）。
