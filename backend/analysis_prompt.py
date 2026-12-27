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
    """The prompt for one analysis; the expected JSON is described by the output schema."""
    context_parts = [p for p in (entity_context, field_instructions) if p]
    context_block = "\n\n".join(context_parts)

    lang_instruction = ""
    if lang:
        lang_instruction = (
            f"\nIMPORTANT: All output values (title, tags, correspondent, document_type, "
            f"storage_path, custom field values) MUST be in {lang}. "
            f"Use {lang} language for all metadata values. "
            f"Do NOT use English unless the original value is a proper noun or brand name.\n"
        )

    if "{content}" in template:
        combined_content = (context_block + "\n\n" + content) if context_block else content
        return template.format(content=combined_content) + lang_instruction + NOTES_INSTRUCTION

    context_section = f"\n\n{context_block}" if context_block else ""
    return (
        template
        + context_section
        + f"\n\nDocument content:\n{content}\n"
        + lang_instruction
        + NOTES_INSTRUCTION
    )
