from fastapi import APIRouter, Depends
from sqlmodel import Session

from app.core.config import Settings
from app.core.deps import (
    get_app_settings,
    get_db_session,
    get_rrf_retriever,
    get_v1_project,
    get_v2_llm_client,
)
from app.models.project import Project
from app.schemas.v1.agent import AgentChatRequest, AgentChatResponse
from app.services.agent_service import AgentService
from app.services.v2.llm_clients import BaseLlmClient
from app.services.v2.rrf_retriever import RrfRetriever

router = APIRouter(prefix="/projects", tags=["v1-agent"])


@router.post("/{project_id}/agent/chat", response_model=AgentChatResponse)
async def agent_chat(
    body: AgentChatRequest,
    project: Project = Depends(get_v1_project),
    session: Session = Depends(get_db_session),
    llm_client: BaseLlmClient = Depends(get_v2_llm_client),
    settings: Settings = Depends(get_app_settings),
    retriever: RrfRetriever = Depends(get_rrf_retriever),
) -> AgentChatResponse:
    agent_service = AgentService(session, llm_client, settings, retriever=retriever)
    return await agent_service.run_chat(project, body)
