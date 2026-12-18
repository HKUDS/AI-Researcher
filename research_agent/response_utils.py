"""Read structured results from agent responses."""

import json
import logging
import re

logger = logging.getLogger(__name__)
JSON_FENCE = re.compile(r"```(?:json)?\s*\n?(.*?)```", re.IGNORECASE | re.DOTALL)


def parse_json_object(value, *, context, allow_embedded=False):
    """Return a JSON object, or log why the response could not be used."""
    if isinstance(value, dict):
        return value
    if not isinstance(value, str) or not value.strip():
        logger.warning("%s did not provide a JSON object (missing or empty content)", context)
        return None

    text = value.strip()
    fence = JSON_FENCE.fullmatch(text)
    if fence:
        text = fence.group(1).strip()

    try:
        result = json.loads(text)
    except json.JSONDecodeError:
        if allow_embedded:
            decoder = json.JSONDecoder()
            for match in re.finditer(r"\{", text):
                try:
                    result, _ = decoder.raw_decode(text, match.start())
                except json.JSONDecodeError:
                    continue
                return result
        logger.warning("%s did not provide valid JSON", context)
        return None

    if not isinstance(result, dict):
        logger.warning("%s returned JSON with a top-level value other than an object", context)
        return None
    return result


def response_text(messages, *, agent, notes=None):
    """Return the latest answer or describe the missing result for the next agent."""
    for message in reversed(messages):
        role = message.get("role")
        if role in {"user", "error"}:
            break
        content = message.get("content")
        is_answer = (
            (role == "assistant" and not message.get("tool_calls"))
            or (role == "tool" and message.get("name") in {"case_resolved", "case_not_resolved"})
        )
        if is_answer and isinstance(content, str) and content.strip():
            if not content.startswith("[Tool Call Error]"):
                return content

    error = f"{agent} did not provide a final response."
    logger.warning(error)
    fallback = {"error": error}
    if notes is not None:
        fallback["notes"] = notes
    return json.dumps(fallback, ensure_ascii=False)


def selected_reference_papers(prepare_text, context, source_papers):
    """Use the Prepare Agent's selection, or fall back to the instance references."""
    result = context.get("prepare_result") or parse_json_object(
        prepare_text, context="Prepare Agent", allow_embedded=True
    )
    papers = result.get("reference_papers") if isinstance(result, dict) else None
    if isinstance(papers, list) and all(isinstance(title, str) for title in papers):
        return papers

    logger.warning("Prepare Agent did not return a reference paper list. Using instance references.")
    return [paper["reference"] for paper in source_papers]
