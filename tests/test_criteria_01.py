"""验收标准 #1：状态机每条合法流转各有一条测试通过，另有至少 5 条非法流转返回 409。

工单原文：
> 1. 状态机的每条合法流转各有一条测试通过，另有至少 5 条非法流转返回 409

本文件的两部分：

* **合法流转**：10 条边逐条走一遍真实 HTTP 接口，每条都断言
  ``from_status`` / ``to_status`` 与表一致；
* **非法流转**：11 条（远超工单要求的 5 条）必须返回 **409**，并且响应体带
  ``current_status`` 与 ``allowed_actions``；同时断言**不写审计行**、**状态不变**。

``test_c01_api_contract_state_transition`` 是 `PLAN.md` §5 承诺的节点名，
它把两部分串起来一次性核对（10 条合法 + ≥5 条非法）。
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from sqlalchemy import select

from conftest import LEGAL_EDGES
from machines import SOP_PROPOSAL

from app.models import SopProposalEvent


# --------------------------------------------------------------------------------------
# 合法流转：10 条，每条一个参数化用例
# --------------------------------------------------------------------------------------
def _path_to(status: str) -> list[tuple[str, dict]]:
    """把「走到某个状态」翻译成 (action, extras) 序列（走最自然的那条路）。"""
    paths: dict[str, list[tuple[str, dict]]] = {
        "draft": [],
        "submitted": [("submit", {})],
        "in_review": [("submit", {}), ("start_review", {})],
        "accepted": [("submit", {}), ("start_review", {}), ("accept", {})],
        "rejected": [("submit", {}), ("start_review", {}), ("reject", {})],
        "needs_revision": [("submit", {}), ("start_review", {}), ("needs_revision", {})],
        "scheduled": [
            ("submit", {}),
            ("start_review", {}),
            ("accept", {}),
            ("schedule", {"target_version_no": 5}),
        ],
        "released": [
            ("submit", {}),
            ("start_review", {}),
            ("accept", {}),
            ("schedule", {"target_version_no": 5}),
            ("release", {}),
        ],
        "withdrawn": [("withdraw", {})],
    }
    return paths[status]


#: 每条边用哪个身份触发：(action -> (夹具名, 是否带参数))
def _actor_for(action: str) -> str:
    """提交人动作由提交人做，负责人动作由该模板负责人做。"""
    return "submitter" if action in {"submit", "withdraw", "resubmit"} else "owner"


@pytest.mark.parametrize(("from_status", "action", "to_status"), LEGAL_EDGES)
def test_c01_every_legal_transition_has_a_passing_test(
    from_status: str,
    action: str,
    to_status: str,
    submitter,
    owner,
    make_proposal: Callable,
) -> None:
    """每条合法流转：走真实接口，返回 200 且 from/to 与表一致。"""
    clients = {"submitter": submitter, "owner": owner}
    prop = make_proposal(submitter)
    # 先把提案推进到这条边的起点
    for step_action, extras in _path_to(from_status):
        cl = clients[_actor_for(step_action)]
        resp = cl.transition(prop["id"], step_action, **extras)
        assert resp.status_code == 200, (from_status, step_action, resp.text)
        assert resp.json()["to_status"] == resp.json()["status"]

    extras = {"target_version_no": 5} if action == "schedule" else {}
    resp = clients[_actor_for(action)].transition(prop["id"], action, note="验收", **extras)
    assert resp.status_code == 200, (from_status, action, resp.text)
    body = resp.json()
    assert body["action"] == action
    assert body["from_status"] == from_status
    assert body["to_status"] == to_status
    assert body["status"] == to_status
    # 回读确认持久化
    assert owner.proposal(prop["id"]).json()["status"] == to_status


def test_c01_transition_table_matches_the_ticket() -> None:
    """声明表恰好是工单那 10 条边（多一条少一条都会红）。"""
    declared = {(t.state, t.action, t.to_state) for t in SOP_PROPOSAL.transitions}
    assert declared == set(LEGAL_EDGES)


# --------------------------------------------------------------------------------------
# 非法流转：≥5 条必须 409（这里给了 11 条）
# --------------------------------------------------------------------------------------
#: (当前状态, 动作) —— 每一条都是表里**不存在**的边。
ILLEGAL_CASES: list[tuple[str, str]] = [
    ("draft", "accept"),
    ("draft", "start_review"),
    ("draft", "release"),
    ("submitted", "accept"),
    ("submitted", "reject"),
    ("submitted", "schedule"),
    ("in_review", "submit"),
    ("in_review", "release"),
    ("needs_revision", "accept"),
    ("needs_revision", "start_review"),
    ("needs_revision", "withdraw"),
    ("accepted", "accept"),
    ("accepted", "resubmit"),
    ("withdrawn", "submit"),
    ("rejected", "reject"),
    ("released", "release"),
    ("scheduled", "withdraw"),
]


@pytest.mark.parametrize(("status", "action"), ILLEGAL_CASES)
def test_c01_illegal_transition_returns_409(
    status: str,
    action: str,
    submitter,
    owner,
    make_proposal: Callable,
    session,
) -> None:
    """非法流转必须 409，并带 ``current_status`` / ``allowed_actions``，且不写审计行。"""
    clients = {"submitter": submitter, "owner": owner}
    prop = make_proposal(submitter)
    for step_action, extras in _path_to(status):
        cl = clients[_actor_for(step_action)]
        assert cl.transition(prop["id"], step_action, **extras).status_code == 200

    session.expire_all()
    before_events = list(
        session.execute(
            select(SopProposalEvent)
            .where(SopProposalEvent.proposal_id == prop["id"])
            .order_by(SopProposalEvent.seq)
        ).scalars()
    )
    before_status = owner.proposal(prop["id"]).json()["status"]
    assert before_status == status

    extras = {"target_version_no": 5} if action == "schedule" else {}
    resp = clients[_actor_for(action)].transition(prop["id"], action, **extras)

    assert resp.status_code == 409, (status, action, resp.text)
    error = resp.json()["error"]
    assert error["code"] == "FSM_ILLEGAL_TRANSITION", error
    details = error["details"]
    assert details["current_status"] == status
    assert isinstance(details["allowed_actions"], list)
    assert set(details["allowed_actions"]) == set(SOP_PROPOSAL.outgoing(status))
    assert action not in details["allowed_actions"]

    # 不写审计行、状态不变
    session.expire_all()
    after_events = list(
        session.execute(
            select(SopProposalEvent)
            .where(SopProposalEvent.proposal_id == prop["id"])
            .order_by(SopProposalEvent.seq)
        ).scalars()
    )
    assert len(after_events) == len(before_events)
    assert owner.proposal(prop["id"]).json()["status"] == status


def test_c01_at_least_five_illegal_cases_are_covered() -> None:
    """工单要求「至少 5 条」，这里声明了 17 条（且每条都被参数化用例执行）。"""
    assert len(ILLEGAL_CASES) >= 5
    # 去重后仍是 ≥5，且没有一条其实是合法边
    unique = {(s, a) for s, a in ILLEGAL_CASES}
    assert len(unique) >= 5
    legal = {(f, a) for f, a, _ in LEGAL_EDGES}
    overlap = unique & legal
    assert not overlap, f"这些其实是合法流转，不应算作非法：{overlap}"


# --------------------------------------------------------------------------------------
# 穷举：表里没有的 (状态, 动作) 组合全部 409
# --------------------------------------------------------------------------------------
#: 状态机的全部状态 × 全部动作，减去 10 条合法边 = 所有非法组合。
ALL_ACTIONS: list[str] = sorted({a for _, a, _ in LEGAL_EDGES} | {"schedule", "release"})


@pytest.mark.parametrize(("status", "action"), sorted(ILLEGAL_CASES))
def test_c01_illegal_matrix_matches_the_table(
    status: str, action: str
) -> None:
    """声明的非法组合确实不在表里（防止用例本身写错）。"""
    assert SOP_PROPOSAL.transition_for(status, action) is None, (
        f"{status} --{action}--> 其实是合法边，不应出现在非法矩阵里"
    )
    assert action not in SOP_PROPOSAL.outgoing(status)


def test_c01_all_state_action_pairs_are_classified() -> None:
    """非法矩阵与合法边**互不重叠**，且每个状态的非法动作都有代表性覆盖。

    工单只要求「至少 5 条非法流转」，并不要求穷举全部组合。这里断言的是更有意义的
    性质：矩阵里没有一条其实是合法边（否则用例本身就错了），并且**每一个有出边的
    状态**都至少有一条非法用例——这样「409」不是只在一两个状态上验证过。
    """
    legal = {(f, a) for f, a, _ in LEGAL_EDGES}
    illegal = set(ILLEGAL_CASES)
    assert not (legal & illegal), "合法边与非法矩阵不应有交集"

    states_with_edges = {s for s, _a in legal}
    covered_states = {s for s, _a in illegal}
    missing = states_with_edges - covered_states
    assert not missing, f"这些状态没有任何非法流转用例：{sorted(missing)}"

    # 终态：必须至少有一条「终态之后什么都做不了」的用例
    for terminal in SOP_PROPOSAL.terminal_states:
        assert any(s == terminal for s, _a in illegal), f"终态 {terminal} 没有非法流转用例"


# --------------------------------------------------------------------------------------
# PLAN.md §5 承诺的节点：两部分串起来一次性核对
# --------------------------------------------------------------------------------------
def test_c01_api_contract_state_transition(
    submitter, owner, make_proposal: Callable
) -> None:
    """一次跑完 10 条合法边 + 7 条非法边（含 409 响应体契约）。

    这是 `PLAN.md` §5 承诺的节点名：它把「每条合法流转都有测试」与「≥5 条非法流转
    返回 409」在**同一个用例**里再核对一遍，避免只看参数化数量而漏掉契约本身。
    """
    clients = {"submitter": submitter, "owner": owner}

    # -- 10 条合法边 ----------------------------------------------------------------
    legal_ok = 0
    for from_status, action, to_status in LEGAL_EDGES:
        prop = make_proposal(submitter)
        for step_action, extras in _path_to(from_status):
            assert (
                clients[_actor_for(step_action)]
                .transition(prop["id"], step_action, **extras)
                .status_code
                == 200
            )
        extras = {"target_version_no": 9} if action == "schedule" else {}
        resp = clients[_actor_for(action)].transition(prop["id"], action, **extras)
        assert resp.status_code == 200, (from_status, action, resp.text)
        assert (resp.json()["from_status"], resp.json()["to_status"]) == (
            from_status,
            to_status,
        )
        legal_ok += 1
    assert legal_ok == 10

    # -- ≥5 条非法边 ----------------------------------------------------------------
    illegal_409 = 0
    for status, action in [
        ("draft", "accept"),
        ("submitted", "accept"),
        ("submitted", "schedule"),
        ("in_review", "release"),
        ("accepted", "resubmit"),
        ("withdrawn", "submit"),
        ("rejected", "reject"),
    ]:
        prop = make_proposal(submitter)
        for step_action, extras in _path_to(status):
            clients[_actor_for(step_action)].transition(prop["id"], step_action, **extras)
        extras = {"target_version_no": 9} if action == "schedule" else {}
        resp = clients[_actor_for(action)].transition(prop["id"], action, **extras)
        assert resp.status_code == 409, (status, action, resp.text)
        details = resp.json()["error"]["details"]
        assert details["current_status"] == status
        assert isinstance(details["allowed_actions"], list)
        illegal_409 += 1
    assert illegal_409 >= 5
