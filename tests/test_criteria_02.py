"""验收标准 #2：非 SOP 负责人执行 accept 返回 403（有测试）。

工单原文：
> 2. 非 SOP 负责人执行 accept 返回 403（有测试）

这里的「非 SOP 负责人」有两个层次，两层都要覆盖：

1. **没有 ``sop_owner`` 角色**（普通提交人）→ 角色闸门 403；
2. **有 ``sop_owner`` 角色但不是该模板的负责人** → 模板归属守卫 403。

两道闸门都返回 ``FSM_FORBIDDEN``，所以**只断言状态码不足以证明哪一道在起作用**
（把角色闸门删掉，归属守卫仍会给 403，测试会假绿）。因此这里同时断言响应体里
``required_roles`` / ``actor_roles``（角色闸门）或 ``template_owners`` / ``template_id``
（归属守卫）——本文件已用「删掉角色闸门」的变异实验验证过它真的会变红。

``test_c02_api_contract`` 是 `PLAN.md` §5 承诺的节点名。
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from conftest import TEMPLATE_2, TEMPLATE_OTHER, seed_owner


def _assert_role_gate(resp, *, actor_roles: list[str]) -> dict:
    """断言是被**角色闸门**拒的（响应体里没有 ``template_owners``）。"""
    assert resp.status_code == 403, resp.text
    error = resp.json()["error"]
    assert error["code"] == "FSM_FORBIDDEN"
    details = error["details"]
    assert "required_roles" in details, f"不是角色闸门拒绝的：{details}"
    assert details["required_roles"] == ["sop_owner"]
    assert details["actor_roles"] == actor_roles
    assert "template_owners" not in details
    return error


def _assert_ownership_gate(resp, *, template_id: str, owners: list[str]) -> dict:
    """断言是被**模板归属守卫**拒的（响应体里没有 ``required_roles``）。"""
    assert resp.status_code == 403, resp.text
    error = resp.json()["error"]
    assert error["code"] == "FSM_FORBIDDEN"
    details = error["details"]
    assert "template_owners" in details, f"不是归属守卫拒绝的：{details}"
    assert details["template_id"] == template_id
    assert details["template_owners"] == owners
    assert "required_roles" not in details
    return error


# --------------------------------------------------------------------------------------
# 第一层：没有 sop_owner 角色
# --------------------------------------------------------------------------------------
def test_c02_non_owner_accept_from_in_review_is_403(
    submitter, owner, make_proposal: Callable
) -> None:
    """提交人在 in_review 下 accept → 403，由角色闸门拒绝，状态不变。"""
    prop = make_proposal(submitter)
    submitter.transition(prop["id"], "submit")
    owner.transition(prop["id"], "start_review")

    resp = submitter.transition(prop["id"], "accept")
    _assert_role_gate(resp, actor_roles=["submitter"])
    assert owner.proposal(prop["id"]).json()["status"] == "in_review"

    # 对照：负责人本人做同一个动作成功
    ok = owner.transition(prop["id"], "accept")
    assert ok.status_code == 200, ok.text
    assert ok.json()["to_status"] == "accepted"


@pytest.mark.parametrize("status", ["draft", "submitted", "in_review"])
def test_c02_non_owner_accept_is_403_in_every_reachable_state(
    status: str, submitter, owner, make_proposal: Callable
) -> None:
    """无论提案处于 draft / submitted / in_review，非负责人 accept 都是 403（不是 409）。

    这条覆盖了「权限判定先于流转合法性」的设计：如果先判流转合法性，draft 与 submitted
    会得到 409，验收标准 #2 就无法满足。
    """
    prop = make_proposal(submitter)
    if status in {"submitted", "in_review"}:
        submitter.transition(prop["id"], "submit")
    if status == "in_review":
        owner.transition(prop["id"], "start_review")
    assert owner.proposal(prop["id"]).json()["status"] == status

    resp = submitter.transition(prop["id"], "accept")
    _assert_role_gate(resp, actor_roles=["submitter"])


def test_c02_submitter_cannot_accept_own_proposal(
    submitter, owner, make_proposal: Callable
) -> None:
    """提交人即使是提案本人，也不能 accept 自己的提案（「提交人」角色不含评审权）。"""
    prop = make_proposal(submitter)
    submitter.transition(prop["id"], "submit")
    owner.transition(prop["id"], "start_review")
    resp = submitter.transition(prop["id"], "accept")
    _assert_role_gate(resp, actor_roles=["submitter"])


def test_c02_other_roles_cannot_accept(
    submitter, owner, make_proposal: Callable, admin
) -> None:
    """editor / 无角色等非客户端 → 403。"""
    prop = make_proposal(submitter)
    submitter.transition(prop["id"], "submit")
    owner.transition(prop["id"], "start_review")
    for roles, expected in [("editor", ["editor"]), ("", [])]:
        resp = admin.with_roles(roles).transition(prop["id"], "accept")
        _assert_role_gate(resp, actor_roles=expected)


# --------------------------------------------------------------------------------------
# 第二层：有 sop_owner 角色，但不是该模板的负责人
# --------------------------------------------------------------------------------------
def test_c02_owner_role_without_template_binding_is_403(
    submitter, sop_owner_no_binding, make_proposal: Callable
) -> None:
    """有 ``sop_owner`` 角色但没有模板归属 → 归属守卫 403。"""
    prop = make_proposal(submitter)
    submitter.transition(prop["id"], "submit")
    resp = sop_owner_no_binding.transition(prop["id"], "start_review")
    _assert_ownership_gate(resp, template_id=prop["template_id"], owners=[])


def test_c02_owner_of_another_template_is_403(
    submitter, owner, session_factory, make_proposal: Callable
) -> None:
    """是**别的模板**的负责人 → 403。"""
    seed_owner(session_factory, template_id=TEMPLATE_2, actor="actor-owner")
    prop = make_proposal(submitter, template_id=TEMPLATE_OTHER)
    submitter.transition(prop["id"], "submit")
    resp = owner.transition(prop["id"], "start_review")
    _assert_ownership_gate(resp, template_id=TEMPLATE_OTHER, owners=[])


def test_c02_owner_of_the_right_template_is_allowed(
    submitter, owner, make_proposal: Callable
) -> None:
    """对照组：确实负责该模板的人 accept → 200（证明确实是「是不是负责人」在起作用）。"""
    prop = make_proposal(submitter)
    submitter.transition(prop["id"], "submit")
    assert owner.transition(prop["id"], "start_review").status_code == 200
    assert owner.transition(prop["id"], "accept").status_code == 200


# --------------------------------------------------------------------------------------
# 角色矩阵：把「谁能 accept」的所有组合都钉住
# --------------------------------------------------------------------------------------
#: (角色串, 期望: "ok" 或 "403") —— 只有 sop_owner 且在归属表里的人能 accept。
ROLE_MATRIX: list[tuple[str, str]] = [
    ("submitter", "403"),
    ("editor", "403"),
    ("", "403"),
    ("submitter,sop_owner", "403"),   # 有角色但 actor 不是归属表里的负责人
    ("admin,submitter", "403"),
    ("admin,submitter,sop_owner", "403"),
]


@pytest.mark.parametrize(("roles", "expected"), ROLE_MATRIX)
def test_c02_accept_role_matrix(
    roles: str,
    expected: str,
    submitter,
    owner,
    admin,
    make_proposal: Callable,
) -> None:
    """角色矩阵：非负责人一律 403（无论还兼了什么角色）。"""
    prop = make_proposal(submitter)
    submitter.transition(prop["id"], "submit")
    owner.transition(prop["id"], "start_review")

    # `admin` 客户端固定扮演 actor-a；换角色串即换「这个人是谁 + 有什么角色」
    candidate = admin.with_roles(roles)
    resp = candidate.transition(prop["id"], "accept")
    assert resp.status_code == 403, (roles, resp.text)
    assert resp.json()["error"]["code"] == "FSM_FORBIDDEN"
    # 状态未被改动
    assert owner.proposal(prop["id"]).json()["status"] == "in_review"


@pytest.mark.parametrize("action", ["reject", "needs_revision", "schedule"])
def test_c02_non_owner_review_actions_are_403(
    action: str, submitter, owner, make_proposal: Callable
) -> None:
    """reject / needs_revision / schedule 与 accept 一样：非负责人 403。"""
    prop = make_proposal(submitter)
    submitter.transition(prop["id"], "submit")
    owner.transition(prop["id"], "start_review")
    if action == "schedule":
        # schedule 只在 accepted 合法；本用例比较的是「权限」，先推进到 accepted
        assert owner.transition(prop["id"], "accept").status_code == 200
    extras = {"target_version_no": 3} if action == "schedule" else {}
    resp = submitter.transition(prop["id"], action, **extras)
    assert resp.status_code == 403, (action, resp.text)
    assert resp.json()["error"]["code"] == "FSM_FORBIDDEN"


# --------------------------------------------------------------------------------------
# PLAN.md §5 承诺的节点
# --------------------------------------------------------------------------------------
def test_c02_api_contract(submitter, owner, make_proposal: Callable) -> None:
    """一次核对：非负责人 accept = 403，且负责人 accept = 200。

    这是 `PLAN.md` §5 承诺的节点名。它把两道 403 闸门与一个 200 对照组放在一起，
    一眼能看出「403 是因为权限，而不是因为别的」。
    """
    # 场景一：没有 sop_owner 角色
    prop = make_proposal(submitter)
    submitter.transition(prop["id"], "submit")
    owner.transition(prop["id"], "start_review")
    resp = submitter.transition(prop["id"], "accept")
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "FSM_FORBIDDEN"
    assert resp.json()["error"]["details"]["required_roles"] == ["sop_owner"]
    assert resp.json()["error"]["details"]["actor_roles"] == ["submitter"]

    # 场景二：有 sop_owner 角色但**不是该模板**的负责人 → 归属守卫拒绝
    other = make_proposal(submitter, template_id=TEMPLATE_OTHER)
    submitter.transition(other["id"], "submit")
    resp2 = owner.transition(other["id"], "start_review")
    assert resp2.status_code == 403, resp2.text
    details2 = resp2.json()["error"]["details"]
    assert "template_owners" in details2
    assert details2["template_id"] == TEMPLATE_OTHER

    # 场景三：真正的负责人成功
    ok = owner.transition(prop["id"], "accept")
    assert ok.status_code == 200
    assert ok.json()["to_status"] == "accepted"
