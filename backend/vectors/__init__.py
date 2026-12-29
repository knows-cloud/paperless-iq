"""Vector store implementations for Paperless IQ.

Provides ChromaVectorStore (local, chunked embeddings), QdrantVectorStore and
BedrockKnowledgeBaseStore (cloud) conforming to the VectorStore Protocol.
"""

from backend.vectors.base import Candidate, SearchTrace, SimilarDocument
from backend.vectors.bedrock_kb import BedrockKnowledgeBaseStore
from backend.vectors.chroma import ChromaVectorStore
from backend.vectors.chunking import DEFAULT_CHUNK_OVERLAP, DEFAULT_CHUNK_SIZE
from backend.vectors.qdrant import QdrantVectorStore

__all__ = [
    "DEFAULT_CHUNK_OVERLAP",
    "DEFAULT_CHUNK_SIZE",
    "BedrockKnowledgeBaseStore",
    "Candidate",
    "ChromaVectorStore",
    "QdrantVectorStore",
    "SearchTrace",
    "SimilarDocument",
]
