"""Language of the BM25 sparse encoder (stop words and stemming) for Qdrant hybrid search."""

from __future__ import annotations

import re
from typing import get_args

from backend.models import PaperlessIQConfig, SparseLanguage

# ``target_language`` is free text: accept the English name, the native name and the ISO 639-1 code.
_NATIVE_NAMES = {
    "العربية": "arabic", "dansk": "danish", "nederlands": "dutch", "suomi": "finnish",
    "français": "french", "deutsch": "german", "ελληνικά": "greek", "magyar": "hungarian",
    "italiano": "italian", "norsk": "norwegian", "português": "portuguese", "română": "romanian",
    "русский": "russian", "español": "spanish", "svenska": "swedish", "தமிழ்": "tamil",
    "türkçe": "turkish",
}
_NAMES = {name: name for name in get_args(SparseLanguage) if name != "auto"} | _NATIVE_NAMES
_CODES = {
    "ar": "arabic", "da": "danish", "nl": "dutch", "en": "english", "fi": "finnish",
    "fr": "french", "de": "german", "el": "greek", "hu": "hungarian", "it": "italian",
    "no": "norwegian", "nb": "norwegian", "pt": "portuguese", "ro": "romanian",
    "ru": "russian", "es": "spanish", "sv": "swedish", "ta": "tamil", "tr": "turkish",
}


def sparse_language(config: PaperlessIQConfig) -> str:
    """The configured language; ``auto`` derives it from ``target_language``, else English."""
    if config.qdrant_sparse_language != "auto":
        return config.qdrant_sparse_language
    words = [w for w in re.split(r"[\s_,/()-]+", (config.target_language or "").casefold()) if w]
    named = next((_NAMES[w] for w in words if w in _NAMES), None)
    return named or _CODES.get(words[0] if words else "", "english")
