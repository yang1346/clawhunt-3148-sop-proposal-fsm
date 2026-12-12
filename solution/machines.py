"""状态机目录：工单 3148（S6-SOPR-013）改进提案登记与评审流转。

本模块**只**声明 3148 这一台状态机的流转表（``sop_improvement_proposal``），不包含
套件里其它工单（2563 节目发布、2825 回款开票、3057 SLA 快照）的机器——它们属于别的
工单，不随本交付提供。

设计要点（与 ``fsm.py`` 的分工）
-------------------------------
* 流转的全部语义都在下面这张**声明表**里：校验、HTTP 状态码、审计事件、
  可编辑字段白名单、README 的状态图与流转表，全部由它驱动；
* 本模块不做 I/O。需要「谁是**该模板**的 SOP 负责人」这类库内事实时，由
  ``app/services.py`` 解析后通过 ``context`` 传进来（``context["template_owners"]``），
  这里只做纯函数判断——因此整张表可以在内存里被 ``tests/test_fsm.py`` 穷举。

状态与流转（工单原文）
----------------------
``draft → submitted → in_review → accepted / rejected / needs_revision``；
``needs_revision`` 可重新 ``submitted``；``accepted → scheduled（绑定目标版本号）→ released``；
``draft`` 与 ``submitted`` 状态可由**提交人** ``withdrawn``。

10 条合法流转 = 10 行 ``Transition``：

=====================  =================  ==========================  ==================
当前状态               动作               目标状态                    谁能做
=====================  =================  ==========================  ==================
``draft``              ``submit``         ``submitted``              提交人
``draft``              ``withdraw``       ``withdrawn``              提交人
``submitted``          ``start_review``   ``in_review``              该模板 SOP 负责人
``submitted``          ``withdraw``       ``withdrawn``              提交人
``in_review``          ``accept``         ``accepted``               该模板 SOP 负责人
``in_review``          ``reject``         ``rejected``               该模板 SOP 负责人
``in_review``          ``needs_revision`` ``needs_revision``         该模板 SOP 负责人
``needs_revision``     ``resubmit``       ``submitted``              提交人
``accepted``           ``schedule``       ``scheduled``              该模板 SOP 负责人
``scheduled``          ``release``        ``released``               该模板 SOP 负责人
=====================  =================  ==========================  ==================

「提交人」= ``submitter_id == 调用人``；「该模板 SOP 负责人」= 调用人持有 ``sop_owner``
角色 **且** 出现在 ``context["template_owners"][template_id]`` 里。
"""

from __future__ import annotations

from typing import Any, Final, Mapping

from fsm import Machine, Prerequisite, Transition

__all__ = [
    "SOP_PROPOSAL",
    "MACHINES",
    "get_machine",
    "SOP_OWNER_ROLE",
    "SOP_SUBMITTER_ROLES",
    "SOP_OWNER_ACTIONS",
    "SOP_SUBMITTER_ACTIONS",
    "ROLE_FIRST_ACTIONS",
    "TEMPLATE_OWNERS_CONTEXT_KEY",
    "gate_template_ownership",
    "gate_submitter_identity",
    "require_submitter_gate",
    "role_gate_precedes_state",
    "validate_schedule",
]

#: 该模板 SOP 负责人必须持有的角色（「只有该模板的 SOP 负责人角色可以 …」）。
SOP_OWNER_ROLE: Final[str] = "sop_owner"

#: 提交人可执行的动作所需角色：提交人本人，或管理员的代操作。
SOP_SUBMITTER_ROLES: Final[frozenset[str]] = frozenset({"submitter", "admin"})

#: 「只有该模板的 SOP 负责人角色可以 accept / reject / needs_revision / schedule」。
#: ``start_review`` 与 ``release`` 也需要负责人——工单要求「只有该模板的 SOP 负责人角色
#: 可以」评审与发布，前者是评审的入口，后者是目标版本的发布置位。
SOP_OWNER_ACTIONS: Final[frozenset[str]] = frozenset(
    {"start_review", "accept", "reject", "needs_revision", "schedule", "release"}
)

#: 提交人专属动作：「提交人可创建、修改、撤回自己的提案」。
SOP_SUBMITTER_ACTIONS: Final[frozenset[str]] = frozenset({"submit", "withdraw", "resubmit"})

#: ``context`` 里「模板 → 负责人 id 集合」的键。 由 ``app/services.py`` 从
#: ``sop_template_owner`` 表解析后传入；缺失时按「无负责人」处理（失败即拒绝）。
TEMPLATE_OWNERS_CONTEXT_KEY: Final[str] = "template_owners"


# --------------------------------------------------------------------------------------
# Guards（纯函数，不碰数据库）
# --------------------------------------------------------------------------------------
def gate_template_ownership(
    payload: Mapping[str, Any], context: Mapping[str, Any]
) -> Prerequisite | None:
    """守卫：调用人必须是**该提案模板**的 SOP 负责人。

    角色闸门（``required_roles``）只能回答「是不是 SOP 负责人」；工单要求的是
    「是不是**该模板**的 SOP 负责人」，所以还要比对模板归属。库内事实由调用方放进
    ``context``：

    * ``context["template_owners"]``：``{template_id: {actor_id, ...}}``
    * ``context["actor_id"]``：当前调用人

    缺失上下文时**失败关闭**（fail closed）：拿不到归属就当作不是负责人，返回 403。
    """
    owners_by_template = context.get(TEMPLATE_OWNERS_CONTEXT_KEY)
    actor_id = context.get("actor_id")
    template_id = payload.get("template_id") or context.get("template_id")
    if not isinstance(owners_by_template, Mapping) or not actor_id or not template_id:
        return Prerequisite(
            # 与其它 403 统一的错误码，便于客户端只判断一次 code。
            code="FSM_FORBIDDEN",
            reasons=("无法确认调用人是否为该模板的 SOP 负责人（缺少模板归属信息）",),
            http_status=403,
            details={"template_id": template_id, "actor_id": actor_id},
        )
    owners = owners_by_template.get(str(template_id)) or ()
    if str(actor_id) not in {str(o) for o in owners}:
        return Prerequisite(
            code="FSM_FORBIDDEN",
            reasons=(
                f"动作只能由模板 {template_id} 的 SOP 负责人执行；"
                f"当前负责人为 {sorted(str(o) for o in owners) or '（未配置）'}",
            ),
            http_status=403,
            details={
                "template_id": str(template_id),
                "actor_id": str(actor_id),
                "template_owners": sorted(str(o) for o in owners),
            },
        )
    return None


def gate_submitter_identity(
    payload: Mapping[str, Any], context: Mapping[str, Any]
) -> Prerequisite | None:
    """守卫：「提交人可创建、修改、撤回**自己的**提案」。

    比较 ``context["submitter_id"]``（提案行的提交人）与 ``context["actor_id"]``
    （调用人）。管理员（``admin`` 角色）允许代操作，这一条在 ``context["is_admin"]``
    里显式传入，而不是在这里读角色——保持函数纯净、可穷举。
    """
    actor_id = context.get("actor_id")
    submitter_id = context.get("submitter_id")
    if context.get("is_admin"):
        return None
    if not actor_id or not submitter_id or str(actor_id) != str(submitter_id):
        return Prerequisite(
            # 统一用 ``FSM_FORBIDDEN``：所有 403 的 ``error.code`` 都一样，客户端只需要
            # 判断一次；具体原因放在 ``reasons`` 里。
            code="FSM_FORBIDDEN",
            reasons=(
                f"只有提交人 {submitter_id} 本人可以执行该动作；当前调用人 {actor_id}",
            ),
            http_status=403,
            details={"submitter_id": submitter_id, "actor_id": actor_id},
        )
    return None


#: 提交人动作使用的守卫元组（顺序固定：先证明「是本人」）。
require_submitter_gate: Final[tuple[Any, ...]] = (gate_submitter_identity,)


# --------------------------------------------------------------------------------------
# 「先判权限」的动作
# --------------------------------------------------------------------------------------
#: 工单验收标准 #2 是「**非 SOP 负责人执行 accept 返回 403**」。这一点要求权限判定
#: **先于**「当前状态是否允许该动作」：一个普通提交人在 ``submitted``（还没进入评审）时
#: 调 ``accept``，如果先判流转合法性就会得到 409，验收标准 #2 就永远测不出来。
#: 因此对这些动作，状态机在「动作不存在于当前状态」时，只要调用人**不满足该动作的角色
#: 要求**，就返回 403 而不是 409。理由也站得住：403 是更粗的拒绝，不需要向无权者
#: 透露当前状态允许哪些动作。
#:
#: 注意作用范围——它只影响「无权者试图做一个受限动作」这一种情形：
#:   * 有权限的人做非法流转 → 仍然是 409（验收标准 #1）；
#:   * 提交人动作（submit/withdraw/resubmit）不在此列，越权与非法流转各归各位。
ROLE_FIRST_ACTIONS: Final[frozenset[str]] = SOP_OWNER_ACTIONS


def role_gate_precedes_state(current: str, action: str, roles: frozenset[str]) -> tuple[str, ...] | None:
    """判断「该动作是否应先按角色拒绝」。

    Parameters
    ----------
    current:
        当前状态（仅用于日志/排查，判定不依赖它）。
    action:
        被尝试的动作。
    roles:
        调用人的角色集合。

    Returns
    -------
    tuple[str, ...] | None
        若该动作属于 :data:`ROLE_FIRST_ACTIONS` 且调用人缺少 ``sop_owner`` 角色，
        返回所需角色元组（供 403 信封使用）；否则返回 ``None``（走正常的 409 判定）。
    """
    del current  # 角色判定与具体状态无关
    if action in ROLE_FIRST_ACTIONS and SOP_OWNER_ROLE not in roles:
        return (SOP_OWNER_ROLE,)
    return None


# --------------------------------------------------------------------------------------
# Payload validator（语义校验 → 422）
# --------------------------------------------------------------------------------------
def validate_schedule(payload: Mapping[str, Any]) -> list[str]:
    """``schedule`` 必须绑定目标版本号（``accepted → scheduled（绑定目标版本号）``）。

    结构层的 ``TransitionRequest`` 已把 ``target_version_no`` 声明为 strict int；
    这里再做一次语义校验，使**机器本身**（不经 HTTP）也拒绝缺版本号的排期。
    """
    value = payload.get("target_version_no")
    if isinstance(value, bool) or not isinstance(value, int):
        return ["schedule 动作必须提供整数 target_version_no（目标版本号）"]
    if value < 1:
        return ["target_version_no 必须为正整数"]
    return []


# --------------------------------------------------------------------------------------
# 状态机
# --------------------------------------------------------------------------------------
#: ``draft`` / ``needs_revision`` 下可修改的字段（「仅 draft 与 needs_revision 可改」）。
EDITABLE_FIELDS: Final[tuple[str, ...]] = (
    "title",
    "body",
    "priority",
    "estimate_fen",
    "template_id",
    "payload",
)

SOP_PROPOSAL: Final[Machine] = Machine(
    name="sop_improvement_proposal",
    states=[
        ("draft", "草稿"),
        ("submitted", "已提交"),
        ("in_review", "评审中"),
        ("accepted", "已采纳"),
        ("rejected", "已否决"),
        ("needs_revision", "需修改"),
        ("scheduled", "已排期"),
        ("released", "已发布"),
        ("withdrawn", "已撤回"),
    ],
    initial_state="draft",
    terminal_states=["rejected", "released", "withdrawn"],
    validators={"schedule": validate_schedule},
    transitions=[
        Transition(
            "draft",
            "submit",
            "submitted",
            required_roles=SOP_SUBMITTER_ROLES,
            guards=require_submitter_gate,
            editable_fields=EDITABLE_FIELDS,
            description="提交人把草稿提交评审",
        ),
        Transition(
            "draft",
            "withdraw",
            "withdrawn",
            required_roles=SOP_SUBMITTER_ROLES,
            guards=require_submitter_gate,
            editable_fields=EDITABLE_FIELDS,
            description="提交人撤回草稿（终态）",
        ),
        Transition(
            "submitted",
            "start_review",
            "in_review",
            required_roles=frozenset({SOP_OWNER_ROLE}),
            guards=(gate_template_ownership,),
            description="该模板的 SOP 负责人开始评审",
        ),
        Transition(
            "submitted",
            "withdraw",
            "withdrawn",
            required_roles=SOP_SUBMITTER_ROLES,
            guards=require_submitter_gate,
            description="提交人撤回已提交的提案（终态）",
        ),
        Transition(
            "in_review",
            "accept",
            "accepted",
            required_roles=frozenset({SOP_OWNER_ROLE}),
            guards=(gate_template_ownership,),
            description="该模板的 SOP 负责人采纳",
        ),
        Transition(
            "in_review",
            "reject",
            "rejected",
            required_roles=frozenset({SOP_OWNER_ROLE}),
            guards=(gate_template_ownership,),
            description="该模板的 SOP 负责人否决（终态）",
        ),
        Transition(
            "in_review",
            "needs_revision",
            "needs_revision",
            required_roles=frozenset({SOP_OWNER_ROLE}),
            guards=(gate_template_ownership,),
            description="该模板的 SOP 负责人退回修改",
        ),
        Transition(
            "needs_revision",
            "resubmit",
            "submitted",
            required_roles=SOP_SUBMITTER_ROLES,
            guards=require_submitter_gate,
            editable_fields=EDITABLE_FIELDS,
            description="提交人按评审意见修改后重新提交",
        ),
        Transition(
            "accepted",
            "schedule",
            "scheduled",
            required_roles=frozenset({SOP_OWNER_ROLE}),
            guards=(gate_template_ownership,),
            description="绑定目标版本号并排期（target_version_no 必填）",
        ),
        Transition(
            "scheduled",
            "release",
            "released",
            required_roles=frozenset({SOP_OWNER_ROLE}),
            guards=(gate_template_ownership,),
            description="目标版本发布后置位（终态）",
        ),
    ],
)

MACHINES: Final[dict[str, Machine]] = {SOP_PROPOSAL.name: SOP_PROPOSAL}

#: Guard 注册表：把机器序列化成 JSON 时用名字引用守卫，再原样还原（``test_fixtures``）。
GUARD_REGISTRY: Final[dict[str, Any]] = {
    "gate_template_ownership": gate_template_ownership,
    "gate_submitter_identity": gate_submitter_identity,
}


def get_machine(name: str) -> Machine:
    """按名字取状态机（未注册时抛出带已知清单的 ``KeyError``）。"""
    try:
        return MACHINES[name]
    except KeyError as exc:  # pragma: no cover - 防御性分支
        raise KeyError(f"unknown machine {name!r}; known: {sorted(MACHINES)}") from exc
