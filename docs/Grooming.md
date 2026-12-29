# Library Grooming

The Library page provides vocabulary maintenance for your Paperless-NGX metadata — finding and merging duplicate tags, correspondents, and document types; generating consistent descriptions; and scanning for documents that are mis-tagged or missing a tag they should have.

Grooming is **off by default** and gated behind a dedicated `can_groom` permission flag.

---

## Enabling grooming

1. Go to **Settings → Library & Grooming**
2. Turn on **Enable grooming**
3. Save

The Library page appears in the navigation for users with the `can_groom` permission. Paperless-NGX admins are automatically granted `can_groom` when `sync_ng_admins` is on.

---

## Descriptions

Every entity (tag, correspondent, document type) can have a plain-language description that defines what it means — for example:

> **Tag: Steuer / Tax**  
> "Documents related to German income tax returns, VAT filings, tax assessments, and correspondence with the Finanzamt."

Descriptions serve three purposes:
1. They give humans a consistent, searchable definition of what the entity covers.
2. They're embedded as vectors and used by the **mismatch scan** to find documents that should (or shouldn't) carry the entity.
3. They're listed next to the name in the **document analysis** prompt (cut to 120 characters), so the LLM can tell similar entities apart. Put what distinguishes the entity first.

**Exclude from grooming and analysis** also stops the analysis from offering the entity: it is left out of the lists and of the similar-document examples. A document that already carries it still shows it as current metadata, so the suggestion can keep it. The inbox tag counts as excluded. Both effects apply only while grooming is enabled.

The descriptions are sent to the LLM with every analysis and stored with the suggestion's prompt, which anyone with queue access can read. Check generated ones for details that do not belong there.

### Generating descriptions

In **Library → Descriptions**, select one or more entities and click **Generate descriptions**. Paperless IQ samples a few representative documents (controlled by `grooming_desc_sample_docs`, default 5) and asks the LLM to write a description based on their content.

Generated descriptions are always editable — you can refine the output before saving. Edited descriptions trigger a re-embed of the entity vector automatically.

**LLM cost:** description generation is the **only LLM call in the grooming pipeline**. Everything else (dedup, mismatch scan) is pure vector math using data that already exists.

---

## Deduplication

The **Dedup** tab in Library finds entities that are likely to be duplicates of each other:

- **Name-based duplicates** — fuzzy string similarity above `grooming_dedup_name_threshold` (default 0.85). Catches "Invoice" / "Invoices", "Rechnung" / "Rechnungen".
- **Short and full correspondent names** — "Example" / "Example Insurance Ltd.", if no other correspondent starts with the same words. Listed as a name-based duplicate despite the low similarity.
- **Embedding-based duplicates** — cosine similarity between entity vectors above `grooming_dedup_embed_threshold` (default 0.90). Catches semantically equivalent entities with different names, like "Deutsche Telekom AG" / "Telekom AG", or "Health Insurance" / "Krankenversicherung".

Embedding-based dedup only works for entities that have a generated description (and thus a vector). Name-based dedup is always available.

### Merging duplicates

Select a cluster of duplicates, choose the **canonical** entity (the one to keep), and click **Merge**. The confirmation dialog shows how many documents carry at least one of the entities to be removed; if that number cannot be determined, it says so and you can still merge. A document with two of the removed tags counts once in the dialog, but twice in the "documents updated" message after the merge. Once confirmed, Paperless IQ:

1. Calls the Paperless-NGX bulk edit API to replace every occurrence of the "loser" entities with the canonical one
2. Records audit entries for every affected document
3. Schedules the affected documents for re-embedding (respecting your embedding refresh mode)
4. Deletes the loser entities from Paperless

Merges cannot be undone automatically, but the audit log records every changed document so you can identify what was affected.

---

## Mismatch scan

The mismatch scan checks your document archive for:
- Documents that **should** carry a tag/correspondent/type but don't (**add** suggestions)
- Documents that carry a tag/correspondent/type that doesn't match their content (**remove** suggestions)

**Key property: zero LLM, zero new embeddings.** The scan works by taking each entity's stored description vector and querying the document chunk vectors that already exist in your index. No additional API calls are made.

### How the scan decides

A document's score is how closely its best passage matches the entity's description. To find documents to **add**, the scan looks at the most similar chunks of the whole archive (`grooming_scan_top_k`, default 100). Documents that already carry the entity are all scored, however many there are. A document that is not indexed has no score and is never flagged.

**Add suggestion:** a document scores above `grooming_add_threshold` (default 0.80) and is supported by at least `grooming_min_supporting_chunks` chunks (default 2), but doesn't already have the entity.

**Remove suggestion:** a document currently has the entity and either

- scores below `grooming_remove_threshold` (default 0.35), or
- is in the bottom `grooming_remove_percentile`% (default 10) of its *cohort* — all documents with this entity — **and** scores clearly below the rest of it. If all documents of a tag fit about equally well, nothing is suggested. This needs at least 10 documents; a percentile of `0` switches the rule off.

For correspondents and document types the same test leads to a **replace** or **needs decision** suggestion.

A tag is never suggested for removal when its name is a whole word of the document's correspondent (tag `Office`, correspondent `Office for Social Affairs`). Parts of compound words do not count.

**Hysteresis:** the add and remove thresholds must be separated (the validator enforces `add > remove`). The gap between them is a "don't touch" zone that prevents the same document from flip-flopping between add and remove suggestions.

### Dry run

Before running a real scan, use **Library → Scan → Dry run** to preview scored candidates without creating any queue suggestions. This lets you tune the thresholds against your actual data and corpus before committing.

### Running the scan

Click **Scan now** for an immediate full scan. Results land in the approval **Queue** page as normal suggestions — approve or reject them like any other suggestion.

**Max suggestions per run** (`grooming_max_suggestions_per_scan`, default 50) caps how many suggestions are created per scan, prioritising the candidates with the highest confidence (largest delta from threshold). This prevents flooding the queue on a first scan of a large archive.

### Scheduled scans

Set a cron expression for `grooming_scan_cron` to run scans automatically. Scheduled scans are **incremental** — only entities that are new, or whose description changed, or whose associated documents were re-embedded since the last scan are re-examined. Manual *Scan now* is always a full scan.

### Dismissals

When you reject a grooming suggestion, the dismissal is recorded permanently — the same suggestion won't resurface on future scans. Set `grooming_resuggest_after_days` to a non-zero value if you want dismissed suggestions to be reconsidered after a period of time.

---

## Backend compatibility

The mismatch scan requires vector similarity queries:

- **Qdrant backend:** full support, including the cohort rule for tag removal
- **ChromaDB backend:** full support for correspondents and document types; tags are only removed below the absolute threshold
- **Bedrock KB backend:** the scan is disabled on Bedrock KB (no filterable vector queries)

For the most complete scan results, use the Qdrant backend.

---

## Recommended workflow

1. **Start with descriptions** — generate descriptions for your most important entities (high-volume tags, frequently used correspondents)
2. **Run a dry scan** — preview what the scan would suggest and tune `grooming_add_threshold` / `grooming_remove_threshold` to fit your corpus
3. **Run a full scan** — review and process the first batch of suggestions in the Queue
4. **Check dedup** — look for name-based duplicates; merge any found
5. **Iterate** — generate descriptions for more entities, re-scan, adjust thresholds if needed
6. **Set a schedule** — once calibrated, set `grooming_scan_cron` for ongoing maintenance
