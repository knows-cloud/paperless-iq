# Document Analysis

Paperless IQ analyses documents from your Paperless-NGX archive and produces structured metadata suggestions: title, tags, correspondent, document type, storage path, document date, and any custom fields. Nothing is written to Paperless automatically unless you enable auto-apply — every suggestion lands in the **approval queue** first.

---

## How the pipeline works

```
Document → Fetch OCR / render pages → Smart entity pre-selection
         → Earlier corrections → Assemble prompt → LLM → Parse JSON
         → Apply creation policy → Queue suggestion
```

1. **Fetch** — the backend fetches the document's metadata from Paperless NGX in a single API call. The OCR text is already included in the response (`content` field) — no separate content request is made.

2. **Smart entity pre-selection** — instead of sending your full list of tags, correspondents, and document types to the LLM (which can be hundreds of items), the vector store is queried for the most similar previously-indexed documents, using the first three chunks of the document's text (sender, subject) rather than the whole text. Those documents are listed in the prompt as ranked examples with their metadata and vote counts ("Correspondent Example Ltd: 7 of 10"), and their entities are offered, plus the most used ones as a fallback, keeping the LLM context tight and suggestions accurate. The document being analyzed is never one of them. Controlled by `similar_docs_count`, `similar_docs_min_score` and `frequency_fallback_count` in Settings. With [grooming](Grooming.md) enabled, offered entities carry their description and excluded ones are not offered.

3. **Earlier corrections** — up to five of your latest changes to suggestions are listed in the prompt as "suggested X, user set Y". They come from the similar documents above, and from documents whose correspondent or document type matches the most frequent one among those or the one already on this document. Values you set that name an entity deleted, merged or excluded since are not offered again. There is nothing to set up; the list fills as you correct suggestions in the queue. Rejected and auto-applied suggestions do not count.

4. **Prompt assembly** — one prompt, always in this order: the instruction (your prompt template), the field rules (per-field instructions, output language), the available entries, the similar documents, earlier corrections, the current metadata and last the document text. See [Prompt templates](#prompt-templates).

5. **LLM call** — the prompt is sent to your configured LLM provider. The LLM returns structured JSON with suggested values for each metadata field, and for each field how sure it is (`high`, `medium`, `low`) and a short quote from the document. A quote that is not in the document text is discarded. The confidence is the model's own estimate, not a checked one. Both are stored with the suggestion and returned by the queue API (`confidence_json`, `evidence_json`), and the Queue page shows them.

   The analysis **fails** if the reply is not a JSON object, has no value for any field or has a field of the wrong type, and if the tags, correspondents or document types cannot be read from Paperless. A failed analysis stores no suggestion and writes nothing; a re-analysis keeps the old suggestion. Automation [tries again](Automation.md#retries).

6. **Creation policy check** — if the LLM suggests a value that doesn't exist in Paperless (a new tag, a new correspondent), the configured creation policy decides whether it's allowed (`allow_new`) or matched to an existing name and dropped if there is none (`existing_only`).

   **Custom fields are only filled, never invented.** The analysis keeps the fields that exist in Paperless (ignoring case and surrounding spaces, in the spelling Paperless uses) and drops every other one; the log names it without its value. If the definitions cannot be loaded, the suggestion has no custom fields. One exception: a valid `YYYY-MM-DD` value that the model put into a field called `created` or `Date / Created`, which Paperless does not have, becomes the document date, unrated, unless the reply already has a valid date. Creation policies do not cover custom fields.

With the [contracts module](Contracts.md#what-happens-when-a-document-is-analyzed) on, one more step follows: the model's values for the five contract fields are dropped, and contract documents get them from a separate extraction.

7. **Queue** — the suggestion is stored in SQLite and appears in the **Queue** page. If auto-apply is on and the suggestion passes its [rules](#auto-apply), the inbox poller or batch job applies it to Paperless without manual review.

---

## Prompt templates

The template (global, or per document type) is only the instruction. Paperless IQ adds everything else after it. Your own template should still name the fields and ask for one JSON object, as the built-in one does: not every model or compatible server applies the provider's structured output, and an answer in prose then makes the analysis fail.

- **`{content}`:** a template with this placeholder gets all added parts, in the order above, at that place. In such a template every other brace must be doubled (`{{`, `}}`).
- **Long documents:** if the text exceeds `context_window_chars`, the first 70 % and the last 30 % of that budget are kept, with a marker in between.

**Updating from an earlier release:** the built-in template no longer contains a JSON example.

- An untouched built-in template that was saved with your settings is replaced automatically.
- Templates you wrote or changed (including a translated one) stay as they are and keep working. Their text is now followed by the rules and context, with the document last. To get the new built-in text, empty the global template field and save.
- A JSON example left in your own template may contradict the enforced format (for example `"storage_path": "... or null"`). Correct that part, or replace the example with a prose list of the fields; keep the request for one JSON object.

---

## OCR mode vs. Vision mode

### OCR mode (default)

The document's existing OCR text from Paperless NGX is sent to the LLM. This is fast and cheap — no additional API calls for document rendering.

OCR mode works well when Paperless has already produced good text for the document. It fails (or produces poor suggestions) on:
- Image-only PDFs (scanned documents where Tesseract produced empty or garbled text)
- Handwritten documents
- Documents where the embedded text is corrupted

### Vision mode

For documents where OCR text is unreliable, Paperless IQ can render each page as an image and send it to a vision-capable LLM. The pipeline has two phases:

1. **Transcription** — the vision LLM reads the rendered pages and produces clean plain text
2. **Analysis** — that text is fed through the standard analysis pipeline (smart entity selection, prompt assembly, LLM call)

Vision mode requires a vision-capable model: multimodal Ollama models, Claude 3/4 via Anthropic or Bedrock, GPT-4o via OpenAI.

**Trigger:** In the **Manual** page, every document has an option to force vision analysis regardless of the default mode. The default mode (OCR or vision) can be set globally, or overridden per document type in Settings → Metadata Rules.

**Cost warning:** when a document exceeds `vision_max_pages_warning` pages (default 5), the UI shows a confirmation dialog before proceeding, because multi-page vision calls can be expensive.

**Tuning:** rendering DPI and pages per LLM call are configurable in Settings.

---

## The approval queue

The **Queue** page lists every pending suggestion. For each document you can:

- **See the suggested values**; for tags, which ones are added, kept or removed compared with the document
- **Edit any field inline** before approving (title, tags, correspondent, document type, storage path, document date, custom fields)
- **Check the document date** — the date the analysis read from the document. It replaces the date in Paperless on approval (also with auto-apply). Leave the field empty to keep the current date
- **Approve** — writes the suggestion back to Paperless NGX via its API and records an audit entry
- **Reject** — dismisses the suggestion without touching Paperless

**Custom fields:** approving a suggestion (also in bulk or with auto-apply) writes the custom fields it names and keeps the document's other ones. A named field with an empty value is cleared, so check the card against the document before you approve. If Paperless IQ cannot read the document to get its current fields, the approval fails and the document is not updated. A row you renamed to a new name creates that field on approval, except for the names of built-in fields (title, tags, correspondent, document type, storage path, created, `Date / Created`, content; `_` counts as a space): that row is skipped and the rest is written. A custom field of such a name that already exists in Paperless works as usual.

**Confidence:** a field rated `medium` or `low` is marked, as is a value the model did not rate. Where the model quoted the document, hover, focus or tap the mark to read the quote (for `high` fields the mark is called *Source*). The mark disappears once you change the value. A suggestion without any rating (grooming, or analysed before ratings existed) says so once. **Only uncertain** hides the documents whose suggestions are rated `high` in every field.

**Suggestion stacking:** if the same document is analysed more than once, all suggestions are shown as tabs ordered chronologically (newest first and active). Changed fields are highlighted so you can see exactly what differs between runs. Approving one tab supersedes the others.

**Bulk approve:** approves the documents shown on the page, each with its open tab, after a confirmation. By default it takes only suggestions rated `high` in every field. The others need the switch in the confirmation, which is off each time: uncertain or unrated ones, cards you changed (fields, tags or a vision run), suggestions that would overwrite the document text, suggestions that would remove all tags, and suggestions with custom fields. A grooming suggestion that only adds tags is left out altogether while the document's current tags are not loaded. The cards are locked while the approvals run. The queue shows 20 suggestions at a time; the next ones appear after approval.

**Accepted unchanged:** the Processing page shows, per field, the share of approved suggestions you kept as they were (all custom fields count as one field). Rejected suggestions, auto-apply and grooming suggestions are not counted. Counting starts with the first approval after the upgrade. The suggested and applied values stay in Paperless IQ's database and are not removed by the audit-log retention.

---

## Auto-apply

When **Auto-apply** is enabled (Settings → Automation), the inbox poller, the batch job and retries of failed analyses apply suggestions to Paperless right after analysis. The queue still records them for audit purposes, and they arrive pre-approved. Analyses you start on the **Manual** page are never auto-applied.

**Suggestions to apply** decides which ones:

- **Only if the model is sure of every field** (default): every field with a value (title, tags, correspondent, document type, storage path, document date and each custom field) must be rated `high`. One field rated lower, or not rated, keeps the whole suggestion **pending**; nothing is written in part. Contract fields added by the contracts module count as `high`.
- **All, even unsure ones:** the ratings are not checked.

With either choice, a suggestion stays **pending** if it has no tags (the contracts module's `Fristen prüfen` alone does not count), if it carries transcribed document text, or if none of its tags can be found or created in Paperless when it is written. The log says why. You can still approve it by hand, also with an empty tag list, which then removes all tags.

Custom fields that the model left empty are removed from a suggestion before it is auto-applied, so the document keeps the values it has. A suggestion that waits in the queue keeps them, and approving it by hand clears those fields.

The rating is the model's own judgement: `high` does not guarantee a correct value.

Use auto-apply only after validating analysis quality on a sample of your documents. A mistake with auto-apply on can update metadata on many documents before you notice.

---

## Per-field instructions

In **Settings → Prompts & Fields**, you can give the LLM explicit instructions for each metadata field. For example:

- `Correspondent`: "Always use the full legal company name, not abbreviations. 'Deutsche Telekom AG' not 'Telekom'."
- `Storage Path`: "Use format `invoices/YYYY/MM-correspondent-title`"
- Custom field `Contract End Date`: "Extract the contract termination date, not the signing date. Format as YYYY-MM-DD."

The options of select custom fields are passed to the LLM automatically, written as in Paperless and never translated into the target language. You don't need to repeat them; an instruction is only useful to explain when to choose which, e.g. "`Yearly` also for contracts that renew every 12 months".

These instructions are part of every analysis prompt. A `Date / Created` instruction must keep the format `YYYY-MM-DD`, otherwise the date is dropped. Per-document-type prompt templates let you go further — different instructions for invoices vs. contracts vs. letters.

---

## Creation policies

Three policies control what happens when the LLM suggests a value that doesn't yet exist in Paperless:

| Policy | Behaviour |
|--------|-----------|
| `existing_only` (default) | The value is replaced by the existing name it stands for (see below). If there is none, it is discarded. |
| `allow_new` | The value is kept in the suggestion. On approval, Paperless IQ creates the tag / correspondent / document type in Paperless before writing the metadata. |

With `existing_only`, a suggestion counts as an existing name if it differs only in case, accents, umlauts written as ae/oe/ue, separators ("Home-Office" → "Home Office"), one added or missing letter in a longer word ("Invoices" → "Invoice") or a two-letter ending on a very long one, with the same numbers. A changed letter, or an extra or missing word, never matches. Correspondents also match short and full names ("Example" ↔ "Example Insurance Ltd.") if one is the beginning of the other, word for word. If two names match equally well, the value is discarded. A short name can belong to a different organisation that starts with the same words, so check this before you rely on auto-apply.

Set per entity type in **Settings → Metadata Rules**. Suggested-but-new values are visually flagged in the queue (yellow) so you can review them before approving.

---

## Manual analysis

The **Manual** page lets you trigger analysis on any document in your archive — useful for:
- Documents that arrived before automation was enabled
- Re-analysing documents after changing the prompt or LLM model
- Documents where the automatic analysis produced a poor result

You can filter by tag to narrow the list, select multiple documents, and queue them for analysis in bulk. Per-document overrides for provider, model, and analysis mode are available when analysing a single document.

---

## Measuring suggestion quality

For developers and operators: a command line run that analyzes documents you have already sorted, as if they were new, and compares the suggestions with what is on them. Use it before and after a change to prompts, model or settings.

```bash
docker compose exec paperless-iq python -m backend.eval suggestions --n 50 --out /data/eval/results
```

In a source checkout with its own database and index: `uv run python -m backend.eval suggestions` (`PAPERLESS_URL` and `PAPERLESS_TOKEN` must be set; results go to `data/eval/results/`, which git ignores). `--n` defaults to 50.

- **Documents:** those without the configured inbox tag. The same ones are picked on every run; new documents in the archive replace only a few of them. Set the inbox tag first, otherwise unsorted documents are scored too.
- **Blind:** the analyzer gets the OCR text only, and the document is left out of the similar-documents search. Per-document-type prompt templates therefore do not apply. Corrections recorded for the document itself are left out too.
- **Descriptions:** to measure them, compare a run with `grooming_enabled` off and one with it on. Generated descriptions may have sampled a document under test, which flatters the result.
- **Read-only:** nothing is written to Paperless and no suggestion is added to the approval queue.
- **Cost:** one LLM call and up to three search query embeddings per document. It uses the normal OCR analysis, not Vision mode, and needs an embedding provider and a vector index, so run it while no indexing is running (local Chroma store).

The table on stdout shows document IDs, figures and the **names of your custom fields**; check those names before you share it. The JSON file also holds the current and suggested values and the settings used. Treat it as private.

| Metric | Meaning |
|--------|---------|
| `correspondent`, `document_type`, `storage_path` | Share of exact matches (ignoring case), among the documents that have a value |
| `tags_precision`, `tags_recall`, `tags_f1` | Over all tags of all documents; the inbox tag is not counted |
| `field: <name>` | Share of matches among the documents with a value. Numbers are compared as numbers, without the currency; document links are not scored |
| `similar search used` | Documents for which similar documents fed the prompt. 0 means smart entity selection is off, the index is empty or the store is Bedrock Knowledge Bases |
| `earlier corrections used` | Documents whose prompt listed earlier corrections. 0 means the run says nothing about their effect |
| `similar search failed`, `errors` | A failed analysis counts as a miss. Either of the two makes the exit code 1 |

### Can `high` be trusted?

Below the metrics, the table shows how often the model was right at each confidence level (`high`, `medium`, `low`, `unrated`), over all values and per field. Read it before you turn on [auto-apply](#auto-apply).

- A cell `9/10 +2` means: 10 suggested values could be checked and 9 were right; 2 more were suggested where the document has no value. Those are neither right nor wrong (**no reference**). `share correct` is 9/10 as a number.
- Correspondent, document type, storage path, custom fields and tags are scored, compared as in the metrics above. **Tags count as one value**, as they have one rating and are written as one list: right only if the suggested set is exactly the document's set, without the inbox tag.
- Title and date are not scored, although the `confident` rule checks their rating too. A failed analysis counts in no level.
- `pass the confident rule`: analysed documents that auto-apply would write with `auto_apply_scope = confident`, whatever your settings are now.
- `no scored value wrong`: of those, the documents without a wrong value. Their values without a reference, titles and dates are unchecked, so this is an upper bound for "written correctly".

Limits: the run is blind, while in the inbox the model also sees the metadata a document already has. The contracts module and Vision mode are not part of it. With few values in a cell the share says little, so raise `--n`. The JSON file has the same figures under `confidence` and `confident_gate`, and `ratings` and `passes_gate` per case.

Check stderr for warnings: if Paperless does not return its entity lists or the LLM answer cannot be read, the scores are too low although `errors` is 0.

The LLM's answers vary between runs, so compare differences over enough documents.

---

## Audit log

Every metadata write is recorded in the **Audit** page:
- Old value → new value for each changed field
- Whether the change came from a manual approval, auto-apply, or a webhook trigger
- Linked to the originating suggestion

Audit entries are pruned after `audit_retention_days` (default 180 days, minimum 30).
