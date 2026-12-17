"""Tests for L-04 (one policy evaluator, actually called) and L-05 (permissions
are the interchange format).

The two tool families are evaluated by the same module but not by the same
rules, and that is deliberate: built-ins are role-ranked and provenance-guarded,
custom tools are permission-matched. These tests pin both, and pin that the v4
Burr pipeline's existing behaviour did not change.
"""

import pytest
from sqlmodel import Session, SQLModel, create_engine

from app.models.project import Project
from app.schemas.v1.agent import AgentChatRequest, TenantContext
from app.schemas.v1.project_tool import ProjectToolCreate, ProjectToolUpdate
from app.services.agent_service import AgentService
from app.services.project_tool_service import ProjectToolService
from app.services.v2.llm_clients.base import BaseLlmClient, LlmResponse, ToolCall
from app.tools.policy import (
    PermissionChecker,
    evaluate_builtin_tool,
    evaluate_custom_tool,
    evaluate_tool,
)

# ── L-04: built-in semantics are preserved ──────────────────────────────────


def test_builtin_role_ranking_still_applies():
    assert evaluate_builtin_tool("web_search", "member").allowed
    assert evaluate_builtin_tool("execute_python", "owner").allowed
    # A member cannot run the high-risk built-in.
    decision = evaluate_builtin_tool("execute_python", "member")
    assert decision.denied
    assert "not authorized" in (decision.reason or "")


def test_builtin_provenance_guard_still_applies():
    """A built-in the model chose on its own is refused — the injection guard."""
    assert evaluate_builtin_tool("web_search", "owner", provenance="model").denied


def test_builtin_unknown_tool_denied():
    assert evaluate_builtin_tool("not_a_real_tool", "owner").denied


def test_permission_checker_facade_unchanged():
    """The v4 Burr pipeline calls these; their behaviour must not drift."""
    assert PermissionChecker.check_permission("web_search", "member") is True
    assert PermissionChecker.check_permission("execute_python", "member") is False
    assert PermissionChecker.check_permission("web_search", "owner", "model") is False
    assert PermissionChecker.check_permission("unknown_tool", "owner") is False
    assert PermissionChecker.requires_approval("execute_python") is True
    assert PermissionChecker.requires_approval("web_search") is False
    assert PermissionChecker.requires_approval("unknown_tool") is True


# ── L-05: custom tools match on permissions, never on role rank ─────────────


def test_custom_tool_allowed_when_permission_held():
    decision = evaluate_custom_tool(
        "view_reports_tool",
        required_permission="view_reports",
        permissions={"view_reports"},
    )
    assert decision.allowed


def test_custom_tool_denied_when_permission_missing():
    decision = evaluate_custom_tool(
        "view_reports_tool",
        required_permission="view_reports",
        permissions={"pos_sale"},
    )
    assert decision.denied
    assert "view_reports" in (decision.reason or "")


def test_custom_tool_role_rank_is_irrelevant():
    """An 'owner' role must not substitute for a missing permission.

    This is the L-05 boundary: role rank governs Scrutinize's own resources,
    permissions govern the calling application's end users, and the two must
    never be conflated.
    """
    decision = evaluate_tool(
        "some_custom_tool",
        required_permission="view_reports",
        permissions=set(),
        role="owner",
    )
    assert decision.denied


def test_custom_tool_without_permission_requirement_is_open():
    assert evaluate_custom_tool("list_units", permissions=set()).allowed


def test_no_tenant_context_disables_permission_matching():
    """permissions=None means the caller sent no context — do not filter."""
    decision = evaluate_custom_tool(
        "view_reports_tool", required_permission="view_reports", permissions=None
    )
    assert decision.allowed


def test_destructive_always_requires_approval():
    decision = evaluate_custom_tool(
        "delete_everything", risk_level="destructive", requires_approval=False
    )
    assert decision.requires_approval is True
    assert decision.risk == "destructive"


def test_evaluate_tool_dispatches_by_family():
    """A built-in name goes to the built-in rules even if row policy is passed."""
    assert evaluate_tool("web_search", role="member").allowed
    assert evaluate_tool("web_search", role="member", provenance="model").denied
    # Not a built-in → custom rules.
    assert evaluate_tool("my_tool", permissions=set()).allowed


# ── L-04: the evaluator is actually called by the agent path ────────────────


class ScriptedLlmClient(BaseLlmClient):
    """Emits a fixed tool call first, then plain text for the synthesis call."""

    def __init__(self, tool_calls: list[ToolCall]):
        self._tool_calls = tool_calls
        self.calls = 0

    def generate(self, model, system=None, user=None, *, messages=None, json_mode=False, tools=None):
        self.calls += 1
        return LlmResponse(
            content="I cannot do that." if self.calls > 1 else "",
            model_name=model,
            prompt_system=system or "",
            prompt_user=user or "",
            tool_calls=self._tool_calls if self.calls == 1 else None,
        )

    def generate_stream(self, model, system, user):
        yield ""


@pytest.fixture
def db_session():
    engine = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


@pytest.fixture
def project(db_session: Session):
    p = Project(name="Policy Proj", api_key="sk_policy", client_key="pk_policy")
    db_session.add(p)
    db_session.commit()
    db_session.refresh(p)
    return p


@pytest.mark.asyncio
async def test_denied_tool_call_is_not_emitted(db_session, project):
    """A call the user lacks permission for is dropped, not forwarded."""
    svc = ProjectToolService(db_session)
    svc.create_tool(
        project.id,
        ProjectToolCreate(
            name="delete_product",
            display_name="Delete Product",
            description="Remove a product",
            required_permission="manage_products",
            risk_level="destructive",
            requires_approval=True,
            parameters_schema={"type": "object"},
        ),
    )

    llm = ScriptedLlmClient(
        [ToolCall(id="c1", name="delete_product", arguments={"id": 5})]
    )
    service = AgentService(db_session, llm, settings=None)

    # The tool is offered (permission held) but then denied at the gate by
    # passing a context that lacks it — simulating drift between turns.
    outcome = await service._resolve_tool_calls(
        project=project,
        tool_calls=[ToolCall(id="c1", name="delete_product", arguments={"id": 5})],
        active_tools=svc.get_active_tools(project.id),
        permissions=set(),
        role="salesman",
        approved_ids=set(),
        knowledge_enabled=False,
        project_id=project.id,
        run_id=None,
    )

    assert outcome.client_calls == []
    assert len(outcome.blocked) == 1
    assert outcome.blocked[0].name == "delete_product"
    assert "manage_products" in outcome.blocked[0].reason


@pytest.mark.asyncio
async def test_unregistered_tool_is_denied_not_forwarded(db_session, project):
    """A hallucinated tool name must not reach the caller."""
    llm = ScriptedLlmClient([])
    service = AgentService(db_session, llm, settings=None)

    outcome = await service._resolve_tool_calls(
        project=project,
        tool_calls=[ToolCall(id="c9", name="wire_money", arguments={})],
        active_tools=[],
        permissions={"pos_sale"},
        role="admin",
        approved_ids=set(),
        knowledge_enabled=False,
        project_id=project.id,
        run_id=None,
    )

    assert outcome.client_calls == []
    assert outcome.blocked[0].name == "wire_money"
    assert "not available" in outcome.blocked[0].reason


@pytest.mark.asyncio
async def test_allowed_tool_still_emitted(db_session, project):
    svc = ProjectToolService(db_session)
    svc.create_tool(
        project.id,
        ProjectToolCreate(
            name="list_units",
            display_name="List Units",
            description="List units",
            parameters_schema={"type": "object"},
        ),
    )

    llm = ScriptedLlmClient([])
    service = AgentService(db_session, llm, settings=None)

    outcome = await service._resolve_tool_calls(
        project=project,
        tool_calls=[ToolCall(id="c2", name="list_units", arguments={})],
        active_tools=svc.get_active_tools(project.id),
        permissions=set(),
        role="salesman",
        approved_ids=set(),
        knowledge_enabled=False,
        project_id=project.id,
        run_id=None,
    )

    assert outcome.needs_client
    assert outcome.client_calls[0].function.name == "list_units"
    assert outcome.blocked == []


@pytest.mark.asyncio
async def test_end_to_end_denial_through_run_chat(db_session, project):
    """The gate is reached through the normal entry point, not only directly."""
    svc = ProjectToolService(db_session)
    svc.create_tool(
        project.id,
        ProjectToolCreate(
            name="view_pnl",
            display_name="View P&L",
            description="Financial report",
            required_permission="view_reports",
            parameters_schema={"type": "object"},
        ),
    )

    llm = ScriptedLlmClient([ToolCall(id="c3", name="view_pnl", arguments={})])
    service = AgentService(db_session, llm, settings=None)

    # A user without view_reports: the tool is filtered out of the offer (L-03),
    # so even a model that names it anyway is refused at the gate (L-04).
    result = await service.run_chat(
        project,
        AgentChatRequest(
            message="show me the P&L",
            tenant_context=TenantContext(tenant_id="shop_1", permissions=["pos_sale"]),
        ),
    )

    # The refusal is fed back as a tool result, so the model gets to explain
    # itself and the turn ends normally — with the refusal recorded.
    # Filtered out of the offer by L-03, so the gate sees a name it was not
    # given and refuses it — the two layers agree.
    assert result.message.tool_calls is None
    assert result.blocked_tool_calls[0].name == "view_pnl"
    assert "not available" in result.blocked_tool_calls[0].reason


# ── write-time consistency ──────────────────────────────────────────────────


def test_destructive_tool_forced_to_require_approval(db_session, project):
    svc = ProjectToolService(db_session)
    tool = svc.create_tool(
        project.id,
        ProjectToolCreate(
            name="drop_table",
            display_name="Drop Table",
            description="Dangerous",
            risk_level="destructive",
            requires_approval=False,  # deliberately inconsistent
            parameters_schema={"type": "object"},
        ),
    )
    assert tool.requires_approval is True


def test_raising_risk_on_update_raises_approval(db_session, project):
    svc = ProjectToolService(db_session)
    tool = svc.create_tool(
        project.id,
        ProjectToolCreate(
            name="edit_thing",
            display_name="Edit Thing",
            description="Edits",
            risk_level="read",
            parameters_schema={"type": "object"},
        ),
    )
    assert tool.requires_approval is False

    updated = svc.update_tool(
        project.id, tool.id, ProjectToolUpdate(risk_level="destructive")
    )
    assert updated.requires_approval is True


def test_defaults_are_safe_for_existing_tools(db_session, project):
    svc = ProjectToolService(db_session)
    tool = svc.create_tool(
        project.id,
        ProjectToolCreate(
            name="plain_tool",
            display_name="Plain",
            description="No policy declared",
            parameters_schema={"type": "object"},
        ),
    )
    assert tool.risk_level == "read"
    assert tool.requires_approval is False
    assert tool.required_permission is None
