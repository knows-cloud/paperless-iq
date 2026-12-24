#!/usr/bin/env python3
"""Exercise the optional extras (rerank-local, qdrant-hybrid) without downloading a model."""
import os
import tempfile
from pathlib import Path

os.environ["HF_HUB_OFFLINE"] = "1"

from fastembed import SparseTextEmbedding  # noqa: E402
from sentence_transformers import CrossEncoder  # noqa: E402
from transformers import BertConfig, BertForSequenceClassification, BertTokenizerFast  # noqa: E402

with tempfile.TemporaryDirectory() as tmp:
    vocab = ["[PAD]", "[UNK]", "[CLS]", "[SEP]", "[MASK]", "invoice", "power", "bill"]
    vocab_file = Path(tmp, "vocab.txt")
    vocab_file.write_text("\n".join(vocab) + "\n")
    model_dir = Path(tmp, "model")
    BertTokenizerFast(vocab_file=str(vocab_file)).save_pretrained(model_dir)
    config = BertConfig(
        vocab_size=len(vocab), hidden_size=16, num_hidden_layers=1, num_attention_heads=2,
        intermediate_size=16, max_position_embeddings=32, num_labels=1,
    )
    BertForSequenceClassification(config).save_pretrained(model_dir)
    # Same calls as LocalCrossEncoderReranker in backend/rerankers.py.
    scores = CrossEncoder(str(model_dir)).predict(
        [("invoice", "power bill"), ("invoice", "bill")], show_progress_bar=False
    )
    assert len(scores) == 2, scores

assert SparseTextEmbedding.list_supported_models()
print("extras ok")
