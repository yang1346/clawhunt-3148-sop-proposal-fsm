"""验收标准 #3：每次流转后 ``sop_proposal_event`` 新增一条记录，from_status 与 to_status 正确。

工单原文：
> 3. 每次流转后 sop_proposal_event 新增一条记录，from_status 与 to_status 正确

证据是四层的（都在真实 SQLite 库上跑，不是 mock）：

1. **恰好一条**：每次成功流转后，库里该提案的审计行数**正好 +1**；
2. **from/to 正确**：最后一条的 ``(from_status, to_status)`` 就是这次流转的旧/新状态；
3. **seq 连续**：从 1 开始步长 1，没有跳号、没有重复；
4. **失败不写**：非法流转（409）/ 越权（403）/ 校验失败（422）都**不新增**行。

``test_c03_state_transition`` 是 `PLAN.md` §5 承诺的节点名。
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from sqlalchemy import func, select

from conftest import LEGAL_EDGES

from app.models import SopProposalEvent


def _rows(session, proposal_id: str) -> list[SopProposalEvent]:
    """直接读库：某条提案的全部审计行（按 seq）。"""
    session.expire_all()
    return list(
        session.execute(
            select(SopProposalEvent)
            .where(SopProposalEvent.proposal_id == proposal_id)
            .order_by(SopProposalEvent.seq)
        ).scalars()
    )


def _count(session, proposal_id: str) -> int:
    """审计行数（``COUNT(*)``，不经 ORM 关系）。"""
    session.expire_all()
    return int(
        session.execute(
            select(func.count())
            .select_from(SopProposalEvent)
            .where(SopProposalEvent.proposal_id == proposal_id)
        ).scalar_one()
    )


def _path_to(status: str) -> list[tuple[str, dict]]:
    """走到目标状态的动作序列。"""
    return {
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
    }[status]


def _actor(action: str) -> str:
    """提交人动作 / 负责人动作各用哪个客户端。"""
    return "submitter" if action in {"submit", "withdraw", "resubmit"} else "owner"


@pytest.mark.parametrize(("from_status", "action", "to_status"), LEGAL_EDGES)
def test_c03_each_legal_transition_appends_exactly_one_row(
    from_status: str,
    action: str,
    to_status: str,
    submitter,
    owner,
    make_proposal: Callable,
    session,
) -> None:
    """每条合法流转：审计行数 +1，新行的 from/to 正确，seq 连续。"""
    clients = {"submitter": submitter, "owner": owner}
    prop = make_proposal(submitter)

    for step_action, extras in _path_to(from_status):
        clients[_actor(step_action)].transition(prop["id"], step_action, **extras)

    before = _rows(session, prop["id"])
    before_count = len(before)
    # 创建不写审计行：只有真正走过的边才有行
    assert before_count == len(_path_to(from_status))

    extras = {"target_version_no": 5} if action == "schedule" else {}
    resp = clients[_actor(action)].transition(prop["id"], action, note="验收备注", **extras)
    assert resp.status_code == 200, resp.text

    after = _rows(session, prop["id"])
    assert len(after) == before_count + 1, "每次流转必须恰好新增一条"

    new = after[-1]
    assert (new.from_status, new.to_status) == (from_status, to_status)
    assert new.action == action
    assert new.seq == before_count + 1
    # seq 从 1 开始、步长 1
    assert [r.seq for r in after] == list(range(1, len(after) + 1))


def test_c03_creation_writes_no_row(submitter, make_proposal: Callable, session) -> None:
    """建单不是流转：草稿创建时不写审计行（否则「每次流转一条」就不成立）。"""
    prop = make_proposal(submitter)
    assert _count(session, prop["id"]) == 0


def test_c03_full_chain_rows_are_consistent(
    submitter, owner, make_proposal: Callable, session
) -> None:
    """走完整条链路：行数 = 流转次数，逐行 from/to 首尾相接。"""
    prop = make_proposal(submitter)
    steps = [
        (submitter, "submit"),
        (owner, "start_review"),
        (owner, "needs_revision"),
        (submitter, "resubmit"),
        (owner, "start_review"),
        (owner, "accept"),
        (owner, "schedule"),
        (owner, "release"),
    ]
    for cl, action in steps:
        extras = {"target_version_no": 7} if action == "schedule" else {}
        resp = cl.transition(prop["id"], action, **extras)
        assert resp.status_code == 200, (action, resp.text)

    rows = _rows(session, prop["id"])
    assert len(rows) == len(steps)
    assert [(r.from_status, r.to_status) for r in rows] == [
        ("draft", "submitted"),
        ("submitted", "in_review"),
        ("in_review", "needs_revision"),
        ("needs_revision", "submitted"),
        ("submitted", "in_review"),
        ("in_review", "accepted"),
        ("accepted", "scheduled"),
        ("scheduled", "released"),
    ]
    # 链自洽：每一行的 from_status 等于上一行的 to_status
    for previous, current in zip(rows, rows[1:]):
        assert current.from_status == previous.to_status
    # 初始状态是第一行的 from_status
    assert rows[0].from_status == "draft"


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [("illegal", 409), ("forbidden", 403), ("invalid_payload", 422), ("not_found", 404)],
)
def test_c03_failed_transitions_append_no_row(
    scenario: str,
    expected: int,
    submitter,
    owner,
    tenant_b,
    make_proposal: Callable,
    session,
) -> None:
    """失败路径不写审计行（否则「每次流转一条」会被失败请求污染）。"""
    prop = make_proposal(submitter)
    submitter.transition(prop["id"], "submit")
    owner.transition(prop["id"], "start_review")
    before = _count(session, prop["id"])
    assert before == 2

    if scenario == "illegal":
        resp = owner.transition(prop["id"], "release")  # in_review 不能 release
    elif scenario == "forbidden":
        resp = submitter.transition(prop["id"], "accept")  # 不是负责人
    elif scenario == "invalid_payload":
        # 先推进到 accepted，再发一个缺 target_version_no 的 schedule（422）
        assert owner.transition(prop["id"], "accept").status_code == 200
        before = _count(session, prop["id"])
        resp = owner.transition(prop["id"], "schedule")
    else:
        resp = tenant_b.transition(prop["id"], "start_review")  # 跨租户

    assert resp.status_code == expected, (scenario, resp.text)
    assert _count(session, prop["id"]) == before, f"{scenario} 不应写审计行"


def test_c03_replay_appends_no_second_row(
    submitter, make_proposal: Callable, session
) -> None:
    """幂等重放不写第二条（同一 ``Idempotency-Key``）。"""
    prop = make_proposal(submitter)
    first = submitter.transition(prop["id"], "submit", key="c03-key")
    second = submitter.transition(prop["id"], "submit", key="c03-key")
    assert first.status_code == 200 and second.status_code == 200
    assert second.json()["replayed"] is True
    assert _count(session, prop["id"]) == 1


@pytest.mark.parametrize(
    ("action", "extras"),
    [("submit", {}), ("withdraw", {})],
)
def test_c03_actor_and_note_are_persisted(
    action: str, extras: dict, submitter, make_proposal: Callable, session
) -> None:
    """每条审计行都记下 actor_id 与 note（等于流转那一刻的事实）。"""
    prop = make_proposal(submitter)
    resp = submitter.transition(prop["id"], action, note="验收备注", **extras)
    assert resp.status_code == 200, resp.text
    row = _rows(session, prop["id"])[-1]
    assert row.actor_id == "actor-sub"
    assert row.note == "验收备注"
    assert row.action == action


def test_c03_reviewer_columns_track_the_decision(
    submitter, owner, make_proposal: Callable
) -> None:
    """负责人动作会落到 ``reviewer_id`` / ``decision_note``；排期写入版本号。"""
    prop = make_proposal(submitter)
    submitter.transition(prop["id"], "submit")
    owner.transition(prop["id"], "start_review")
    owner.transition(prop["id"], "accept", note="收益明确，采纳")
    row = owner.proposal(prop["id"]).json()
    assert row["reviewer_id"] == "actor-owner"
    assert row["decision_note"] == "收益明确，采纳"
    owner.transition(prop["id"], "schedule", target_version_no=21)
    assert owner.proposal(prop["id"]).json()["target_version_no"] == 21


def test_c03_event_is_visible_through_the_api(
    submitter, owner, make_proposal: Callable
) -> None:
    """接口返回的审计轨迹与库里一致（买家用 GET .../events 就能核对）。"""
    prop = make_proposal(submitter)
    submitter.transition(prop["id"], "submit")
    owner.transition(prop["id"], "start_review")
    events = owner.events(prop["id"]).json()
    assert [(e["seq"], e["from_status"], e["to_status"], e["action"]) for e in events] == [
        (1, "draft", "submitted", "submit"),
        (2, "submitted", "in_review", "start_review"),
    ]


# --------------------------------------------------------------------------------------
# PLAN.md §5 承诺的节点
# --------------------------------------------------------------------------------------
def test_c03_state_transition(
    submitter, owner, make_proposal: Callable, session
) -> None:
    """一次核对：走 3 步，每步恰好 +1 条，且 from/to 与 DB 中的行完全一致。

    这是 `PLAN.md` §5 承诺的节点名。
    """
    prop = make_proposal(submitter)
    sequence = [
        (submitter, "submit", "draft", "submitted"),
        (owner, "start_review", "submitted", "in_review"),
        (owner, "accept", "in_review", "accepted"),
    ]
    for index, (cl, action, frm, to) in enumerate(sequence, start=1):
        assert _count(session, prop["id"]) == index - 1
        resp = cl.transition(prop["id"], action)
        assert resp.status_code == 200, resp.text
        rows = _rows(session, prop["id"])
        assert len(rows) == index
        assert (rows[-1].from_status, rows[-1].to_status) == (frm, to)
        assert rows[-1].seq == index
