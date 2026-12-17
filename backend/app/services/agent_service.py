import json
import logging
from uuid import UUID

from fastapi.concurrency import run_in_threadpool
from sqlmodel import Session

from app.core.config import Settings
from app.models.project import Project
from app.models.project_tool import ProjectTool
from app.schemas.v1.agent import (
    AgentChatRequest,
    AgentChatResponse,
    AgentFunctionCall,
    AgentMessage,
    AgentUsage,
    BlockedToolCall,
    FunctionDetail,
)
from app.services.agent_retrieval_tool import (
    RETRIEVAL_TOOL,
    RETRIEVAL_TOOL_NAME,
    run_retrieval_tool,
)
from app.services.project_tool_service import ProjectToolService
from app.services.v2.llm_clients import BaseLlmClient, LlmResponse, ToolCall
from app.services.v2.pipeline_logger import PipelineLogger
from app.services.v4.run_budget import BudgetExceededError, RunBudget
from app.services.v5.cost_model import estimate_cost
from app.tools.policy import evaluate_tool

logger = logging.getLogger(__name__)

DEFAULT_AGENT_SYSTEM_PROMPT = (
    "You are Scrutinize Intelligent Agent. You have access to custom project tools. "
    "When a user query requires executing an external tool or fetching live data, "
    "call the appropriate tool with precise JSON arguments. "
    "If no tool call is needed, answer directly and concisely."
)

# One repair round-trip, then stop. A second failure means the schema or the
# tool's description is wrong, and re-asking just burns tokens on the same
# mistake. A rising repair rate on one tool is the clearest signal its schema
# needs better descriptions.
MAX_ARGUMENT_REPAIRS = 1


class _ToolOutcome:
    """What one turn's worth of tool calls resolved to."""

    def __init__(self) -> None:
        self.client_calls: list[AgentFunctionCall] = []
        self.pending_approvals: list[AgentFunctionCall] = []
        self.completed: list[AgentMessage] = []
        self.blocked: list[BlockedToolCall] = []
        self.repair_requested = False

    @property
    def needs_client(self) -> bool:
        return bool(self.client_calls)

    @property
    def needs_approval(self) -> bool:
        return bool(self.pending_approvals)


class AgentService:
    """Agentic decision engine: selects tools, executes what it can, and loops until done."""

    def __init__(
        self,
        session: Session,
        llm_client: BaseLlmClient,
        settings: Settings,
        retriever=None,
        pipeline_logger: PipelineLogger | None = None,
    ):
        self.session = session
        self.llm_client = llm_client
        self.settings = settings
        self.retriever = retriever
        self.tool_service = ProjectToolService(session)
        self.logger = pipeline_logger or PipelineLogger()

    # ---------------------------------------------------------------- setup

    def _resolve_model(self, project: Project, requested: str | None) -> str:
        """Resolve the model for this run, most specific source first.

        The previous implementation sniffed `Settings` for a field that does not
        exist, so it always fell through to a hardcoded literal and a
        misconfiguration was invisible.
        """
        default = getattr(self.settings, "agent_model", None) or "gpt-4o-mini"

        if requested:
            allowlist = getattr(self.settings, "agent_model_allowlist", None) or [default]
            if requested not in allowlist:
                raise ValueError(f"Model '{requested}' is not permitted.")
            return requested

        if project.settings and isinstance(project.settings, dict):
            override = project.settings.get("agent_model") or project.settings.get("decision_model")
            if override:
                return override

        return default

    def _build_budget(self, project: Project) -> RunBudget:
        """Agent ceilings, with per-project overrides.

        A loop the model steers needs far tighter limits than a RAG run: the
        failure mode is a runaway bill, not a slow answer.
        """
        budget = RunBudget(
            max_llm_calls=getattr(self.settings, "agent_budget_max_llm_calls", 8),
            max_tools=getattr(self.settings, "agent_budget_max_tools", 12),
            max_input_tokens=getattr(self.settings, "agent_budget_max_input_tokens", 120_000),
            max_cost_usd=getattr(self.settings, "agent_budget_max_cost_usd", 0.25),
        )
        if project.settings and isinstance(project.settings, dict):
            overrides = project.settings.get("agent_budget") or {}
            for key, value in overrides.items():
                if key.startswith("max_") and hasattr(budget, key):
                    setattr(budget, key, value)
        return budget

    def _system_prompt(self, project: Project) -> str:
        if project.settings and isinstance(project.settings, dict):
            overrides = project.settings.get("system_prompt_overrides", {})
            if overrides.get("agent"):
                return overrides["agent"]
        return DEFAULT_AGENT_SYSTEM_PROMPT

    def _select_tools(
        self,
        project: Project,
        req: AgentChatRequest,
        permissions: set[str] | None,
    ) -> tuple[list[ProjectTool], list[dict] | None]:
        if not req.enable_custom_tools:
            active: list[ProjectTool] = []
        else:
            active = self.tool_service.get_active_tools(project.id, permissions=permissions)
            if req.allowed_tools is not None:
                allow = set(req.allowed_tools)
                active = [t for t in active if t.name in allow]

        serialized = [self.tool_service.to_openai_tool(t) for t in active]

        knowledge_available = self.retriever is not None and req.enable_knowledge_search
        if knowledge_available and (
            req.allowed_tools is None or RETRIEVAL_TOOL_NAME in set(req.allowed_tools)
        ):
            serialized.append(RETRIEVAL_TOOL)

        return active, (serialized or None)

    @staticmethod
    def _build_messages(req: AgentChatRequest, system_prompt: str) -> list[dict]:
        """Build the OpenAI message array for this turn.

        The caller owns the transcript and resends it, which keeps this service
        stateless and — more importantly — keeps the audit trail for whatever
        the agent did in the caller's own database rather than here.
        """
        messages: list[dict] = [{"role": "system", "content": system_prompt}]

        for msg in req.messages or []:
            if msg.role == "system":
                continue
            entry: dict = {"role": msg.role}
            if msg.content is not None:
                entry["content"] = msg.content
            if msg.tool_calls:
                entry["tool_calls"] = [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.function.name,
                            "arguments": tc.function.arguments,
                        },
                    }
                    for tc in msg.tool_calls
                ]
            if msg.tool_call_id:
                entry["tool_call_id"] = msg.tool_call_id
            if msg.name:
                entry["name"] = msg.name
            messages.append(entry)

        if req.message:
            messages.append({"role": "user", "content": req.message})

        return messages

    # ----------------------------------------------------------------- loop

    async def run_chat(self, project: Project, req: AgentChatRequest) -> AgentChatResponse:
        ctx = req.tenant_context
        permissions = set(ctx.permissions) if ctx is not None else None
        role = ctx.role if ctx is not None else None

        try:
            model_name = self._resolve_model(project, req.model)
        except ValueError as exc:
            return AgentChatResponse(
                finish_reason="blocked",
                message=AgentMessage(role="assistant", content=str(exc)),
                conversation_id=req.conversation_id,
            )

        active_tools, openai_tools = self._select_tools(project, req, permissions)
        knowledge_enabled = any(
            t.get("function", {}).get("name") == RETRIEVAL_TOOL_NAME
            for t in (openai_tools or [])
        )
        system_prompt = self._system_prompt(project)
        messages = self._build_messages(req, system_prompt)
        budget = self._build_budget(project)

        run_id = self.logger.start_run(
            query=req.message or "",
            modality_filter=None,
            conversation_context=req.conversation_id,
            project_id=project.id,
            tenant_id=ctx.tenant_id if ctx else None,
            external_user_id=ctx.user_id if ctx else None,
        )

        usage = AgentUsage(model=model_name)
        cost_known = True
        blocked: list[BlockedToolCall] = []
        completed: list[AgentMessage] = []
        repairs = 0

        try:
            while True:
                budget.llm_calls += 1
                budget.check()

                # The LLM client is synchronous. Called directly from this async
                # handler it would block the event loop for the whole multi-second
                # round trip, starving every other request on the worker —
                # including the health check the platform uses to decide whether
                # to cycle the machine mid-conversation.
                llm_resp: LlmResponse = await run_in_threadpool(
                    self.llm_client.generate,
                    model=model_name,
                    messages=messages,
                    tools=openai_tools,
                )

                step_cost = self._record_usage(usage, llm_resp)
                if step_cost is None:
                    cost_known = False
                else:
                    budget.cost_usd += step_cost
                budget.input_tokens += llm_resp.prompt_tokens

                self._log_turn(run_id, usage.llm_calls, llm_resp, step_cost)

                if not llm_resp.tool_calls:
                    return self._finish(
                        run_id,
                        "stop",
                        llm_resp.content,
                        req,
                        usage,
                        cost_known,
                        blocked,
                        completed,
                    )

                messages.append(self._assistant_message(llm_resp))

                outcome = await self._resolve_tool_calls(
                    project=project,
                    tool_calls=llm_resp.tool_calls,
                    active_tools=active_tools,
                    permissions=permissions,
                    role=role,
                    approved_ids=set(req.approved_tool_call_ids),
                    knowledge_enabled=knowledge_enabled,
                    project_id=project.id,
                    run_id=run_id,
                )

                blocked.extend(outcome.blocked)
                completed.extend(outcome.completed)
                budget.tools += len(llm_resp.tool_calls)

                if outcome.repair_requested:
                    repairs += 1
                    if repairs > MAX_ARGUMENT_REPAIRS:
                        return self._finish(
                            run_id,
                            "blocked",
                            "The tool arguments could not be corrected. Nothing was executed.",
                            req,
                            usage,
                            cost_known,
                            blocked,
                            completed,
                        )

                if outcome.needs_approval:
                    return self._finish(
                        run_id,
                        "awaiting_approval",
                        llm_resp.content,
                        req,
                        usage,
                        cost_known,
                        blocked,
                        completed,
                        pending_approvals=outcome.pending_approvals,
                    )

                if outcome.needs_client:
                    # The loop for caller-executed tools is distributed across
                    # HTTP requests: hand the directive back and resume when the
                    # results arrive with the transcript.
                    return self._finish(
                        run_id,
                        "tool_calls",
                        llm_resp.content,
                        req,
                        usage,
                        cost_known,
                        blocked,
                        completed,
                        client_calls=outcome.client_calls,
                    )

                # Everything resolved server-side, so feed the results back and
                # let the model take its next hop in this same request.
                messages.extend(self._tool_result_messages(outcome.completed))

        except BudgetExceededError as exc:
            logger.warning("Agent run %s hit a budget ceiling: %s", run_id, exc)
            return self._finish(
                run_id,
                "budget_exceeded",
                "This request grew too large to complete. Please try a narrower question.",
                req,
                usage,
                cost_known,
                blocked,
                completed,
            )

    # ------------------------------------------------------- tool execution

    async def _resolve_tool_calls(
        self,
        *,
        project: Project,
        tool_calls: list[ToolCall],
        active_tools: list[ProjectTool],
        permissions: set[str] | None,
        role: str | None,
        approved_ids: set[str],
        knowledge_enabled: bool,
        project_id: UUID,
        run_id,
    ) -> _ToolOutcome:
        tools_by_name = {t.name: t for t in active_tools}
        outcome = _ToolOutcome()

        webhook_calls: list[tuple[ToolCall, ProjectTool]] = []

        for tc in tool_calls:
            if tc.name == RETRIEVAL_TOOL_NAME:
                if not knowledge_enabled:
                    outcome.blocked.append(
                        self._blocked_call(tc, "Knowledge search is not available.", "read")
                    )
                    continue
                content = await run_in_threadpool(
                    run_retrieval_tool, self.retriever, project_id, tc.arguments
                )
                outcome.completed.append(
                    AgentMessage(
                        role="tool", tool_call_id=tc.id, name=tc.name, content=content
                    )
                )
                self.logger.log_step(
                    run_id,
                    step_type="tool_execution",
                    model_name=tc.name,
                    structured_output={"tool": tc.name, "mode": "knowledge_search"},
                )
                continue

            tool = tools_by_name.get(tc.name)
            if tool is None:
                # Either a hallucinated name, or a real tool this user was not
                # offered. Both have no policy to evaluate against here, so both
                # are denied — and the wording does not distinguish them, so a
                # refusal does not confirm which tools exist.
                outcome.blocked.append(
                    self._blocked_call(
                        tc,
                        f"Tool '{tc.name}' is not available for this request.",
                        "destructive",
                    )
                )
                continue

            decision = evaluate_tool(
                tc.name,
                risk_level=tool.risk_level,
                required_permission=tool.required_permission,
                requires_approval=tool.requires_approval,
                permissions=permissions,
                role=role,
            )
            if decision.denied:
                logger.info("Tool call '%s' denied by policy: %s", tc.name, decision.reason)
                outcome.blocked.append(
                    self._blocked_call(
                        tc, decision.reason or "Denied by policy.", decision.risk
                    )
                )
                continue

            # Invalid arguments are refused, not forwarded. Validation that only
            # logs is not validation: a hallucinated `{"quantity": "two"}` would
            # otherwise reach the caller's checkout endpoint.
            try:
                self.tool_service.validate_arguments(tool, tc.arguments)
            except ValueError as err:
                logger.info("Tool call '%s' failed argument validation: %s", tc.name, err)
                outcome.repair_requested = True
                outcome.completed.append(
                    AgentMessage(
                        role="tool",
                        tool_call_id=tc.id,
                        name=tc.name,
                        content=json.dumps(
                            {
                                "error": "invalid_arguments",
                                "detail": str(err),
                                "instruction": "Correct the arguments and call the tool again.",
                            }
                        ),
                    )
                )
                continue

            if decision.requires_approval and tc.id not in approved_ids:
                outcome.pending_approvals.append(self._function_call(tc))
                continue

            if tool.execution_mode == "server_webhook":
                webhook_calls.append((tc, tool))
            else:
                outcome.client_calls.append(self._function_call(tc))

        # Side effects are committed only once the shape of the response is
        # known. Running webhooks first and then discovering the turn must be
        # handed to the caller is how a write gets executed, its result thrown
        # away, and the same write then requested again.
        for tc, tool in webhook_calls:
            deferrable = tool.risk_level != "read"
            if deferrable and (outcome.needs_client or outcome.needs_approval):
                outcome.blocked.append(
                    self._blocked_call(
                        tc,
                        (
                            f"'{tc.name}' was deferred: this turn also needs work done by the "
                            "caller, and a write must not run against a turn that may not "
                            "complete. Request it again once the other results are in."
                        ),
                        tool.risk_level,
                    )
                )
                continue

            output = await self.tool_service.execute_webhook(
                tool=tool, arguments=tc.arguments, secret_key=project.api_key
            )
            outcome.completed.append(
                AgentMessage(role="tool", tool_call_id=tc.id, name=tc.name, content=output)
            )
            self.logger.log_step(
                run_id,
                step_type="tool_execution",
                model_name=tc.name,
                structured_output={"tool": tc.name, "mode": "server_webhook"},
            )

        # Refusals go back to the model as tool results so it can tell the user
        # what it cannot do, instead of silently stalling on a missing answer.
        for item in outcome.blocked:
            outcome.completed.append(
                AgentMessage(
                    role="tool",
                    tool_call_id=item.id,
                    name=item.name,
                    content=json.dumps({"error": "refused", "detail": item.reason}),
                )
            )

        return outcome

    # -------------------------------------------------------------- helpers

    @staticmethod
    def _function_call(tc: ToolCall) -> AgentFunctionCall:
        return AgentFunctionCall(
            id=tc.id,
            type="function",
            function=FunctionDetail(name=tc.name, arguments=json.dumps(tc.arguments)),
        )

    @staticmethod
    def _blocked_call(tc: ToolCall, reason: str, risk: str) -> BlockedToolCall:
        return BlockedToolCall(
            id=tc.id,
            name=tc.name,
            arguments=json.dumps(tc.arguments),
            reason=reason,
            risk=risk,
        )

    @staticmethod
    def _assistant_message(resp: LlmResponse) -> dict:
        return {
            "role": "assistant",
            "content": resp.content or None,
            "tool_calls": [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.name, "arguments": json.dumps(tc.arguments)},
                }
                for tc in (resp.tool_calls or [])
            ],
        }

    @staticmethod
    def _tool_result_messages(results: list[AgentMessage]) -> list[dict]:
        return [
            {
                "role": "tool",
                "tool_call_id": m.tool_call_id,
                "name": m.name,
                "content": m.content or "",
            }
            for m in results
        ]

    @staticmethod
    def _record_usage(usage: AgentUsage, resp: LlmResponse) -> float | None:
        usage.llm_calls += 1
        usage.prompt_tokens += resp.prompt_tokens
        usage.completion_tokens += resp.completion_tokens
        usage.cached_tokens += resp.cached_tokens
        cost = estimate_cost(
            resp.model_name,
            {
                "prompt_tokens": resp.prompt_tokens,
                "completion_tokens": resp.completion_tokens,
                "cached_tokens": resp.cached_tokens,
            },
        )
        if cost is None:
            return None
        usage.cost_usd = (usage.cost_usd or 0.0) + float(cost)
        return float(cost)

    def _log_turn(self, run_id, attempt: int, resp: LlmResponse, cost: float | None) -> None:
        self.logger.log_step(
            run_id,
            step_type="agent_turn",
            attempt=attempt,
            model_name=resp.model_name,
            model_output=resp.content,
            raw_thinking=resp.raw_thinking,
            structured_output={
                "tool_calls": [tc.name for tc in (resp.tool_calls or [])],
            },
            latency_ms=resp.latency_ms,
            prompt_tokens=resp.prompt_tokens,
            completion_tokens=resp.completion_tokens,
            cached_tokens=resp.cached_tokens,
            cost_usd=cost,
        )

    def _finish(
        self,
        run_id,
        finish_reason: str,
        content: str | None,
        req: AgentChatRequest,
        usage: AgentUsage,
        cost_known: bool,
        blocked: list[BlockedToolCall],
        completed: list[AgentMessage],
        *,
        client_calls: list[AgentFunctionCall] | None = None,
        pending_approvals: list[AgentFunctionCall] | None = None,
    ) -> AgentChatResponse:
        if not cost_known:
            # An unpriced model in the turn makes the total unknown, which is a
            # different thing from the turn being free.
            usage.cost_usd = None
        usage.tool_calls = len(completed) + len(client_calls or []) + len(pending_approvals or [])

        self.logger.end_run(
            run_id,
            final_route=f"agent:{finish_reason}",
            final_answer=content or "",
            total_cost_usd=usage.cost_usd,
            total_tokens=usage.prompt_tokens + usage.completion_tokens,
            attempts_count=usage.llm_calls,
        )

        return AgentChatResponse(
            finish_reason=finish_reason,
            message=AgentMessage(
                role="assistant", content=content, tool_calls=client_calls or None
            ),
            conversation_id=req.conversation_id,
            blocked_tool_calls=blocked,
            completed_tool_results=completed,
            pending_approvals=pending_approvals or [],
            run_id=str(run_id) if run_id else None,
            usage=usage,
        )
