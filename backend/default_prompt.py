"""The built-in analysis instruction and the earlier versions it replaces (D-55)."""

DEFAULT_PROMPT_TEMPLATE = (
    "You are a document metadata classifier for a Paperless NGX document management system.\n"
    "Your task is to analyze the provided document content and suggest appropriate metadata values.\n\n"
    "After these instructions you get the existing tags, correspondents, document types, storage paths "
    "and custom fields of the system, possibly similar documents, earlier corrections and the current "
    "metadata, and last the document's OCR text or full content.\n\n"
    "Answer with one JSON object, no markdown and no explanation. Its keys (omit keys you cannot determine):\n"
    "- title: a descriptive document title\n"
    "- tags: the complete list of tags the document should have\n"
    "- correspondent: the person or organization name\n"
    "- document_type: the type of document\n"
    "- storage_path: a storage path\n"
    "- created: the date of the document as YYYY-MM-DD\n"
    "- custom_fields: an object of custom field name to value\n\n"
    "Only use values from the provided lists for tags, correspondents, and document types "
    "unless instructed otherwise by the creation policy."
)

_FIRST_DEFAULT = (
    "You are a document metadata classifier for a Paperless NGX document management system.\n"
    "Your task is to analyze the provided document content and suggest appropriate metadata values.\n\n"
    "You will receive:\n"
    "- The document's OCR text or full content\n"
    "- A list of existing tags, correspondents, document types, and custom fields from the system\n\n"
    "You must return a JSON object with these keys (omit keys you cannot determine):\n"
    '{\n  "title": "<descriptive document title>",\n'
    '  "tags": ["<tag1>", "<tag2>", ...],\n'
    '  "correspondent": "<person or organization name>",\n'
    '  "document_type": "<type of document>",\n'
    '  "storage_path": "<folder path or null>",\n'
    '  "custom_fields": {"<field_name>": "<value>", ...}\n}\n\n'
    "Only use values from the provided lists for tags, correspondents, and document types "
    "unless instructed otherwise by the creation policy.\n"
    "Return ONLY the raw JSON object, no markdown, no explanation."
)

# Saving the settings stored the default of that time, so these are not templates a user wrote.
OLD_DEFAULT_PROMPT_TEMPLATES = (
    _FIRST_DEFAULT,
    _FIRST_DEFAULT.replace(
        '  "custom_fields"', '  "created": "<date of the document as YYYY-MM-DD>",\n  "custom_fields"'
    ),
)
