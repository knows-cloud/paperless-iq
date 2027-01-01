"""Assembly of the analysis prompt."""

from __future__ import annotations

from backend.llm_output import NOTES_INSTRUCTION


def build_analysis_prompt(
    template: str,
    content: str,
    entity_context: str,
    field_instructions: str,
    lang: str | None,
) -> str:
    """Instruction, field rules, context, document text: stable parts first, for prompt caching (D-55).

    A template with ``{content}`` gets everything but itself at that place. The expected JSON is
    described by the output schema.
    """
    language = (
        f"IMPORTANT: All output values (title, tags, correspondent, document_type, "
        f"storage_path, custom field values) MUST be in {lang}. "
        f"Use {lang} language for all metadata values. "
        f"Do NOT use English unless the original value is a proper noun or brand name. "
        f"Options of select fields are the exception: copy them exactly as written, never translate them."
        if lang
        else ""
    )
    parts = (field_instructions, language, NOTES_INSTRUCTION.strip(), entity_context, f"Document content:\n{content}")
    body = "\n\n".join(part for part in parts if part)

    if "{content}" in template:
        return template.format(content=body)
    return f"{template}\n\n{body}\n"
