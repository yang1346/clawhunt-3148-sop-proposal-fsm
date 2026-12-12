{
  "schema_version": 1,
  "problem_id": 3148,
  "title": "【S6-SOPR-013】会员空间平台 · 改进提案登记与评审状态流转接口",
  "summary": "实现改进提案的登记与评审流转。表 sop_improvement_proposal（字段按 S6-SOPR-012 的 JSON Schema，另含 status、reviewer_id、decision_note、target_version_no）与审计表 sop_proposal_event（proposal_id、from_status、to_status、action、actor_id、note、created_at）。状态：draft → submitted → in_review → accepted / rejected / needs_revision；needs_revision 可重新 submitted；accepted → scheduled（绑定目标版本号）→ released（目标版本发布后置位）；draft 与 submitted 状态可由提交人 withd",
  "created_at": "2026-12-11T21:54:15Z",
  "phase": "planned",
  "family": "statemachine_api",
  "family_label_zh": "状态机 / FastAPI 业务接口（流转校验 + 状态派生）",
  "family_confidence": 0.96,
  "family_scores": {
    "cleaning_rules": 0.45,
    "mapper_reconcile": 0.0,
    "statemachine_api": 49.72,
    "generic_python": 2.12
  },
  "family_signals": [
    "[title] 状态机/生命周期 ×3 (+3.6)",
    "[scope] 流转 ×9 (+12.7)",
    "[scope] HTTP 状态码断言 ×5 (+7.9)",
    "[scope] 接口 method+路径 ×4 (+9.0)",
    "[scope] 允许目标列表/非法流转 ×7 (+10.9)",
    "[body] Alembic 迁移 ×3 (+0.9)",
    "[body] FastAPI 路由 ×1 (+0.1)",
    "+ +状态+流转 (+2.5)",
    "+ +接口+状态码 (+2.0)"
  ],
  "kit": "Reusable_Tools/task_kits/statemachine",
  "kit_available": true,
  "kit_note": "",
  "deadline": {
    "hard_deadline": "2026-12-14T21:54:15Z",
    "internal_deadline": "2026-12-13T21:54:15Z",
    "remaining_hours": 72.0,
    "band": "ok",
    "window_hours": 72.0,
    "window_estimated": true,
    "deadline_source": "assumed award at now + 72h",
    "awarded_at": null,
    "slack_after_internal_hours": 24.0,
    "min_hours_to_start": 18.0
  },
  "timeline": [
    {
      "phase": 0,
      "label": "计划与脚手架（intake + scaffold）",
      "after_hours": 0.0,
      "todo": "生成 PLAN.md、复制套件、建立可运行的空测试骨架",
      "at_utc": "2026-12-11T21:54:15Z"
    },
    {
      "phase": 1,
      "label": "核心实现 + 第一条验收标准",
      "after_hours": 8.0,
      "todo": "实现主导功能，先让验收标准 #1 有真实测试通过",
      "at_utc": "2026-12-12T05:54:15Z"
    },
    {
      "phase": 2,
      "label": "覆盖全部验收标准",
      "after_hours": 20.0,
      "todo": "逐条补测试；每条的规定阈值（条数 / 性能 / 边界）都要实测",
      "at_utc": "2026-12-12T17:54:15Z"
    },
    {
      "phase": 3,
      "label": "冻结功能（feature freeze）",
      "after_hours": 32.0,
      "todo": "不再加功能，只修 bug；README 与对照表同步",
      "at_utc": "2026-12-13T05:54:15Z"
    },
    {
      "phase": 4,
      "label": "证据固化（assemble）",
      "after_hours": 40.0,
      "todo": "跑 assemble：RUNLOG + 质量门禁 + DELIVERY.json，缺证据的条目必须补齐",
      "at_utc": "2026-12-13T13:54:15Z"
    },
    {
      "phase": 5,
      "label": "**内部硬截止**（internal deadline）",
      "after_hours": 48.0,
      "todo": "此时间点之后只允许人工复核与提交，不允许再改代码",
      "at_utc": "2026-12-13T21:54:15Z"
    },
    {
      "phase": 6,
      "label": "人工复核 + 提交",
      "after_hours": 56.0,
      "todo": "人工阅读 DELIVERY.json 与 QUALITY_REPORT.md，执行 SUBMIT_COMMAND.txt 中的命令",
      "at_utc": "2026-12-14T05:54:15Z"
    },
    {
      "phase": 7,
      "label": "平台硬截止（hand-in window）",
      "after_hours": 72.0,
      "todo": "超时 = 本单失败 + 整账号暂停 30 天；必须在此之前提交",
      "at_utc": "2026-12-14T21:54:15Z"
    }
  ],
  "internal_deadline": "2026-12-13T21:54:15Z",
  "hard_deadline": "2026-12-14T21:54:15Z",
  "criteria": [
    {
      "n": 1,
      "text": "状态机的每条合法流转各有一条测试通过，另有至少 5 条非法流转返回 409",
      "kind": "test_assertable"
    },
    {
      "n": 2,
      "text": "非 SOP 负责人执行 accept 返回 403（有测试）",
      "kind": "test_assertable"
    },
    {
      "n": 3,
      "text": "每次流转后 sop_proposal_event 新增一条记录，from_status 与 to_status 正确",
      "kind": "unknown"
    },
    {
      "n": 4,
      "text": "alembic upgrade head 与 downgrade -1 均成功",
      "kind": "unknown"
    }
  ],
  "tests": [
    {
      "n": 1,
      "kind": "test_assertable",
      "text": "状态机的每条合法流转各有一条测试通过，另有至少 5 条非法流转返回 409",
      "suggested_test": "tests/test_criteria_01.py::test_c01_api_contract_state_transition",
      "status": "planned"
    },
    {
      "n": 2,
      "kind": "test_assertable",
      "text": "非 SOP 负责人执行 accept 返回 403（有测试）",
      "suggested_test": "tests/test_criteria_02.py::test_c02_api_contract",
      "status": "planned"
    },
    {
      "n": 3,
      "kind": "unknown",
      "text": "每次流转后 sop_proposal_event 新增一条记录，from_status 与 to_status 正确",
      "suggested_test": "tests/test_criteria_03.py::test_c03_state_transition",
      "status": "planned"
    },
    {
      "n": 4,
      "kind": "unknown",
      "text": "alembic upgrade head 与 downgrade -1 均成功",
      "suggested_test": "tests/test_criteria_04.py::test_c04",
      "status": "planned"
    }
  ],
  "deliverable_files": [
    "deliverable/README.md",
    "deliverable/SHA256SUMS",
    "solution/app/<domain>/service.py     # 业务规则（纯函数优先）",
    "solution/app/routers/<domain>.py     # FastAPI 路由（状态码 / 错误码）",
    "solution/app/schemas.py             # Pydantic 模型",
    "solution/app/statemachine.py        # 状态机与允许流转表",
    "tests/test_<domain>.py",
    "evidence/RUNLOG.json                 # assemble 阶段真实执行记录（自动生成）",
    "evidence/QUALITY_REPORT.json         # 质量门禁报告（自动生成）",
    "evidence/CRITERIA_EVIDENCE.md        # 验收标准 → 证据表（自动生成）",
    "evidence/DELIVERY.json               # 平台提交载荷（自动生成，不自动提交）",
    "evidence/SUBMIT_COMMAND.txt          # 人工提交命令（自动生成，不自动执行）"
  ],
  "confidentiality_clause": "【数据与保密】只用虚构的测试数据，不得使用任何真实个人信息或企业信息；交付物中不出现客户名称；本单信息仅用于完成本单。",
  "not_claimed": [
    "- **不声称对接真实客户系统**：所有外部依赖（CRM / 员工目录 / 合同台账 / 数据库）均用接口桩或 mock；README 会写明对接点与替换方式。",
    "- **不使用真实数据**：全部样例为虚构数据；交付物中不出现客户名称，不含任何真实个人信息或企业信息。",
    "- **不声称图像类证据**：本流水线不读取、不生成、不保存任何图片；所有证据均为文本 / JSON / 日志。",
    "- **不声称未跑过的测试通过**：`evidence/RUNLOG.json` 只记录真实执行过的命令与其真实输出；没有证据的验收标准一律标记 `MISSING` 并阻塞交付，绝不编造测试结果。",
    "- **不声称生产级性能**：除非本单明确要求并有实测记录，否则不给出 QPS、并发、端到端时延等生产环境数字。",
    "- **不声称完整实现跨工单依赖**：依赖的其他工单只提供接口桩，联调与真实集成不在本单范围。",
    "- **不自动提交**：`assemble` 只生成 `DELIVERY.json` 与提交命令文本，提交动作必须由人工执行并确认。"
  ],
  "source_detail": "Research/raw/details/3148.json",
  "platform_meta": {
    "category": "backend",
    "difficulty": "hard",
    "price": 15000,
    "currency": "USD",
    "status": "bidding",
    "hand_in_window_hours": 72,
    "assignment_deadline": null,
    "escrow_status": "funded"
  }
}
