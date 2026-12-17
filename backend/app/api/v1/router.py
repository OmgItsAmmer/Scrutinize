from fastapi import APIRouter, Depends

from app.api.v1.agent import router as agent_router
from app.api.v1.tools import router as tools_router
from app.core.deps import get_v1_project

# Authentication is declared once, at the router level, so it applies to every
# current and future /v1 route. Adding a route here cannot accidentally leave it
# unauthenticated — see tests/test_v1_auth.py, which asserts 401 across the
# whole surface.
v1_router = APIRouter(prefix="/v1", dependencies=[Depends(get_v1_project)])
v1_router.include_router(tools_router)
v1_router.include_router(agent_router)
