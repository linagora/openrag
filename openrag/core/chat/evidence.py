"""Build evidence matching the sources shown in the answering prompt."""

from core.prompts.chat_prompt_builder import describe_source
from core.utils.text import neutralize_prompt_control_tokens, sanitize_text


def build_prompt_evidence(docs: list, web_results: list | None = None) -> list[dict]:
    """Return prompt-visible evidence with its original 1-based source numbers."""
    evidence = []

    for number, doc in enumerate(docs, start=1):
        content = neutralize_prompt_control_tokens(doc.page_content)
        header = describe_source(doc.metadata)

        if header:
            content = f"{header}\n{content}"

        evidence.append({"number": number, "text": content})

    for number, result in enumerate(web_results or [], start=len(docs) + 1):
        title = neutralize_prompt_control_tokens(sanitize_text(result.title or ""))
        body_raw = result.content if result.content else result.snippet
        body = neutralize_prompt_control_tokens(sanitize_text(body_raw or ""))

        evidence.append({
            "number": number,
            "text": f"{title}\n{body}",
        })

    return evidence


__all__ = ["build_prompt_evidence"]
