"""The project's knowledge base, exposed to the agent as an ordinary tool.

Before this existed, the agent path and the RAG path could not see each other
(limitation L-11): `/v1/agent/chat` knew the custom tool registry but had no
retrieval, and the v3 conversation pipeline had retrieval but no custom tools.
A question that needs both — "how do I record a partial payment, and what is
Ali's balance?" — could only ever be half answered, whichever endpoint the
caller picked.

Modelling retrieval as a tool rather than threading custom tools through the
Burr state machine is the additive choice: the pipeline is untouched, and the
model decides when knowledge is needed instead of every turn paying for a
retrieval it may not use. It also composes, which is the actual requirement —
the model can search the manual *and* call a data tool in one conversation.
"""

from __future__ import annotations

import logging
from uuid import UUID

from app.models.file import FileModality
from app.services.v2.rrf_retriever import RrfRetriever
from app.services.v5.untrusted import wrap_untrusted

logger = logging.getLogger(__name__)

RETRIEVAL_TOOL_NAME = "search_project_knowledge"

RETRIEVAL_TOOL: dict = {
    "type": "function",
    "function": {
        "name": RETRIEVAL_TOOL_NAME,
        "description": (
            "Search the project's ingested documents, videos and audio for background "
            "knowledge: how something works, what a policy says, what a manual "
            "instructs. Use this for explanatory questions. Do not use it to look up "
            "live records such as a specific customer, balance, or stock level — those "
            "belong to the data tools."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "What to look for, phrased as a natural-language question.",
                },
                "modality": {
                    "type": "string",
                    "enum": ["text", "audio", "video"],
                    "description": "Restrict the search to one kind of source. Omit to search all.",
                },
            },
            "required": ["query"],
        },
    },
}


def run_retrieval_tool(
    retriever: RrfRetriever,
    project_id: UUID,
    arguments: dict,
) -> str:
    """Execute the retrieval tool and return its result as tool-message content.

    The result is wrapped in the untrusted-content envelope for the same reason
    the synthesis agent wraps it: retrieved text is attacker-influenced (anyone
    who can upload a document can write into it), and a tool result is fed
    straight back to the model.
    """
    query = str(arguments.get("query") or "").strip()
    if not query:
        return "No query was supplied, so nothing was searched."

    modality = None
    raw_modality = arguments.get("modality")
    if raw_modality:
        try:
            modality = FileModality(str(raw_modality).lower())
        except ValueError:
            logger.info("Ignoring unrecognised modality filter '%s'.", raw_modality)

    try:
        result = retriever.retrieve(query, project_id=project_id, modality_filter=modality)
    except Exception:
        logger.exception("Knowledge retrieval failed for project %s.", project_id)
        return "The knowledge search failed. Tell the user the manual could not be searched."

    if not result.sources:
        return "No matching content was found in the project's knowledge base."

    return wrap_untrusted(result.sources)
