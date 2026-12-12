# 交付项目 — #3148 【S6-SOPR-013】会员空间平台 · 改进提案登记与评审状态流转接口

- 交付族：`statemachine_api`（状态机 / FastAPI 业务接口：流转校验 + 权限闸门 + 审计）
- 套件来源：`Reusable_Tools/task_kits/statemachine`（复制到 `solution/`，**未改动原件**）
- 状态：`assembled`（门禁通过，验收 4/4）

## 1. 交付内容

| 目录 / 文件 | 说明 |
| --- | --- |
| `solution/machines.py` | **状态机声明表**：10 条合法流转 + 两道守卫（模板负责人 / 提交人本人） |
| `solution/fsm.py` | 声明式状态机内核：`Transition` / `Machine` / 类型化结果 `Ok`、`IllegalTransition`(409)、`Forbidden`(403)、`InvalidPayload`(422) |
| `solution/audit.py` | 审计事件结构 + `verify_chain()`（能从初始状态重放当前状态，篡改即报错） |
| `solution/money.py` | 整数分金额工具（禁止浮点） |
| `solution/app/models.py` | 三张表的 ORM：`sop_improvement_proposal` / `sop_proposal_event` / `sop_template_owner` |
| `solution/app/resources.py` | 资源注册表：状态机 ↔ 表 ↔ 审计表 的粘合层 + S3-SOP 负责人查询桩 |
| `solution/app/services.py` | 事务边界：加锁 → 判定 → 落库 → 写审计；租户/站点隔离；列表过滤 |
| `solution/app/routers/sop_proposals.py` | FastAPI 路由（工单的四个接口 + events + OpenAPI） |
| `solution/app/schemas.py` | Pydantic v2 请求/响应模型（金额 strict int、`payload` JSON Schema 校验） |
| `solution/app/errors.py` | 统一错误信封（409/403/422/404/401） |
| `solution/alembic/` | 迁移 `0001_sop_proposal`（upgrade / downgrade） |
| `solution/tests/` | 套件单元测试（249 条） |
| `tests/test_criteria_01..04.py` | 四条验收标准的证据（65 条） |
| `deliverable/README.md` | **买家可见说明**：状态图、流转表、接口、运行方式、SQLite/PG 差异 |
| `HANDOFF.md` | 交接说明：请复核什么 + 唯一提交命令 |
| `evidence/` | RUNLOG / QUALITY_REPORT / CRITERIA_EVIDENCE / DELIVERY.json |

验收标准（买家逐条核对的就是这些）：

- **#1**（test_assertable）状态机的每条合法流转各有一条测试通过，另有至少 5 条非法流转返回 409
- **#2**（test_assertable）非 SOP 负责人执行 accept 返回 403（有测试）
- **#3**（unknown）每次流转后 `sop_proposal_event` 新增一条记录，`from_status` 与 `to_status` 正确
- **#4**（unknown）`alembic upgrade head` 与 `downgrade -1` 均成功

## 2. 如何运行与测试

在项目根目录 `Projects/3148` 下执行（`$PY` 为 Python 解释器，实测 3.13）：

```bash
PY=E:/ClawHunt_Workspace/Environments/venv-clawhunt/Scripts/python.exe
PYTHONPATH=.
PYTHONIOENCODING=utf-8
$PY -m pytest -q tests
$PY -m pytest -q solution/tests
```

- `tests/` —— 四条验收标准，**65 条通过**
- `solution/tests/` —— 套件单元测试，**249 条通过**
- 无需网络、无需 PostgreSQL、无需 API key；每个用例用临时 SQLite 文件并跑真实 Alembic 迁移

每条验收标准对应的测试名见 `PLAN.md` 第 5 节；`evidence/CRITERIA_EVIDENCE.md`
给出「验收标准编号 → 测试节点 → 运行记录条目」的可复核对应关系。

## 3. 已知边界（如实）

- **未在真实 PostgreSQL 上做过集成测试**：本环境没有 PG 服务。测试跑在 SQLite；
  PG 只验证到**离线 DDL**（方言输出含 `JSONB` / `UUID`）。差异清单见
  `deliverable/README.md` §7。
- **并发未验证**：`SELECT ... FOR UPDATE` 只在 PG 上发出，SQLite 无法验证行锁语义；
  双实例并发 accept 需要接 PG 后补测。
- **`admin` 是组织级旁路**：管理员可代执行提交人动作，并可通过
  `sop_template_owner.template_id='*'` 成为组织级兜底负责人；若要求「管理员也必须逐模板
  授权」，改归属展开逻辑即可（`deliverable/README.md` §8）。
- **S2-IAM / S3-SOP 均为接口桩**：身份从请求头读取，「模板负责人」来自本单的最小表；
  对接点写在 `deliverable/README.md` §4.1 与 §5.3。
- **JSON Schema 只覆盖确定部分**：`payload` 校验允许键 / 类型 / `problem` 必填；
  完整 Schema 到位后替换 `validate_payload_document` 一个函数。
- **未开放删除接口**：工单没要求，`DELETE` 返回 405。
- 样例数据全部为**虚构数据**；不含客户名称、真实个人信息或企业信息。
- 证据只使用文本 / JSON / 日志，**不使用任何图像类证据**。
- 未跑过的测试不会出现在证据表里；没有真实证据的验收标准一律标记 `MISSING` 并阻塞交付。
- 生产环境性能指标（QPS / 并发 / 端到端时延）不在本单交付范围，未做压测。
