"""Single source of truth for tool policy — built-in and custom alike.

Before this module was generalized, policy existed only as a hardcoded map of
four built-in tool names. A project's custom tools could not be described by it
at all, so `check_permission` returned False for every one of them and nothing
in the agent path ever called it (limitation L-04).

Two families of tool are evaluated here, and they legitimately differ:

**Built-in tools** (`web_search`, `generate_pdf`, …) are ranked by *role* and
guarded by *provenance* — a tool the model asked for on its own is refused,
which is what stops retrieved text from talking the pipeline into running code.
That behaviour is unchanged; the v4 Burr pipeline depends on it.

**Custom project tools** are matched on *permissions*, never on role rank
(limitation L-05). Roles and permissions are different shapes: a calling
application's RBAC is permission-based, while Scrutinize's own membership model
is a two-level rank. Forcing one onto the other loses information in both
directions, so permissions are the interchange format and the caller expands its
roles into a flat permission list before sending. `ProjectMember.role` continues
to govern Scrutinize's *own* resources and is deliberately not consulted here.
"""

from dataclasses import dataclass
from typing import Literal

RiskLevel = Literal["low", "medium", "high"]

# Risk vocabulary used by ProjectTool rows, describing what a tool does to the
# world. Built-in policies below still use low/medium/high and are mapped onto
# this scale, so callers only ever reason about one set of values.
ToolRisk = Literal["read", "write", "destructive"]

_BUILTIN_RISK_TO_TOOL_RISK: dict[str, str] = {
    "low": "read",
    "medium": "write",
    "high": "destructive",
}

# Policy for the built-in tools. This is a *fallback for built-ins only* — a
# custom tool carries its own policy on its row and never appears here.
TOOL_POLICIES = {
    "web_search": {"risk_level": "low", "required_role": "member"},
    "generate_pdf": {"risk_level": "medium", "required_role": "member"},
    "generate_flowchart": {"risk_level": "medium", "required_role": "member"},
    "execute_python": {"risk_level": "high", "required_role": "owner"},
}

# Applies to built-in tools only. Custom tools are permission-matched instead.
_ROLE_HIERARCHY = {"owner": 2, "member": 1}


@dataclass(frozen=True)
class ToolPolicyDecision:
    """The outcome of evaluating one tool against one caller."""

    allowed: bool
    requires_approval: bool
    risk: str
    reason: str | None = None

    @property
    def denied(self) -> bool:
        return not self.allowed


def evaluate_builtin_tool(
    tool_name: str, user_role: str, provenance: str = "user"
) -> ToolPolicyDecision:
    """Evaluate one of the four built-in tools.

    Preserves the original semantics exactly: unknown tools are denied, a tool
    the model selected on its own (`provenance != "user"`) is denied, and access
    is ranked by role.
    """
    if provenance != "user":
        return ToolPolicyDecision(
            allowed=False,
            requires_approval=True,
            risk="destructive",
            reason=(
                f"Tool '{tool_name}' was not requested by the user "
                "(provenance is not trusted)."
            ),
        )

    policy = TOOL_POLICIES.get(tool_name)
    if not policy:
        # Deny unknown tools by default — a name we have no policy for is a
        # name we cannot reason about.
        return ToolPolicyDecision(
            allowed=False,
            requires_approval=True,
            risk="destructive",
            reason=f"No policy is defined for tool '{tool_name}'.",
        )

    risk = _BUILTIN_RISK_TO_TOOL_RISK.get(str(policy["risk_level"]), "destructive")
    required_role = str(policy["required_role"])
    user_rank = _ROLE_HIERARCHY.get(user_role, 0)
    required_rank = _ROLE_HIERARCHY.get(required_role, 1)

    if user_rank < required_rank:
        return ToolPolicyDecision(
            allowed=False,
            requires_approval=policy["risk_level"] == "high",
            risk=risk,
            reason=(
                f"Role '{user_role}' is not authorized to run '{tool_name}' "
                f"(requires '{required_role}')."
            ),
        )

    return ToolPolicyDecision(
        allowed=True,
        requires_approval=policy["risk_level"] == "high",
        risk=risk,
    )


def evaluate_custom_tool(
    tool_name: str,
    *,
    risk_level: str | None = None,
    required_permission: str | None = None,
    requires_approval: bool = False,
    permissions: set[str] | None = None,
) -> ToolPolicyDecision:
    """Evaluate a project-registered custom tool against the caller's permissions.

    ``permissions`` of None means the caller sent no tenant context, so no
    permission filtering applies — consistent with `get_active_tools`. An empty
    set is different and meaningful: a caller who holds nothing may still use
    tools that require nothing.

    Note this is **not** a security boundary. It stops the engine emitting a
    call the calling application would refuse, which saves a wasted turn and
    stops the agent promising what the user cannot do. Authorization itself
    stays in the calling application, which re-checks on execution.
    """
    risk = risk_level if risk_level in ("read", "write", "destructive") else "read"

    # A destructive tool always needs approval regardless of how the row was
    # written; the database constraint says the same thing, and agreeing here
    # means a stale row cannot quietly widen what is allowed.
    approval = bool(requires_approval) or risk == "destructive"

    if required_permission and permissions is not None:
        if required_permission not in permissions:
            return ToolPolicyDecision(
                allowed=False,
                requires_approval=approval,
                risk=risk,
                reason=(
                    f"Tool '{tool_name}' requires the '{required_permission}' "
                    "permission, which this user does not have."
                ),
            )

    return ToolPolicyDecision(allowed=True, requires_approval=approval, risk=risk)


def evaluate_tool(
    tool_name: str,
    *,
    risk_level: str | None = None,
    required_permission: str | None = None,
    requires_approval: bool = False,
    permissions: set[str] | None = None,
    role: str | None = None,
    provenance: str = "user",
) -> ToolPolicyDecision:
    """Evaluate any tool, dispatching to the right family.

    A name present in `TOOL_POLICIES` is a built-in and keeps role-ranked,
    provenance-guarded semantics. Everything else is a custom tool and is
    evaluated against its own row.
    """
    if tool_name in TOOL_POLICIES:
        return evaluate_builtin_tool(tool_name, role or "member", provenance)
    return evaluate_custom_tool(
        tool_name,
        risk_level=risk_level,
        required_permission=required_permission,
        requires_approval=requires_approval,
        permissions=permissions,
    )


class PermissionChecker:
    """Backwards-compatible facade over the evaluator.

    The v4 Burr pipeline calls these two methods; they now delegate rather than
    holding their own copy of the rules, so there is a single place where policy
    is decided.
    """

    @staticmethod
    def check_permission(tool_name: str, user_role: str, provenance: str = "user") -> bool:
        """Deterministically check if a user with a given role may run a tool."""
        return evaluate_builtin_tool(tool_name, user_role, provenance).allowed

    @staticmethod
    def requires_approval(tool_name: str) -> bool:
        """Check if executing the tool requires explicit human approval."""
        policy = TOOL_POLICIES.get(tool_name)
        if not policy:
            return True  # Require approval for unknown tools by default.
        return policy["risk_level"] == "high"
