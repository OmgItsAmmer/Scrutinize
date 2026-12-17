from typing import List, Optional

from pydantic import BaseModel, Field


class FunctionDetail(BaseModel):
    name: str
    arguments: str  # JSON-encoded string or object representation per OpenAI standard


class AgentFunctionCall(BaseModel):
    id: str
    type: str = "function"
    function: FunctionDetail


class AgentMessage(BaseModel):
    role: str
    content: Optional[str] = None
    tool_calls: Optional[List[AgentFunctionCall]] = None
    tool_call_id: Optional[str] = None
    name: Optional[str] = None


class TenantContext(BaseModel):
    """Identity of the end user on whose behalf the calling application is acting.

    Deliberately generic: Scrutinize is an agent engine, not an application, so
    this carries no vocabulary from any single caller. An application maps its
    own concepts onto these fields (a shop, workspace, or account becomes
    ``tenant_id``) and puts anything else in ``attributes``.

    Trust model: this is *asserted by the caller*, so it is exactly as
    trustworthy as the project key that accompanied it — which is the correct
    model, because the caller derives it from a verified session of its own. It
    must never be treated as an authorization decision on its own.
    """

    tenant_id: str = Field(
        ..., description="Caller's tenant identifier — the cost-attribution and isolation key"
    )
    user_id: Optional[str] = Field(default=None, description="End user acting within the tenant")
    role: Optional[str] = Field(default=None, description="Caller-defined role name, opaque to Scrutinize")
    permissions: List[str] = Field(
        default_factory=list,
        description=(
            "Flat permission list. Permissions are the interchange format because every RBAC "
            "model can project onto them; callers expand roles into this list before sending."
        ),
    )
    locale: str = Field(default="en")
    timezone: str = Field(default="UTC", description="IANA timezone, used to resolve relative dates")
    currency: str = Field(default="USD")
    attributes: dict[str, str] = Field(
        default_factory=dict, description="Caller-specific extras, e.g. display names"
    )


class AgentChatRequest(BaseModel):
    message: Optional[str] = Field(default=None, description="User query prompt for initial turn")
    conversation_id: Optional[str] = Field(default=None, description="Optional conversation identifier")
    enable_custom_tools: bool = Field(default=True, description="Whether to enable project-scoped custom tools")
    messages: Optional[List[AgentMessage]] = Field(
        default=None,
        description="Optional full conversation thread or tool result submissions for multi-turn execution",
    )
    tenant_context: Optional[TenantContext] = Field(
        default=None,
        description=(
            "End-user identity within the project. When omitted, no permission filtering is "
            "applied and the full enabled tool set is offered."
        ),
    )
    allowed_tools: Optional[List[str]] = Field(
        default=None,
        description=(
            "Names the caller will allow this turn. None offers every enabled tool. "
            "Serializing a large registry into every prompt is the dominant cost of a turn "
            "and tool-selection accuracy degrades sharply past a few dozen candidates, so a "
            "caller with a large registry should shortlist before calling."
        ),
    )
    enable_knowledge_search: bool = Field(
        default=True,
        description=(
            "Offer the built-in project knowledge search alongside the custom tools, so one "
            "turn can consult ingested documents and call a data tool."
        ),
    )
    approved_tool_call_ids: List[str] = Field(
        default_factory=list,
        description=(
            "Tool call ids a human has approved since the previous turn. Required before a "
            "call needing approval will be emitted."
        ),
    )
    model: Optional[str] = Field(
        default=None, description="Model override, checked against the server's allowlist."
    )


class BlockedToolCall(BaseModel):
    """A tool call the policy evaluator refused before it was emitted.

    Returned so the caller can show the user why nothing happened, and so the
    refusal can be replayed into the next turn's history as a tool result —
    which is what lets the model explain itself rather than silently stalling.
    """

    id: str
    name: str
    arguments: str
    reason: str
    risk: str


class AgentUsage(BaseModel):
    """What the turn consumed. The caller bills from its own ledger; this reconciles it."""

    llm_calls: int = 0
    tool_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    cost_usd: Optional[float] = Field(
        default=None,
        description="None means at least one model in the turn has no configured price, not that it was free.",
    )
    model: Optional[str] = None


class AgentChatResponse(BaseModel):
    finish_reason: str = Field(
        ...,
        description=(
            "'stop' — final answer. 'tool_calls' — the caller must execute message.tool_calls "
            "and send the results back. 'awaiting_approval' — a human must approve "
            "pending_approvals first. 'blocked' — everything the model asked for was refused. "
            "'budget_exceeded' — the run hit a ceiling."
        ),
    )
    message: AgentMessage
    conversation_id: Optional[str] = None
    blocked_tool_calls: List[BlockedToolCall] = Field(
        default_factory=list,
        description="Tool calls dropped by policy. Empty on an unrestricted turn.",
    )
    completed_tool_results: List[AgentMessage] = Field(
        default_factory=list,
        description=(
            "Results of calls Scrutinize already executed this turn, as role='tool' messages. "
            "The caller executes only what is in message.tool_calls and resends both sets, so "
            "work already done is neither lost nor repeated."
        ),
    )
    pending_approvals: List[AgentFunctionCall] = Field(
        default_factory=list,
        description="Calls held back until a human approves them; resend their ids in approved_tool_call_ids.",
    )
    run_id: Optional[str] = Field(
        default=None, description="Telemetry run identifier — the join key for cost reconciliation."
    )
    usage: Optional[AgentUsage] = None
