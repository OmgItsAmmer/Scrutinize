from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import JSON, Boolean, Column, String
from sqlmodel import Field, SQLModel


class ProjectTool(SQLModel, table=True):
    """Represents a project-scoped custom tool definition for agentic execution."""

    __tablename__ = "project_tools"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    project_id: UUID = Field(foreign_key="projects.id", index=True, ondelete="CASCADE")
    
    name: str = Field(sa_column=Column(String(64), nullable=False))
    display_name: str = Field(sa_column=Column(String(128), nullable=False))
    description: str = Field(nullable=False)
    is_enabled: bool = Field(default=True, nullable=False)

    # Execution Mode: 'client_delegated' (caller executes) or 'server_webhook' (Scrutinize executes HTTP webhook)
    execution_mode: str = Field(default="client_delegated", sa_column=Column(String(32), nullable=False))

    # Permission the caller's end user must hold for this tool to be offered to
    # the model. NULL means "available to anyone in the project". Matched against
    # TenantContext.permissions. This is a selection filter, not a security
    # boundary — see get_active_tools.
    required_permission: str | None = Field(
        default=None, sa_column=Column(String(128), nullable=True)
    )

    # What this tool does to the world: 'read' | 'write' | 'destructive'.
    # Read by the policy evaluator (app/tools/policy.py) to decide whether a
    # call may be emitted and whether it needs human approval. Defaults to the
    # safe, non-committal value so tools registered before this column existed
    # keep behaving as they did.
    risk_level: str = Field(
        default="read", sa_column=Column(String(16), nullable=False, server_default="read")
    )

    # Whether a human must confirm before this tool runs. Forced true for
    # destructive tools at write time and again at evaluation time.
    requires_approval: bool = Field(
        default=False, sa_column=Column(Boolean, nullable=False, server_default="false")
    )

    # For 'server_webhook' mode
    webhook_url: str | None = Field(default=None, nullable=True)
    webhook_method: str | None = Field(default="POST", sa_column=Column(String(10), nullable=True))
    webhook_headers: dict | None = Field(default_factory=dict, sa_column=Column(JSON, nullable=True))

    # JSON Schema defining expected inputs/arguments for the LLM
    parameters_schema: dict = Field(
        default_factory=lambda: {"type": "object", "properties": {}, "required": []},
        sa_column=Column(JSON, nullable=False),
    )

    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
