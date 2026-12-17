"""Tests for L-02 (tenant context) and L-03 (permission-aware tool selection).

The filter is a selection optimization, not a security boundary — these tests
pin the *offering* behaviour only. Authorization remains the calling
application's responsibility and is re-checked at execution time.
"""

import pytest
from sqlmodel import Session, SQLModel, create_engine

from app.models.project import Project
from app.schemas.v1.agent import AgentChatRequest, TenantContext
from app.schemas.v1.project_tool import ProjectToolCreate
from app.services.agent_service import AgentService
from app.services.project_tool_service import ProjectToolService
from app.services.v2.llm_clients.base import BaseLlmClient, LlmResponse


class RecordingLlmClient(BaseLlmClient):
    """Captures the tool list it was offered so the shortlist can be asserted."""

    def __init__(self):
        self.offered_tools = None

    def generate(self, model, system=None, user=None, *, messages=None, json_mode=False, tools=None):
        self.offered_tools = tools
        return LlmResponse(
            content="ok", model_name=model, prompt_system=system, prompt_user=user
        )

    def generate_stream(self, model, system, user):
        yield "ok"


@pytest.fixture
def db_session():
    engine = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


@pytest.fixture
def project_with_tools(db_session: Session):
    project = Project(name="Perm Proj", api_key="sk_perm", client_key="pk_perm")
    db_session.add(project)
    db_session.commit()

    svc = ProjectToolService(db_session)
    svc.create_tool(
        project.id,
        ProjectToolCreate(
            name="list_products",
            display_name="List Products",
            description="Read the catalogue",
            required_permission=None,  # available to everyone
            parameters_schema={"type": "object"},
        ),
    )
    svc.create_tool(
        project.id,
        ProjectToolCreate(
            name="view_reports",
            display_name="View Reports",
            description="Read financial reports",
            required_permission="view_reports",
            parameters_schema={"type": "object"},
        ),
    )
    svc.create_tool(
        project.id,
        ProjectToolCreate(
            name="delete_product",
            display_name="Delete Product",
            description="Remove a product",
            required_permission="manage_products",
            parameters_schema={"type": "object"},
        ),
    )
    return project


def _offered_names(llm: RecordingLlmClient) -> set[str]:
    return {t["function"]["name"] for t in (llm.offered_tools or [])}


@pytest.mark.asyncio
async def test_no_tenant_context_offers_every_enabled_tool(db_session, project_with_tools):
    """Backwards compatibility: callers that send no context are unaffected."""
    llm = RecordingLlmClient()
    service = AgentService(db_session, llm, settings=None)

    await service.run_chat(project_with_tools, AgentChatRequest(message="hi"))

    assert _offered_names(llm) == {"list_products", "view_reports", "delete_product"}


@pytest.mark.asyncio
async def test_tools_are_narrowed_to_held_permissions(db_session, project_with_tools):
    llm = RecordingLlmClient()
    service = AgentService(db_session, llm, settings=None)

    await service.run_chat(
        project_with_tools,
        AgentChatRequest(
            message="show me the reports",
            tenant_context=TenantContext(
                tenant_id="shop_42", user_id="u1", permissions=["view_reports"]
            ),
        ),
    )

    # Unrestricted tool plus the one permission held; the destructive tool is hidden.
    assert _offered_names(llm) == {"list_products", "view_reports"}


@pytest.mark.asyncio
async def test_empty_permissions_still_offers_unrestricted_tools(db_session, project_with_tools):
    """An empty list is meaningful and different from no context at all."""
    llm = RecordingLlmClient()
    service = AgentService(db_session, llm, settings=None)

    await service.run_chat(
        project_with_tools,
        AgentChatRequest(
            message="hi",
            tenant_context=TenantContext(tenant_id="shop_42", permissions=[]),
        ),
    )

    assert _offered_names(llm) == {"list_products"}


def test_service_level_filtering(db_session, project_with_tools):
    svc = ProjectToolService(db_session)

    assert len(svc.get_active_tools(project_with_tools.id)) == 3
    assert len(svc.get_active_tools(project_with_tools.id, permissions=None)) == 3

    narrowed = svc.get_active_tools(
        project_with_tools.id, permissions={"manage_products"}
    )
    assert {t.name for t in narrowed} == {"list_products", "delete_product"}


def test_tenant_context_defaults():
    ctx = TenantContext(tenant_id="shop_1")
    assert ctx.permissions == []
    assert ctx.locale == "en"
    assert ctx.timezone == "UTC"
    assert ctx.currency == "USD"
    assert ctx.attributes == {}
    assert ctx.user_id is None
    assert ctx.role is None
