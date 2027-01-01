"""Prompts of Discovery."""

_FILTER_INSTRUCTIONS = (
    "Also list the key search terms (keywords), and the search filters the question clearly asks for: "
    "the sender or other party (correspondent), the kind of document (document_type), tags, and the "
    "range of document dates (date_from, date_to as YYYY-MM-DD). The range means when a document was "
    "issued, not dates mentioned in it. Today is {today}. Use \"\" or [] for anything not asked for; "
    "do not guess.\n"
    'Reply with one JSON object: {{"search_query": "...", "keywords": [], "correspondent": "", '
    '"document_type": "", "tags": [], "date_from": "", "date_to": ""}}\n\n'
)

# The reply format is spelled out too: not every model is shown the schema (D-55).
_REWRITE_PROMPT = (
    "Rewrite the latest user question as a self-contained search query for a document archive. "
    "Resolve references such as \"it\" or \"that contract\" from the conversation and keep the "
    "language of the question. If the question already stands on its own, keep it as it is.\n"
    + _FILTER_INSTRUCTIONS
    + "Conversation:\n{conversation}\n\n"
    "Latest question: {question}"
)

# The first question is searched as typed, only the filters of the reply are used (D-56):
# don't pay for an echo of it.
_FIRST_QUESTION_PROMPT = (
    "Read the search filters from a user question to a document archive. "
    "The question is searched as typed, so leave search_query \"\".\n"
    + _FILTER_INSTRUCTIONS
    + "Question: {question}"
)

_STRING = {"type": "string"}
_STRINGS = {"type": "array", "items": _STRING}
# Every field required and "" instead of null: what strict structured output accepts everywhere.
# Nothing reads ``keywords`` yet (D-57).
_REWRITE_PROPERTIES = {
    "search_query": _STRING,
    "keywords": _STRINGS,
    "correspondent": _STRING,
    "document_type": _STRING,
    "tags": _STRINGS,
    "date_from": _STRING,
    "date_to": _STRING,
}
_REWRITE_SCHEMA = {
    "type": "object",
    "properties": _REWRITE_PROPERTIES,
    "required": list(_REWRITE_PROPERTIES),
    "additionalProperties": False,
}

_DISCOVERY_DEFAULT_SYSTEM_PROMPT = (
    "You are an expert document analyst helping a user research their personal document archive. "
    "Answer questions using ONLY the provided document excerpts — do not use outside knowledge.\n\n"
    "Formatting rules:\n"
    "- Use **bold** for key names, amounts, dates, and important terms\n"
    "- Use bullet lists when enumerating multiple items or conditions\n"
    "- Use > blockquote for direct quotes from documents\n"
    "- Cite inline with the bracketed label of the excerpt a statement comes from, e.g. [1a], [2b][3a]\n"
    "- For contracts: identify parties, obligations, dates, amounts, termination clauses, and conditions\n"
    "- If documents partially answer the question, say what IS found and what is missing\n"
    "- If nothing relevant is found, say so directly"
)
