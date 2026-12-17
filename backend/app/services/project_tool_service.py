import hmac
import hashlib
import json
import logging
import os
import time
from datetime import UTC, datetime
from urllib.parse import urlparse, urlunparse
from uuid import UUID

import httpx
import jsonschema
from fastapi import HTTPException
from sqlmodel import Session, select

from app.models.project_tool import ProjectTool
from app.schemas.v1.project_tool import ProjectToolCreate, ProjectToolUpdate
from app.services.webhook_security import (
    REDACTED,
    WebhookSecurityError,
    decrypt_headers,
    encrypt_headers,
    resolve_header_value,
    resolve_webhook_host,
)

logger = logging.getLogger(__name__)

# Receivers reject a signature older than this. Signing the timestamp together
# with the body is what stops a captured request being replayed forever.
WEBHOOK_SIGNATURE_TOLERANCE_S = 300


class ProjectToolService:
    """Service layer for project custom tool management and execution."""

    def __init__(self, session: Session):
        self.session = session

    @staticmethod
    def validate_schema(schema: dict) -> None:
        """Verify that parameters_schema is a valid JSON schema."""
        if not isinstance(schema, dict):
            raise HTTPException(status_code=400, detail="parameters_schema must be a valid JSON object.")
        try:
            jsonschema.Draft202012Validator.check_schema(schema)
        except jsonschema.SchemaError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid JSON Schema for tool parameters: {exc.message}")

    @staticmethod
    def _validate_webhook_url(url: str | None) -> None:
        """Reject a webhook URL that points anywhere but the public internet.

        Checked here as well as at dispatch: registration should fail loudly and
        immediately, and the dispatch-time check exists only because DNS can
        change in between.
        """
        if not url:
            return
        allow_http = os.environ.get("ENVIRONMENT", "").lower() in ("development", "test", "local")
        try:
            resolve_webhook_host(url, allow_http=allow_http)
        except WebhookSecurityError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @staticmethod
    def _merge_redacted_headers(stored: dict | None, incoming: dict) -> dict:
        """Keep the stored value wherever the caller sent back the redaction placeholder.

        A read returns credentials redacted, so an edit form round-trips
        `***REDACTED***` for any header it did not change. Writing that through
        would replace a live credential with the placeholder — the tool would
        then fail authentication and the secret would be unrecoverable.
        """
        merged = dict(incoming)
        for key, value in incoming.items():
            if value == REDACTED and stored and key in stored:
                merged[key] = stored[key]
        return merged

    @staticmethod
    def _resolve_approval(risk_level: str | None, requires_approval: bool | None) -> bool:
        """A destructive tool always requires approval.

        Enforced here as well as by a database constraint so the two cannot
        drift: registering a destructive tool with approval off is a
        configuration mistake, not a valid state to be honoured.
        """
        if risk_level == "destructive":
            return True
        return bool(requires_approval)

    @staticmethod
    def validate_arguments(tool: ProjectTool, arguments: dict) -> None:
        """Validate LLM generated arguments against tool's parameter JSON Schema."""
        try:
            jsonschema.validate(instance=arguments, schema=tool.parameters_schema)
        except jsonschema.ValidationError as exc:
            raise ValueError(f"Argument validation failed for tool '{tool.name}': {exc.message}")

    def list_tools(self, project_id: UUID) -> list[ProjectTool]:
        statement = select(ProjectTool).where(ProjectTool.project_id == project_id).order_by(ProjectTool.name)
        return list(self.session.exec(statement).all())

    def get_active_tools(
        self, project_id: UUID, permissions: set[str] | None = None
    ) -> list[ProjectTool]:
        """Return enabled tools, optionally narrowed to what the end user may use.

        ``permissions`` of None disables filtering entirely and returns every
        enabled tool — the behaviour for callers that send no tenant context.
        An empty set is meaningful and different: it means a user who holds no
        permissions, who is offered only tools that require none.

        This is an optimization and a UX fix, **not a security boundary**. It
        stops us paying for a turn the calling application will reject with a
        403, and stops the agent promising an action the user cannot perform.
        Authorization stays in the calling application, which must re-check on
        execution regardless of what was offered here.
        """
        statement = (
            select(ProjectTool)
            .where(ProjectTool.project_id == project_id, ProjectTool.is_enabled == True)
            .order_by(ProjectTool.name)
        )
        tools = list(self.session.exec(statement).all())
        if permissions is None:
            return tools
        return [
            t for t in tools
            if not t.required_permission or t.required_permission in permissions
        ]

    def get_tool(self, project_id: UUID, tool_id: UUID) -> ProjectTool:
        tool = self.session.get(ProjectTool, tool_id)
        if not tool or tool.project_id != project_id:
            raise HTTPException(status_code=4404 if False else 404, detail="Tool not found for this project.")
        return tool

    def get_tool_by_name(self, project_id: UUID, name: str) -> ProjectTool | None:
        statement = select(ProjectTool).where(ProjectTool.project_id == project_id, ProjectTool.name == name)
        return self.session.exec(statement).first()

    def create_tool(self, project_id: UUID, data: ProjectToolCreate) -> ProjectTool:
        # Check name uniqueness within project
        existing = self.get_tool_by_name(project_id, data.name)
        if existing:
            raise HTTPException(status_code=400, detail=f"A tool named '{data.name}' already exists in this project.")

        self.validate_schema(data.parameters_schema)
        self._validate_webhook_url(data.webhook_url)

        tool = ProjectTool(
            project_id=project_id,
            name=data.name,
            display_name=data.display_name,
            description=data.description,
            is_enabled=data.is_enabled,
            execution_mode=data.execution_mode,
            required_permission=data.required_permission,
            risk_level=data.risk_level,
            requires_approval=self._resolve_approval(data.risk_level, data.requires_approval),
            webhook_url=data.webhook_url,
            webhook_method=data.webhook_method or "POST",
            webhook_headers=encrypt_headers(data.webhook_headers) or {},
            parameters_schema=data.parameters_schema,
        )
        self.session.add(tool)
        self.session.commit()
        self.session.refresh(tool)
        return tool

    def update_tool(self, project_id: UUID, tool_id: UUID, data: ProjectToolUpdate) -> ProjectTool:
        tool = self.get_tool(project_id, tool_id)

        if data.name is not None and data.name != tool.name:
            existing = self.get_tool_by_name(project_id, data.name)
            if existing:
                raise HTTPException(status_code=400, detail=f"A tool named '{data.name}' already exists in this project.")
            tool.name = data.name

        if data.parameters_schema is not None:
            self.validate_schema(data.parameters_schema)
            tool.parameters_schema = data.parameters_schema

        if data.display_name is not None:
            tool.display_name = data.display_name
        if data.description is not None:
            tool.description = data.description
        if data.is_enabled is not None:
            tool.is_enabled = data.is_enabled
        if data.execution_mode is not None:
            tool.execution_mode = data.execution_mode
        if data.required_permission is not None:
            # Empty string clears the requirement, making the tool universally available.
            tool.required_permission = data.required_permission or None
        if data.risk_level is not None:
            tool.risk_level = data.risk_level
        if data.risk_level is not None or data.requires_approval is not None:
            # Re-derive together: lowering risk without revisiting approval, or
            # raising it without, is how the two silently drift apart.
            tool.requires_approval = self._resolve_approval(
                tool.risk_level,
                data.requires_approval if data.requires_approval is not None else tool.requires_approval,
            )
        if data.webhook_url is not None:
            self._validate_webhook_url(data.webhook_url)
            tool.webhook_url = data.webhook_url
        if data.webhook_method is not None:
            tool.webhook_method = data.webhook_method
        if data.webhook_headers is not None:
            tool.webhook_headers = encrypt_headers(
                self._merge_redacted_headers(tool.webhook_headers, data.webhook_headers)
            )

        tool.updated_at = datetime.now(UTC)
        self.session.add(tool)
        self.session.commit()
        self.session.refresh(tool)
        return tool

    def toggle_tool(self, project_id: UUID, tool_id: UUID, is_enabled: bool) -> ProjectTool:
        tool = self.get_tool(project_id, tool_id)
        tool.is_enabled = is_enabled
        tool.updated_at = datetime.now(UTC)
        self.session.add(tool)
        self.session.commit()
        self.session.refresh(tool)
        return tool

    def delete_tool(self, project_id: UUID, tool_id: UUID) -> None:
        tool = self.get_tool(project_id, tool_id)
        self.session.delete(tool)
        self.session.commit()

    @staticmethod
    def to_openai_tool(tool: ProjectTool) -> dict:
        return {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.parameters_schema,
            },
        }

    async def execute_webhook(
        self,
        tool: ProjectTool,
        arguments: dict,
        secret_key: str | None = None,
        *,
        idempotency_key: str | None = None,
        timeout_s: float = 10.0,
    ) -> str:
        """Dispatch an HTTP webhook call for a server-executed tool.

        The target is re-validated and the connection is pinned to the address
        that was validated, so DNS cannot change between the check and the
        request. Redirects are not followed: a 302 to a metadata endpoint would
        walk past every check above.
        """
        if not tool.webhook_url:
            raise ValueError(f"Webhook URL is missing for tool '{tool.name}'.")

        allow_http = os.environ.get("ENVIRONMENT", "").lower() in ("development", "test", "local")
        try:
            pinned_address = resolve_webhook_host(tool.webhook_url, allow_http=allow_http)
            stored_headers = decrypt_headers(tool.webhook_headers) or {}
            custom_headers = {k: resolve_header_value(v) for k, v in stored_headers.items()}
        except WebhookSecurityError as exc:
            logger.error(f"Webhook dispatch refused for tool '{tool.name}': {exc}")
            return json.dumps({"error": f"Webhook dispatch refused: {exc}"})

        payload = json.dumps(arguments)
        parsed = urlparse(tool.webhook_url)
        host_header = parsed.netloc

        headers = {
            "Content-Type": "application/json",
            "User-Agent": "Scrutinize-Agent-Webhook/1.0",
            "Host": host_header,
        }
        headers.update(custom_headers)
        if idempotency_key:
            headers["X-Idempotency-Key"] = idempotency_key

        if secret_key:
            # The timestamp is inside the signed material, not merely alongside
            # it: signing the body alone lets a captured signature be replayed
            # under a fresh timestamp.
            ts = int(time.time())
            signed_payload = f"{ts}.{payload}"
            sig = hmac.new(
                secret_key.encode("utf-8"), signed_payload.encode("utf-8"), hashlib.sha256
            ).hexdigest()
            headers["X-Scrutinize-Timestamp"] = str(ts)
            headers["X-Scrutinize-Signature"] = f"v1,sha256={sig}"

        # Rebuild the URL against the validated address; SNI and certificate
        # verification still use the original hostname.
        literal = f"[{pinned_address}]" if ":" in pinned_address else pinned_address
        netloc = f"{literal}:{parsed.port}" if parsed.port else literal
        pinned_url = urlunparse(parsed._replace(netloc=netloc))

        method = (tool.webhook_method or "POST").upper()

        async with httpx.AsyncClient(timeout=timeout_s, follow_redirects=False) as client:
            try:
                request_kwargs: dict = {
                    "headers": headers,
                    "extensions": {"sni_hostname": parsed.hostname},
                }
                if method in ("GET", "HEAD"):
                    request_kwargs["params"] = arguments
                else:
                    request_kwargs["content"] = payload
                res = await client.request(method, pinned_url, **request_kwargs)
                res.raise_for_status()
                return res.text
            except httpx.HTTPError as exc:
                logger.error(f"Webhook execution failed for tool '{tool.name}': {exc}")
                return json.dumps({"error": f"Webhook execution failed: {str(exc)}"})
