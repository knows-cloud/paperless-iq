"""Conversion between a suggestion row and the ``MetadataSuggestion`` model."""

from __future__ import annotations

from uuid import UUID

from backend.models import MetadataSuggestion
from backend.orm_models import SuggestionORM


def orm_to_pydantic(row: SuggestionORM) -> MetadataSuggestion:
    """Convert a SuggestionORM row to a MetadataSuggestion Pydantic model."""
    return MetadataSuggestion(
        id=UUID(row.id),
        document_id=row.document_id,
        status=row.status,  # type: ignore[arg-type]
        created_at=row.created_at,
        title=row.title,
        tags=row.tags or [],
        correspondent=row.correspondent,
        document_type=row.document_type,
        storage_path=row.storage_path,
        custom_fields=row.custom_fields or {},
        created=row.created,
        llm_provider=row.llm_provider,
        llm_model=row.llm_model,
        analysis_mode=row.analysis_mode,  # type: ignore[arg-type]
        prompt_used=row.prompt_used,
        raw_llm_response=row.raw_llm_response,
        extracted_content=row.extracted_content,
        original_ocr_content=row.original_ocr_content,
        confidence_json=row.confidence_json,
        evidence_json=row.evidence_json,
    )


def pydantic_to_orm(suggestion: MetadataSuggestion) -> SuggestionORM:
    """Convert a MetadataSuggestion Pydantic model to a SuggestionORM row."""
    return SuggestionORM(
        id=str(suggestion.id),
        document_id=suggestion.document_id,
        status=suggestion.status,
        created_at=suggestion.created_at,
        title=suggestion.title,
        tags=suggestion.tags,
        correspondent=suggestion.correspondent,
        document_type=suggestion.document_type,
        storage_path=suggestion.storage_path,
        custom_fields=suggestion.custom_fields,
        created=suggestion.created,
        llm_provider=suggestion.llm_provider,
        llm_model=suggestion.llm_model,
        analysis_mode=suggestion.analysis_mode,
        prompt_used=suggestion.prompt_used,
        raw_llm_response=suggestion.raw_llm_response,
        extracted_content=suggestion.extracted_content,
        original_ocr_content=suggestion.original_ocr_content,
        confidence_json=suggestion.confidence_json,
        evidence_json=suggestion.evidence_json,
    )
