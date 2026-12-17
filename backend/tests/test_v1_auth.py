"""Regression tests for L-01: the /v1 custom-tool and agent API must be authenticated.

The unauthenticated-API bug is the class that silently comes back — a new route
gets added without an auth dependency and nobody notices. The first test here
therefore enumerates the *entire* mounted /v1 surface rather than a fixed list,
so a newly added unauthenticated route fails the suite automatically.
"""

import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.api.v1.router import v1_router
from app.core.config import Settings
from app.core.deps import get_app_settings, get_db_session
from app.models.project import Project
from app.models.project_tool import ProjectTool  # noqa: F401 — registers the table

ADMIN_KEY = "scrutinize_sk_v1_auth_test"
OTHER_ADMIN_KEY = "scrutinize_sk_v1_auth_other"


@pytest.fixture
def engine():
    # StaticPool keeps every connection pointed at the same in-memory database.
    # Without it the TestClient's worker thread gets its own empty one.
    eng = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(eng)
    return eng


@pytest.fixture
def projects(engine):
    """Two projects, so cross-project access can be tested."""
    with Session(engine) as session:
        owned = Project(name="Owned", api_key=ADMIN_KEY, client_key="scrutinize_pk_owned")
        other = Project(name="Other", api_key=OTHER_ADMIN_KEY, client_key="scrutinize_pk_other")
        session.add(owned)
        session.add(other)
        session.commit()
        session.refresh(owned)
        session.refresh(other)
        return {"owned": owned.id, "other": other.id}


@pytest.fixture
def app(engine):
    application = FastAPI()
    application.include_router(v1_router)

    def _session_override():
        with Session(engine) as session:
            yield session

    application.dependency_overrides[get_db_session] = _session_override
    application.dependency_overrides[get_app_settings] = lambda: Settings()
    return application


@pytest.fixture
def client(app, projects):
    return TestClient(app)


def _mounted_routes(app):
    """Every (method, path) pair actually served under /v1.

    Read off the generated OpenAPI schema rather than ``app.routes``: recent
    FastAPI keeps included routers as lazy wrappers, so walking ``app.routes``
    misses everything mounted through ``include_router``. The schema is the
    flattened, version-stable view of what is actually exposed, so a route
    added later is picked up here automatically.
    """
    for path, operations in app.openapi()["paths"].items():
        if not path.startswith("/v1"):
            continue
        for method in operations:
            if method.lower() in {"get", "post", "put", "patch", "delete"}:
                yield method.upper(), path


def test_every_v1_route_rejects_a_request_with_no_key(app, client, projects):
    """No route on /v1 may be reachable without a project key.

    Enumerated from the router itself so that adding an unauthenticated route
    fails here rather than in production.
    """
    checked = 0
    for method, path in _mounted_routes(app):
        url = path.replace("{project_id}", str(projects["owned"])).replace(
            "{tool_id}", str(uuid.uuid4())
        )
        response = client.request(method, url, json={})
        assert response.status_code == 401, (
            f"{method} {path} returned {response.status_code} without a key — "
            "it is missing authentication."
        )
        checked += 1

    # Guard against the enumeration silently finding nothing.
    assert checked >= 7, f"expected the full v1 surface, only saw {checked} routes"


def test_every_v1_route_rejects_an_unknown_key(app, client, projects):
    for method, path in _mounted_routes(app):
        url = path.replace("{project_id}", str(projects["owned"])).replace(
            "{tool_id}", str(uuid.uuid4())
        )
        response = client.request(
            method, url, json={}, headers={"X-Project-Key": "scrutinize_sk_not_a_real_key"}
        )
        assert response.status_code == 401, f"{method} {path} accepted an unknown key"


def test_valid_admin_key_is_accepted(client, projects):
    response = client.get(
        f"/v1/projects/{projects['owned']}/tools",
        headers={"X-Project-Key": ADMIN_KEY},
    )
    assert response.status_code == 200
    assert response.json() == []


def test_key_for_one_project_cannot_reach_another(client, projects):
    """The critical check: a key authenticates *a* project, not *any* project.

    Without comparing the key's project against the path, any valid customer
    key would grant full access to every other customer's tool registry.
    """
    response = client.get(
        f"/v1/projects/{projects['other']}/tools",
        headers={"X-Project-Key": ADMIN_KEY},
    )
    assert response.status_code == 403


def test_write_routes_are_also_cross_project_protected(client, projects):
    response = client.post(
        f"/v1/projects/{projects['other']}/tools",
        headers={"X-Project-Key": ADMIN_KEY},
        json={
            "name": "sneaky_tool",
            "display_name": "Sneaky",
            "description": "Should never be created",
            "parameters_schema": {"type": "object"},
        },
    )
    assert response.status_code == 403


def test_agent_chat_requires_a_key(client, projects):
    response = client.post(
        f"/v1/projects/{projects['owned']}/agent/chat",
        json={"message": "hello"},
    )
    assert response.status_code == 401


# ── L-06: per-project origin scoping ────────────────────────────────────────


def test_no_origin_header_is_unaffected(client, projects):
    """The intended caller is a backend, which sends no Origin at all."""
    response = client.get(
        f"/v1/projects/{projects['owned']}/tools",
        headers={"X-Project-Key": ADMIN_KEY},
    )
    assert response.status_code == 200


def test_origin_ignored_when_project_has_no_allow_list(client, projects):
    """An empty allowed_origins means no per-project restriction."""
    response = client.get(
        f"/v1/projects/{projects['owned']}/tools",
        headers={'X-Project-Key': ADMIN_KEY, 'Origin': 'https://anything.example'},
    )
    assert response.status_code == 200


def test_disallowed_origin_is_rejected(engine, client, projects):
    with Session(engine) as session:
        project = session.get(Project, projects['owned'])
        assert project is not None
        project.allowed_origins = ['https://app.example']
        session.add(project)
        session.commit()

    blocked = client.get(
        f"/v1/projects/{projects['owned']}/tools",
        headers={'X-Project-Key': ADMIN_KEY, 'Origin': 'https://evil.example'},
    )
    assert blocked.status_code == 403

    allowed = client.get(
        f"/v1/projects/{projects['owned']}/tools",
        headers={'X-Project-Key': ADMIN_KEY, 'Origin': 'https://app.example'},
    )
    assert allowed.status_code == 200
