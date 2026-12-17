"""Tests for the agent loop's critical fixes.

L-07 multi-hop, L-08 mixed client/webhook turns, L-10 the messages contract,
L-11 knowledge search as a tool, L-12 argument validation as a gate rather than
a log line, L-13 run budgets, L-14 approval, and L-17 the per-request tool
filter.
"""

import json

import pytest
from sqlmodel import Session, SQLModel, create_engine

from app.models.project import Project
from app.schemas.v1.agent import AgentChatRequest, TenantContext
from app.schemas.v1.project_tool import ProjectToolCreate
from app.services.agent_retrieval_tool import RETRIEVAL_TOOL_NAME
from app.services.agent_service import AgentService
from app.services.project_tool_service import ProjectToolService
from app.services.v2.llm_clients.base import BaseLlmClient, LlmResponse, ToolCall


class ScriptedClient(BaseLlmClient):
    """Returns one scripted turn per call and records what it was offered."""

    def __init__(self, turns: list[tuple[str | None, list[ToolCall] | None]]):
        self.turns = list(turns)
        self.calls: list[dict] = []

    def generate(self, model, system=None, user=None, *, messages=None, json_mode=False, tools=None):
        self.calls.append({"messages": messages, "tools": tools})
        content, tool_calls = self.turns.pop(0) if self.turns else ("done", None)
        return LlmResponse(
            content=content or "",
            model_name=model,
            prompt_system="",
            prompt_user="",
            tool_calls=tool_calls,
            prompt_tokens=10,
            completion_tokens=5,
        )

    def generate_stream(self, model, system, user):
        yield ""


class FakeRetriever:
    def __init__(self, sources):
        self.sources = sources
        self.queries: list[str] = []

    def retrieve(self, query, *, project_id, modality_filter=None, **kwargs):
        self.queries.append(query)

        class _Result:
            pass

        result = _Result()
        result.sources = self.sources
        return result


class _Source:
    def __init__(self, title, content):
        self.title = title
        self.content = content
        self.is_poisoned = False


@pytest.fixture(autouse=True)
def allow_test_webhook_urls(monkeypatch):
    """Registration validates webhook URLs against real DNS; these tests are not about that.

    SSRF validation is covered in tests/test_webhook_security.py.
    """
    monkeypatch.setattr(
        ProjectToolService, "_validate_webhook_url", staticmethod(lambda url: None)
    )


@pytest.fixture
def db_session():
    engine = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


@pytest.fixture
def project(db_session: Session):
    p = Project(name="Loop Proj", api_key="sk_loop", client_key="pk_loop")
    db_session.add(p)
    db_session.commit()
    db_session.refresh(p)
    return p


def _make_tool(session, project, name, **kwargs):
    kwargs.setdefault("execution_mode", "client_delegated")
    kwargs.setdefault("parameters_schema", {"type": "object"})
    return ProjectToolService(session).create_tool(
        project.id,
        ProjectToolCreate(
            name=name, display_name=name, description=f"{name} tool", **kwargs
        ),
    )


# ── L-07 / L-10: the loop takes a second hop ────────────────────────────────


@pytest.mark.asyncio
async def test_server_webhook_tools_chain_in_one_request(db_session, project, monkeypatch):
    """Two dependent lookups complete without the caller round-tripping."""
    _make_tool(
        db_session, project, "lookup_a", execution_mode="server_webhook",
        webhook_url="https://example.test/a", risk_level="read",
    )
    _make_tool(
        db_session, project, "lookup_b", execution_mode="server_webhook",
        webhook_url="https://example.test/b", risk_level="read",
    )

    llm = ScriptedClient(
        [
            (None, [ToolCall(id="1", name="lookup_a", arguments={})]),
            (None, [ToolCall(id="2", name="lookup_b", arguments={})]),
            ("Ali owes 500.", None),
        ]
    )
    service = AgentService(db_session, llm, settings=None)

    async def fake_webhook(tool, arguments, secret_key=None, **kwargs):
        return json.dumps({"tool": tool.name})

    monkeypatch.setattr(service.tool_service, "execute_webhook", fake_webhook)

    result = await service.run_chat(project, AgentChatRequest(message="what does Ali owe"))

    assert result.finish_reason == "stop"
    assert result.message.content == "Ali owes 500."
    assert len(llm.calls) == 3, "the loop must take every hop in one request"


@pytest.mark.asyncio
async def test_tools_are_offered_on_every_hop(db_session, project, monkeypatch):
    """Dropping `tools` on the follow-up call is what made a second call impossible."""
    _make_tool(
        db_session, project, "lookup_a", execution_mode="server_webhook",
        webhook_url="https://example.test/a", risk_level="read",
    )
    llm = ScriptedClient(
        [(None, [ToolCall(id="1", name="lookup_a", arguments={})]), ("done", None)]
    )
    service = AgentService(db_session, llm, settings=None)

    async def fake_webhook(tool, arguments, secret_key=None, **kwargs):
        return "{}"

    monkeypatch.setattr(service.tool_service, "execute_webhook", fake_webhook)
    await service.run_chat(project, AgentChatRequest(message="go"))

    assert all(call["tools"] for call in llm.calls)


@pytest.mark.asyncio
async def test_tool_results_keep_their_message_roles(db_session, project, monkeypatch):
    """Results come back as role='tool' keyed by tool_call_id, not flattened prose."""
    _make_tool(
        db_session, project, "lookup_a", execution_mode="server_webhook",
        webhook_url="https://example.test/a", risk_level="read",
    )
    llm = ScriptedClient(
        [(None, [ToolCall(id="call_1", name="lookup_a", arguments={})]), ("done", None)]
    )
    service = AgentService(db_session, llm, settings=None)

    async def fake_webhook(tool, arguments, secret_key=None, **kwargs):
        return '{"stock": 7}'

    monkeypatch.setattr(service.tool_service, "execute_webhook", fake_webhook)
    await service.run_chat(project, AgentChatRequest(message="stock?"))

    second_turn = llm.calls[1]["messages"]
    roles = [m["role"] for m in second_turn]
    assert roles == ["system", "user", "assistant", "tool"]
    assert second_turn[2]["tool_calls"][0]["id"] == "call_1"
    assert second_turn[3]["tool_call_id"] == "call_1"


# ── L-08: a mixed turn loses nothing and commits nothing prematurely ────────


@pytest.mark.asyncio
async def test_read_webhook_result_is_returned_alongside_client_directive(
    db_session, project, monkeypatch
):
    _make_tool(db_session, project, "client_tool")
    _make_tool(
        db_session, project, "read_hook", execution_mode="server_webhook",
        webhook_url="https://example.test/r", risk_level="read",
    )

    llm = ScriptedClient(
        [
            (
                None,
                [
                    ToolCall(id="c1", name="client_tool", arguments={}),
                    ToolCall(id="w1", name="read_hook", arguments={}),
                ],
            )
        ]
    )
    service = AgentService(db_session, llm, settings=None)

    async def fake_webhook(tool, arguments, secret_key=None, **kwargs):
        return '{"ok": true}'

    monkeypatch.setattr(service.tool_service, "execute_webhook", fake_webhook)
    result = await service.run_chat(project, AgentChatRequest(message="both"))

    assert result.finish_reason == "tool_calls"
    assert [c.function.name for c in result.message.tool_calls] == ["client_tool"]
    # The webhook already ran; its result must travel with the response rather
    # than being silently discarded.
    assert [m.name for m in result.completed_tool_results] == ["read_hook"]
    assert result.completed_tool_results[0].tool_call_id == "w1"


@pytest.mark.asyncio
async def test_write_webhook_is_deferred_when_the_turn_goes_to_the_caller(
    db_session, project, monkeypatch
):
    """A write must not commit against a turn that may never complete."""
    _make_tool(db_session, project, "client_tool")
    _make_tool(
        db_session, project, "write_hook", execution_mode="server_webhook",
        webhook_url="https://example.test/w", risk_level="write",
    )

    llm = ScriptedClient(
        [
            (
                None,
                [
                    ToolCall(id="c1", name="client_tool", arguments={}),
                    ToolCall(id="w1", name="write_hook", arguments={}),
                ],
            )
        ]
    )
    service = AgentService(db_session, llm, settings=None)

    executed = []

    async def fake_webhook(tool, arguments, secret_key=None, **kwargs):
        executed.append(tool.name)
        return "{}"

    monkeypatch.setattr(service.tool_service, "execute_webhook", fake_webhook)
    result = await service.run_chat(project, AgentChatRequest(message="both"))

    assert executed == [], "the write must not have fired"
    assert result.finish_reason == "tool_calls"
    assert [b.name for b in result.blocked_tool_calls] == ["write_hook"]
    assert "deferred" in result.blocked_tool_calls[0].reason


# ── L-12: invalid arguments are refused, then repaired once ─────────────────


@pytest.mark.asyncio
async def test_invalid_arguments_are_not_forwarded(db_session, project):
    _make_tool(
        db_session,
        project,
        "sell",
        parameters_schema={
            "type": "object",
            "properties": {"quantity": {"type": "integer"}},
            "required": ["quantity"],
        },
    )

    llm = ScriptedClient(
        [
            (None, [ToolCall(id="c1", name="sell", arguments={"quantity": "two"})]),
            (None, [ToolCall(id="c2", name="sell", arguments={"quantity": 2})]),
        ]
    )
    service = AgentService(db_session, llm, settings=None)
    result = await service.run_chat(project, AgentChatRequest(message="sell two"))

    # The bad call never reached the caller; the corrected one did.
    assert result.finish_reason == "tool_calls"
    assert result.message.tool_calls[0].id == "c2"
    assert json.loads(result.message.tool_calls[0].function.arguments)["quantity"] == 2


@pytest.mark.asyncio
async def test_repair_is_attempted_only_once(db_session, project):
    _make_tool(
        db_session,
        project,
        "sell",
        parameters_schema={
            "type": "object",
            "properties": {"quantity": {"type": "integer"}},
            "required": ["quantity"],
        },
    )

    bad = [ToolCall(id="c1", name="sell", arguments={"quantity": "two"})]
    llm = ScriptedClient([(None, bad), (None, bad), (None, bad)])
    service = AgentService(db_session, llm, settings=None)
    result = await service.run_chat(project, AgentChatRequest(message="sell two"))

    assert result.finish_reason == "blocked"
    assert len(llm.calls) <= 3, "a second failure must stop, not keep re-asking"


# ── L-13: a runaway loop is bounded ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_budget_stops_an_endless_tool_loop(db_session, project, monkeypatch):
    _make_tool(
        db_session, project, "spin", execution_mode="server_webhook",
        webhook_url="https://example.test/s", risk_level="read",
    )

    class Endless(ScriptedClient):
        def generate(self, model, system=None, user=None, *, messages=None, json_mode=False, tools=None):
            self.calls.append({"messages": messages, "tools": tools})
            return LlmResponse(
                content="",
                model_name=model,
                prompt_system="",
                prompt_user="",
                tool_calls=[ToolCall(id=f"c{len(self.calls)}", name="spin", arguments={})],
            )

    llm = Endless([])
    service = AgentService(db_session, llm, settings=None)

    async def fake_webhook(tool, arguments, secret_key=None, **kwargs):
        return "{}"

    monkeypatch.setattr(service.tool_service, "execute_webhook", fake_webhook)
    result = await service.run_chat(project, AgentChatRequest(message="spin"))

    assert result.finish_reason == "budget_exceeded"
    assert len(llm.calls) <= 9


# ── L-14: destructive calls wait for a human ────────────────────────────────


@pytest.mark.asyncio
async def test_destructive_tool_awaits_approval_then_proceeds(db_session, project):
    _make_tool(db_session, project, "delete_product", risk_level="destructive")

    call = ToolCall(id="d1", name="delete_product", arguments={})
    service = AgentService(db_session, ScriptedClient([(None, [call])]), settings=None)
    held = await service.run_chat(project, AgentChatRequest(message="delete it"))

    assert held.finish_reason == "awaiting_approval"
    assert held.pending_approvals[0].id == "d1"
    assert held.message.tool_calls is None

    service = AgentService(db_session, ScriptedClient([(None, [call])]), settings=None)
    approved = await service.run_chat(
        project,
        AgentChatRequest(message="delete it", approved_tool_call_ids=["d1"]),
    )
    assert approved.finish_reason == "tool_calls"
    assert approved.message.tool_calls[0].id == "d1"


# ── L-17: the caller can narrow the offer ───────────────────────────────────


@pytest.mark.asyncio
async def test_allowed_tools_narrows_what_is_serialized(db_session, project):
    for name in ("alpha", "beta", "gamma"):
        _make_tool(db_session, project, name)

    llm = ScriptedClient([("hi", None)])
    service = AgentService(db_session, llm, settings=None)
    await service.run_chat(
        project, AgentChatRequest(message="hi", allowed_tools=["beta"])
    )

    offered = [t["function"]["name"] for t in llm.calls[0]["tools"]]
    assert offered == ["beta"]


# ── L-11: knowledge search and data tools coexist in one turn ───────────────


@pytest.mark.asyncio
async def test_knowledge_search_runs_in_process_and_composes_with_tools(
    db_session, project
):
    _make_tool(db_session, project, "get_balance")
    retriever = FakeRetriever([_Source("Manual", "Record a partial payment via...")])

    llm = ScriptedClient(
        [
            (
                None,
                [ToolCall(id="k1", name=RETRIEVAL_TOOL_NAME, arguments={"query": "partial payment"})],
            ),
            (None, [ToolCall(id="t1", name="get_balance", arguments={})]),
        ]
    )
    service = AgentService(db_session, llm, settings=None, retriever=retriever)
    result = await service.run_chat(
        project, AgentChatRequest(message="how do I record a partial payment, and Ali's balance?")
    )

    assert retriever.queries == ["partial payment"]
    # The manual was consulted and a data tool was then requested — one
    # conversation covering both, which is the whole point of L-11.
    assert result.finish_reason == "tool_calls"
    assert result.message.tool_calls[0].function.name == "get_balance"
    assert any(m.name == RETRIEVAL_TOOL_NAME for m in result.completed_tool_results)


@pytest.mark.asyncio
async def test_knowledge_tool_absent_without_a_retriever(db_session, project):
    _make_tool(db_session, project, "alpha")
    llm = ScriptedClient([("hi", None)])
    service = AgentService(db_session, llm, settings=None)
    await service.run_chat(project, AgentChatRequest(message="hi"))

    offered = [t["function"]["name"] for t in llm.calls[0]["tools"]]
    assert RETRIEVAL_TOOL_NAME not in offered


# ── telemetry and usage ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_usage_is_reported_for_reconciliation(db_session, project):
    llm = ScriptedClient([("hi", None)])
    service = AgentService(db_session, llm, settings=None)
    result = await service.run_chat(
        project,
        AgentChatRequest(
            message="hi", tenant_context=TenantContext(tenant_id="shop_9")
        ),
    )

    assert result.usage is not None
    assert result.usage.llm_calls == 1
    assert result.usage.prompt_tokens == 10
    assert result.usage.completion_tokens == 5
