"""Tests for L-25 (SSRF on webhook_url) and L-26 (webhook credential custody)."""

import pytest
from cryptography.fernet import Fernet

from app.services import webhook_security
from app.services.webhook_security import (
    WebhookSecurityError,
    decrypt_headers,
    encrypt_headers,
    redact_headers,
    resolve_header_value,
    resolve_webhook_host,
)
from app.schemas.v1.project_tool import ProjectToolRead


# ── L-25 ────────────────────────────────────────────────────────────────────


@pytest.fixture
def fake_dns(monkeypatch):
    """Resolve every host to whatever the test says, so no real DNS is involved."""

    def _set(address: str):
        monkeypatch.setattr(
            webhook_security.socket,
            "getaddrinfo",
            lambda host, port, *a, **k: [(None, None, None, "", (address, port))],
        )

    return _set


def test_cloud_metadata_address_is_refused(fake_dns):
    fake_dns("169.254.169.254")
    with pytest.raises(WebhookSecurityError, match="non-public"):
        resolve_webhook_host("https://totally-normal.example/hook")


def test_private_address_is_refused(fake_dns):
    fake_dns("10.1.2.3")
    with pytest.raises(WebhookSecurityError, match="non-public"):
        resolve_webhook_host("https://rebind.example/hook")


def test_loopback_is_refused(fake_dns):
    fake_dns("127.0.0.1")
    with pytest.raises(WebhookSecurityError):
        resolve_webhook_host("https://loopback.example/hook")


def test_internal_hostname_suffix_is_refused(fake_dns):
    fake_dns("93.184.216.34")
    for host in ("core.flycast", "db.internal", "printer.local", "localhost"):
        with pytest.raises(WebhookSecurityError, match="internal name"):
            resolve_webhook_host(f"https://{host}/hook")


def test_plain_http_is_refused_by_default(fake_dns):
    fake_dns("93.184.216.34")
    with pytest.raises(WebhookSecurityError, match="https"):
        resolve_webhook_host("http://example.test/hook")
    # ...but allowed where the caller opts in, for local development.
    assert resolve_webhook_host("http://example.test/hook", allow_http=True)


def test_public_address_passes_and_is_returned_for_pinning(fake_dns):
    fake_dns("93.184.216.34")
    assert resolve_webhook_host("https://example.test/hook") == "93.184.216.34"


def test_allowlist_overrides_the_blocklist_question(fake_dns):
    fake_dns("93.184.216.34")
    assert resolve_webhook_host(
        "https://api.dukaandar.test/hook", allowed_hosts=["api.dukaandar.test"]
    )
    with pytest.raises(WebhookSecurityError, match="not in this project's allowed"):
        resolve_webhook_host(
            "https://evil.test/hook", allowed_hosts=["api.dukaandar.test"]
        )


# ── L-26 ────────────────────────────────────────────────────────────────────


def test_credentials_are_redacted_on_read():
    headers = {"Authorization": "Bearer super-secret", "X-Trace": "abc"}
    assert redact_headers(headers) == {
        "Authorization": "***REDACTED***",
        "X-Trace": "abc",
    }


def test_read_schema_never_returns_a_credential():
    from datetime import UTC, datetime
    from uuid import uuid4

    payload = ProjectToolRead(
        id=uuid4(),
        project_id=uuid4(),
        name="hook",
        display_name="Hook",
        description="d",
        is_enabled=True,
        execution_mode="server_webhook",
        webhook_headers={"authorization": "Bearer leak-me"},
        parameters_schema={"type": "object"},
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    ).model_dump()

    assert payload["webhook_headers"]["authorization"] == "***REDACTED***"


def test_headers_round_trip_through_encryption(monkeypatch):
    monkeypatch.setenv("WEBHOOK_SECRET_KEY", Fernet.generate_key().decode())
    stored = encrypt_headers({"Authorization": "Bearer abc"})

    assert stored["Authorization"] != "Bearer abc"
    assert stored["Authorization"].startswith("enc:v1:")
    assert decrypt_headers(stored) == {"Authorization": "Bearer abc"}


def test_ciphertext_is_redacted_even_on_an_innocuous_header(monkeypatch):
    monkeypatch.setenv("WEBHOOK_SECRET_KEY", Fernet.generate_key().decode())
    stored = encrypt_headers({"X-Tenant": "shop-1"})
    assert redact_headers(stored)["X-Tenant"] == "***REDACTED***"


def test_secret_reference_resolves_from_the_environment(monkeypatch):
    monkeypatch.setenv("DUKAANDAR_SERVICE_TOKEN", "Bearer live-token")
    assert resolve_header_value("${DUKAANDAR_SERVICE_TOKEN}") == "Bearer live-token"


def test_secret_reference_is_never_encrypted_or_disclosed(monkeypatch):
    monkeypatch.setenv("WEBHOOK_SECRET_KEY", Fernet.generate_key().decode())
    stored = encrypt_headers({"Authorization": "${DUKAANDAR_SERVICE_TOKEN}"})
    # The reference stays a reference — the real value never enters the database.
    assert stored["Authorization"] == "${DUKAANDAR_SERVICE_TOKEN}"
    assert redact_headers(stored)["Authorization"] == "***REDACTED***"


def test_editing_a_tool_does_not_overwrite_a_secret_with_its_redaction(monkeypatch):
    """The edit form round-trips the placeholder for headers it did not touch."""
    from sqlmodel import Session, SQLModel, create_engine

    from app.models.project import Project
    from app.schemas.v1.project_tool import ProjectToolCreate, ProjectToolUpdate
    from app.services.project_tool_service import ProjectToolService

    monkeypatch.setattr(
        ProjectToolService, "_validate_webhook_url", staticmethod(lambda url: None)
    )

    engine = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        project = Project(name="P", api_key="sk_x", client_key="pk_x")
        session.add(project)
        session.commit()
        session.refresh(project)

        svc = ProjectToolService(session)
        tool = svc.create_tool(
            project.id,
            ProjectToolCreate(
                name="hook",
                display_name="Hook",
                description="d",
                execution_mode="server_webhook",
                webhook_url="https://example.test/h",
                webhook_headers={"Authorization": "Bearer real", "X-Trace": "a"},
            ),
        )

        updated = svc.update_tool(
            project.id,
            tool.id,
            ProjectToolUpdate(
                webhook_headers={"Authorization": "***REDACTED***", "X-Trace": "b"}
            ),
        )

        assert decrypt_headers(updated.webhook_headers) == {
            "Authorization": "Bearer real",
            "X-Trace": "b",
        }


def test_missing_referenced_secret_fails_loudly(monkeypatch):
    monkeypatch.delenv("NOT_SET_ANYWHERE", raising=False)
    with pytest.raises(WebhookSecurityError, match="NOT_SET_ANYWHERE"):
        resolve_header_value("${NOT_SET_ANYWHERE}")
