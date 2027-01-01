# Discovery — Conversational Document Search

Discovery lets you ask natural-language questions about your document archive and get grounded, cited answers. It's a retrieval-augmented generation (RAG) pipeline with multi-turn conversation support, automatic query reformulation, and long-term memory. It needs the [ChromaDB or Qdrant vector store](Vector-Stores); it does not work with Bedrock Knowledge Base.

---

## How it works

### Per-question flow

```
Question → (Rewrite follow-up / read filters) → Retrieve relevant memories
         → Vector search
         → LLM call with context + history
         → Answer + source citations
         → Append turn to session
         → (Compress if session is long)
```

1. **Session** — each conversation is a server-side session. **New conversation** closes it and starts fresh. The web page cannot reopen an earlier conversation: leaving or reloading the page starts a new one. API clients continue a session by sending its `session_id`.

2. **Query rewrite** — every follow-up question (the conversation already has earlier turns) is first turned into a standalone search query with one LLM call, so "when does that expire?" searches for the contract you were talking about. The call sees the same recent turns (each shortened) and summary of older ones as the answer; it uses the **Utility model** ([[Settings#llm]]) if one is set. The first question of a conversation is always searched as typed; the same model reads only the [search filters](#search-filters) from it, unless **Read search filters from the first question** ([[Settings#similarity-search-tuning]]) is off. That call waits at most 30 s (less with a lower LLM timeout). If a call fails or its reply is unusable, the question is searched as typed, without filters. The answer is always generated for your own wording.

3. **Memory retrieval** — facts from past conversations that match the (rewritten) question are fetched from the memory store and injected into the system prompt. Only facts above a relevance threshold are included.

4. **Vector search** — the (rewritten) question is embedded and used to find the most relevant document chunks from your archive; if the question asked for [search filters](#search-filters), matching documents come first. The number of results, minimum score, and whether to use hybrid search are all configurable.

   If the search finds nothing, no answer is generated: the page says so in your interface language, and the question is not added to the conversation. API clients of `POST /api/discover` get `no_results: true` with an empty `answer`.

5. **LLM call** — the configured LLM receives: the system prompt (instructions + memories + any rolling summary of older turns) + the most recent turns + fresh document context. With Qdrant, each matching chunk comes [with the text before and after it](Vector-Stores#passages-in-discovery). Each passage in that context starts with the document's title, correspondent, type and date (as far as they are set), so the model can answer questions such as "the latest invoice from that company" for the passages it was given. It generates an answer with inline citations of these passages.

6. **Source citations** — see [Citations and sources](#citations-and-sources).

---

## Citations and sources

The documents sent to the model are numbered, their passages lettered: `[1a]` and `[1b]` are two passages of the first source, `[2a]` one of the second. The answer cites these labels.

- The sources list belongs to the latest answer. Each entry is a document. It shows the passages the answer cites, as the model read them (the best one if the answer cites only the document); a click on a citation jumps to the document. Deep-links open it in Paperless NGX.
- A document the answer does not cite is greyed out, marked "not cited" and shows its best passage.
- A number that stands for no source is removed from the answer. A letter that stands for no passage is dropped, so the citation names the document only. Numbers in brackets with four or more digits (years) and text in code spans are left alone. A bracketed number with up to three digits that a document itself contains, quoted in an answer, is treated like a citation.
- Whether a passage really supports the sentence that cites it is not checked.

A custom [Discovery system prompt](Settings#prompts--fields) that asks for `[1]` keeps working: it cites the document, and the sources list shows its best passage.

---

## Search filters

Discovery reads filters from your question: correspondent, document type, tags and a range of document dates ("all invoices from that company in 2025").

- Names must stand for an existing Paperless entity; small spelling differences are tolerated, and a correspondent may be given by its short name. A name that matches nothing, or more than one entity, is ignored. The model does not get the list of your entities, so a word that differs from your name for it (another language, a synonym) does not match.
- Matching documents come first. If they do not fill the result list, other documents follow, so a wrong filter cannot empty the answer — but it does decide what the answer sees first.
- Follow-up questions get filters with the query rewrite. The first question of a conversation costs one additional short LLM call for them; switch **Read search filters from the first question** off to save it (then it has no filters).
- ChromaDB applies correspondent, document type and document dates, but not tags. The date filter needs an indexed document date, see [[Vector-Stores#search-filters-in-discovery]].

The server log names the kinds of filters taken from a question (not their values); the [debug view](#debug-view) shows the values the store applied.

---

## Debug view

Paperless NGX admins (superuser or staff) see a **Debug view** switch on the Discovery page; with login disabled it is always there. While it is on, each new answer has **Search details** below it:

- the query that was searched (the rewritten one for a follow-up),
- the filters the vector store applied (none if the filtered search failed; the server log says why),
- every chunk the search fetched, also those cut by the min score, the reranker or the context budget, with its dense, sparse and rerank score. `[2]` marks a chunk whose document is source 2 of the answer.

The dense score is the similarity on a 0–1 scale. The sparse score is the raw keyword score and exists only with Qdrant hybrid search; a dash there means the chunk shares no term with the query. The rerank score needs a reranker. With filters, a column marks the chunks the filtered search found; the others filled up the list. If looking up the dense and sparse scores fails, the chunks are still listed, but these columns can be empty; the answer is the same as without the view, and the server log has a warning.

With Qdrant hybrid search the view costs extra searches and embedding calls, so leave it off otherwise. Nothing of it is stored, and it is not written to the log.

API: `"debug": true` in the body of `POST /api/discover`; everyone else gets a 403.

---

## Multi-turn conversations

Conversations are unlimited in length. The context window is managed automatically:

- The most recent **8 messages** (4 questions with their answers) are included verbatim
- When the window exceeds that, older messages are **compressed into a rolling prose summary** by the LLM — so the gist is preserved but context stays bounded. If that call fails, those messages are dropped and the previous summary is kept
- The summary is carried forward and prepended to every subsequent call

This means you can have long, branching conversations without hitting model context limits or paying for exponentially growing context.

---

## Long-term memory

When a session is closed (**New conversation**), or has been idle for 24 hours, Paperless IQ extracts memorable facts from the conversation (its summary and recent messages) and deletes the session. Examples of what gets stored:

> "Telekom contract ends 2025-08, €30/month"  
> "Home insurance renewed automatically unless cancelled by October"  
> "Annual tax deadline in Germany is 31 July for self-employed"

**Deduplication:** each new fact is compared against existing memories by cosine similarity. If a near-duplicate already exists, it updates the existing memory rather than adding a copy.

**Injection:** with every question, memories relevant to it (for a follow-up: to the rewritten question) are semantically retrieved and injected into the system prompt. The model starts each conversation with prior context from day one.

**Management:** go to **Settings → Memories** to see every stored fact. You can edit, delete, or clear all memories. A global toggle (`memory_enabled`) enables or disables the entire feature.

---

## Re-ranking

Re-ranking improves retrieval precision by rescoring the top-K retrieved chunks as `(query, passage)` pairs, so the model sees only the most relevant passages. The reranker reads each passage below the same `Title | Correspondent | Type | Date` line as the answering model.

The methods:

| Method | Description | Recommendation |
|--------|-------------|----------------|
| `llm` | Uses your configured chat LLM to rate passages listwise | Cheapest operationally; no extra deps. Default. |
| `local` | Cross-encoder (by default `bge-reranker-v2-m3`) runs in-process on CPU | Higher quality; adds latency; saturates CPU on busy boxes. |
| `api` | Amazon Bedrock Rerank API | Good quality; per-call AWS cost; requires Bedrock as LLM provider. |
| `cohere_api` | A rerank server with the Cohere format (Cohere, Jina, vLLM, Infinity) | For a self-hosted or hosted reranker. |
| `tei` | A Hugging Face Text Embeddings Inference server | Use this, not `cohere_api`, for TEI. |

Re-ranking is **off by default**. Enable it in **Settings → AI Provider → Similarity Search Tuning → Re-ranking**; endpoints, keys and limits are in [[Settings#re-ranking]].

> **Latency warning:** `local` reranking is CPU-bound. If automation is also running (continuous inbox polling), it shares the same CPU and both paths contend. Switch to `llm` rerank if Discovery feels sluggish.

---

## Search quality tuning

These settings are applied **live**; only hybrid search needs a re-index:

| Setting | What it does |
|---------|-------------|
| **Overfetch multiplier** | In Discovery it only matters with re-ranking: the reranker scores the largest of `top_n × multiplier`, **Re-rank top K** and `4 × top_n` passages. Higher = better recall, more reranker time. Without re-ranking, Discovery fetches `4 × top_n`. |
| **Discovery context budget** | How much document text the model gets to read, in estimated tokens (default `8000`). At most 3 matching passages per document. A local model needs a context window that holds it. |
| **Discovery top N** | How many passages there are to choose from: `4 × N` (default `N` = 8). Raise it for questions that span many documents, or together with a larger context budget. |
| **Min Score** | Drops results below this score. ⚠️ The meaning of the score depends on the mode — see below. |
| **Hybrid search** (Qdrant only) | Combines dense semantic vectors with sparse BM25 keyword vectors via RRF fusion. Better recall on exact terms. Requires a re-index to build sparse vectors. Set the [keyword search language](SETTINGS.md#similarity-search-tuning) to the language of your documents. |

### Understanding "Min Score"

`search_min_score` is frequently misunderstood because its meaning changes with the active mode:

| Mode | What the score is |
|------|------------------|
| Dense only | `(cosine + 1) / 2` — inflated: unrelated docs score ~0.5, loose matches ~0.6–0.8 |
| Hybrid, no rerank | The percentage in the sources list is the RRF score min-max normalised per search, so the top result is **always 100 %**. Min Score compares the dense `(cosine + 1) / 2` instead. |
| Reranker on | The reranker's score overrides the above. LLM reranker: `rating/10`. Local cross-encoder: calibrated sigmoid. Bedrock and rerank servers: their relevance score, limited to 0–1 for servers. |

**Practical advice:**
- Without a reranker, in dense-only and hybrid mode, a threshold of `0.45` is quite permissive (unrelated docs naturally score ~0.5).
- Min Score also applies to documents matching a [search filter](#search-filters).
- For better relevance gating, enable a reranker rather than chasing a higher `min_score`.

See [[Settings#similarity-search-tuning]] for full details.

---

## Embedding refresh and search quality

Discovery search quality depends on your documents being embedded with the **current embedding model**. If you change the model (or chunking settings), existing vectors become inconsistent with new ones. After any such change:

1. Go to **Settings → Access Control**
2. Click **Reindex all documents**

If you just changed metadata via the approval queue (not the embedding model), the embedding refresh mode controls when those documents get re-embedded with their updated metadata prefix — see [[Settings#embedding-refresh]].

---

## Rating answers

Every answer on the Discovery page has thumbs below it. A rating becomes a case in the [cases file](#cases-file), so the set you measure retrieval with grows as you use Discovery.

- **👍** saves the question with the documents the answer cites as the expected ones. An answer without citations has no 👍.
- **👎** asks which document holds the answer: pick one of the answer's sources, or search Paperless by words in the document. Only picking one saves anything; a 👎 alone is not recorded.
- For a follow-up question, the earlier turns are saved too (the last 8 messages; questions without an answer are left out). A long conversation also has a summary of older turns, which is not part of the case.

The file is stored on the server, next to the database (`/data/eval/discovery_cases.jsonl` in the container). It holds your questions and parts of the answers, so treat it like your documents. Everyone who may use Discovery can add to it. There is no page to view or undo a rating; edit the file to remove a case. The same case is stored once, and ratings stop being saved when the file reaches 5 MB.

API: `POST /api/discover/feedback` with `question`, `expected_doc_ids` and optionally `history`. The document IDs are checked against Paperless.

---

## Measuring retrieval quality

For developers and operators: a command line harness that scores Discovery on your own archive, so a change to search or prompts can be compared before and after.

### Cases file

One JSON object per line, in `eval/discovery_cases.jsonl` next to the database: `/data/eval/` in the container, `data/eval/` in a source checkout (ignored by git — it holds your own questions; keep it out of commits and issues). [Rating answers](#rating-answers) fills it, and you can edit it by hand. Synthetic example:

```json
{"question": "When does the household insurance contract end?", "expected_doc_ids": [101], "expected_phrase": "ends on 31 December"}
{"question": "And what is the notice period?", "expected_doc_ids": [101], "history": [{"role": "user", "content": "Show me the household insurance."}, {"role": "assistant", "content": "It is a contract with Example Insurance [1]."}]}
```

| Field | Required | Meaning |
|-------|----------|---------|
| `question` | yes | The question as typed in Discovery |
| `expected_doc_ids` | yes | Paperless document IDs that should be found (at least one) |
| `expected_phrase` | no | Text that must reach the LLM, compared ignoring case and line breaks. Copy it from the document's OCR text |
| `history` | no | Earlier turns (`role`: `user` or `assistant`, `content`) for a follow-up question; the last 8 count |

### Running it

The harness uses the settings, the providers and the vector index of the installation, so run it where those are, normally inside the container:

```bash
docker compose exec paperless-iq python -m backend.eval retrieval --out /data/eval/results
```

It reads the cases file above; `--cases` names another one. To bring your own file: `docker compose cp discovery_cases.jsonl paperless-iq:/data/eval/` (this replaces the collected cases).

In a source checkout that has its own database and index: `uv run python -m backend.eval retrieval` (results go to `data/eval/results/`). `--top-n` defaults to the [Discovery top N](#search-quality-tuning) setting, which the web page uses.

- Each case costs two LLM calls (the answer and the rewrite or filter analysis), plus embeddings and possibly reranking. A case without `history` costs one with the filter analysis off.
- `--question-analysis on|off` overrides [`discovery_question_analysis`](#search-filters) for one run without saving it; by default the stored setting applies. Run both to compare.
- Correspondent, type and tag [filters](#search-filters) need the entity names from Paperless, read with `PAPERLESS_URL` and `PAPERLESS_TOKEN` (set in the container). Without them the run warns and uses date filters only.
- Long-term memory is off during a run, and the sessions the run creates are deleted. If a delete fails, the run goes on and logs a warning with the session ID; like any other session, that one can later be turned into long-term memories.
- With the local Chroma store, run it while no indexing is running.

### Output

A table on stdout (case numbers and figures only, no questions or titles) and a JSON file per run with the settings used, the questions, the retrieved document IDs and the answers. Treat the JSON file as private.

| Metric | Meaning |
|--------|---------|
| `recall@k` | Share of the expected documents among the first `k` sources, averaged over the cases |
| `mrr` | Mean of 1 / position of the first expected document (0 if it is missing) |
| `passage_in_context` | Share of the cases with an `expected_phrase` whose phrase was in the context sent to the LLM |
| `correct_citation` | Share of cases where the answer cites at least one expected document |
| `errors` | Cases whose request failed; they count as misses, and the exit code is 1 |

Retrieval figures repeat on an unchanged index unless an LLM is involved in retrieval (LLM reranking, the query rewrite of cases with `history`, the filter analysis of the others). Answers, and with them `correct_citation`, vary between runs.

---

## Accessing Discovery

The **Discovery** page is visible to users with the `can_discover` permission flag. Paperless-NGX admins get it automatically when `sync_ng_admins` is on.
