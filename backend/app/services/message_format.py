"""What a stored LangChain message says about itself: who wrote it, and the
web sources it cites.

Every reader of messages (the transcript, the summarizer, the CLI and MCP)
asks these two functions; each used to carry its own copy, and they drifted
(only one of three extracted native search citations).
"""

from typing import Any, Dict, List, Mapping, Optional

from app.registry import display_name
from app.utils.helpers import extract_text


def message_model(msg: Any) -> Optional[str]:
    """The model id a message records as its author, or None.

    Providers put it in different places: the message's `name` (set by the
    graph), `additional_kwargs`, `response_metadata`, or the keys of a
    serialized dict."""
    name = getattr(msg, "name", None)
    if isinstance(name, str) and name:
        return name
    extra = getattr(msg, "additional_kwargs", None)
    if isinstance(extra, dict):
        found = extra.get("model", extra.get("model_id")) or extra.get("name")
        if found:
            return found
    meta = getattr(msg, "response_metadata", None)
    if isinstance(meta, dict):
        found = meta.get("model_name", meta.get("model_id")) or meta.get("model")
        if found:
            return found
    if isinstance(msg, dict):
        return (
            msg.get("name")
            or msg.get("model")
            or msg.get("additional_kwargs", {}).get("model_id")
            or msg.get("metadata", {}).get("active_peer")
        )
    return None


def message_sources(msg: Any) -> Optional[List[Dict[str, str]]]:
    """The web sources a reply cites as [{text, filename}] (filename is the
    URL), or None: sources the app stored, else the provider's own grounding
    (Gemini groundingMetadata, OpenAI annotations, Anthropic citations)."""
    extra = getattr(msg, "additional_kwargs", None)
    if not isinstance(extra, dict):
        extra = msg.get("additional_kwargs", {}) if isinstance(msg, dict) else {}
    if extra.get("sources"):
        return extra["sources"]

    found: List[Dict[str, str]] = []
    meta = getattr(msg, "response_metadata", None) or {}
    grounding = (
        meta.get("groundingMetadata") or meta.get("grounding_metadata")
        or extra.get("groundingMetadata") or extra.get("grounding_metadata")
    )
    if isinstance(grounding, dict):
        for chunk in grounding.get("groundingChunks") or grounding.get("grounding_chunks") or []:
            web = chunk.get("web") or {}
            uri = web.get("uri") or web.get("url")
            if uri:
                found.append({"text": web.get("title") or "Web Result", "filename": uri})

    content = getattr(msg, "content", None) if not isinstance(msg, dict) else msg.get("content")
    blocks = getattr(msg, "content_blocks", None) or (content if isinstance(content, list) else [])
    for block in blocks:
        if not isinstance(block, dict) or block.get("type") not in ("text", "server_tool_result"):
            continue
        for ann in block.get("annotations") or []:
            if isinstance(ann, dict) and ann.get("url"):
                found.append({"text": ann.get("title", "Web Source"), "filename": ann["url"]})
        citations = block.get("citations") or block.get("citation")
        if isinstance(citations, dict):
            citations = [citations]
        for cit in citations if isinstance(citations, list) else []:
            if isinstance(cit, dict):
                found.append({
                    "text": cit.get("document_title") or cit.get("title") or cit.get("source_name") or "Web Source",
                    "filename": cit.get("document_url") or cit.get("url") or "Web Search",
                })

    unique = list({s["filename"]: s for s in found}.values())
    return unique or None


# On a reply: what its drafting call saw (tokens, summary jump, recalled excerpts).
CONTEXT_KEY = "crucible_context"
# The angle the person asked this model to answer from (graph.ANGLE_CONFIG_KEY),
# kept on the reply so every reader can say which answer took which angle.
ANGLE_KEY = "crucible_angle"


def reply_angle(message) -> Optional[str]:
    """The angle a reply was written from, or None."""
    kwargs = getattr(message, "additional_kwargs", None) or {}
    value = kwargs.get(ANGLE_KEY)
    return value if isinstance(value, str) and value else None



# The reasoning effort a reply was written at: {"choice": what the run asked
# for (llm/effort.EFFORT_CHOICES), "level": the provider level sent}. Absent
# when nothing was sent: the model reasoned at its default.
EFFORT_KEY = "crucible_effort"


def reply_effort(message) -> Optional[dict]:
    """The reasoning effort a reply was written at, or None (the model's default)."""
    kwargs = getattr(message, "additional_kwargs", None) or {}
    value = kwargs.get(EFFORT_KEY)
    return value if isinstance(value, dict) and value.get("level") else None


# How providers say a reply ended early (finish_reason, stop_reason or the
# Responses API's incomplete_details), lower-cased: it reached the most it may
# write in one answer, reasoning included, or the provider withheld the rest.
_OUTPUT_LIMIT = {"max_tokens", "max_output_tokens", "length", "model_context_window_exceeded"}
_WITHHELD = {"safety", "recitation", "blocklist", "prohibited_content", "spii", "content_filter", "refusal"}


def _ended_early(message) -> str:
    meta = getattr(message, "response_metadata", None) or {}
    details = meta.get("incomplete_details")
    reasons = (meta.get("finish_reason"), meta.get("stop_reason"),
               details.get("reason") if isinstance(details, dict) else None)
    return next((r.lower() for r in reasons if isinstance(r, str) and r.lower() in _OUTPUT_LIMIT | _WITHHELD), "")


def reply_incomplete(message) -> Optional[Dict[str, str]]:
    """What a finished call left out of its reply, or None for a whole one:
    {"kind": "cut_off" (text without its end) | "no_answer" (no text at
    all), "message": a sentence saying so}. Read from what the provider said
    on the message, so replies stored before this was shown say it too. The
    message never names the model: the web UI shows it on blind cards."""
    if getattr(message, "type", None) != "ai":
        return None
    reason = _ended_early(message)
    if extract_text(message.content).strip():
        if not reason:
            return None
        why = "it reached its output limit" if reason in _OUTPUT_LIMIT else f"the provider withheld the rest ({reason})"
        return {"kind": "cut_off", "message": f"Cut off: {why}, so the end is missing."}
    if reason in _OUTPUT_LIMIT:
        why = ("it used its whole output limit before writing any text, which reasoning counts toward. "
               "A lower reasoning effort leaves more room.")
    elif reason:
        why = f"the provider withheld it ({reason})."
    else:
        why = "the model returned no text."
    return {"kind": "no_answer", "message": f"No answer: {why}"}


def incomplete_warning(event: Mapping[str, Any]) -> Optional[str]:
    """What an answer or synthesis event lacks, naming its model, or None."""
    incomplete = event.get("incomplete")
    return f"{display_name(event['model'])}: {incomplete['message']}" if incomplete else None


def reply_context(message) -> Optional[dict]:
    """What a reply's drafting call saw (``CONTEXT_KEY``), or None for a reply
    written before it was recorded: {tokens, soft_limit, context_window,
    pruned, kept_verbatim?, hidden?, recalled: [{role, author, excerpt}]}."""
    kwargs = getattr(message, "additional_kwargs", None) or {}
    value = kwargs.get(CONTEXT_KEY)
    return value if isinstance(value, dict) else None
