# Automation

Paperless IQ can process documents automatically — either by watching for new arrivals on an inbox tag, or by running analysis on a schedule. Both mechanisms are configured in **Settings → Automation**.

---

## Inbox poller

The inbox poller continuously watches your Paperless-NGX instance for documents that carry your configured **inbox tag**. When a new document appears, it is queued for analysis automatically.

**Prerequisites:**
- Set an **Inbox Tag** in Settings → Connection. This is the Paperless-NGX tag that marks "needs processing" — commonly named `Inbox`, `To Review`, or similar.
- Turn on **Automation enabled** in Settings → Automation.

**How it works:**
1. Every `poll_interval_seconds` (default: 10 s), the poller calls the Paperless-NGX API and fetches the documents with the inbox tag.
2. Each one that is new or due for a retry is analysed, and a suggestion is created in the queue.
3. If **Auto-apply** is enabled, the suggestion is applied to Paperless immediately without manual review. The inbox tag is removed from the document after successful processing.

A document counts as analysed once its suggestion is in the queue. Neither the poller nor the batch job analyses it again; you can always re-analyse it on the **Manual** page. If auto-apply then fails, the suggestion stays **pending**.

### Retries

A [failed analysis](Document-Analysis.md) leaves no suggestion. The poller and the batch job try the document again, 5 attempts in total:

| After failure | Next attempt not before |
|---|---|
| 1 | 5 minutes later |
| 2 | 30 minutes later |
| 3 | 2 hours later |
| 4 | 12 hours later |
| 5 | never |

- An analysis cut off by a restart or crash counts as an attempt.
- If Paperless cannot list the inbox, no attempt is counted.
- The reason for the last failure is in the log.
- A document that failed 5 times can be [retried by hand](#failed-analyses) or analysed on the **Manual** page. **Settings → Access Control → Reset seen documents** starts every inbox document over, also the analysed ones.

### Failed analyses

The **Processing** page has a section **Failed analyses**, shown while there is something to report:

- how many documents are waiting for a retry,
- the documents that failed 5 times, newest first (at most 100), with the error, the number of attempts and the time of the last one. The time is empty for documents that failed before this was recorded.

**Try again** and **Try all again** (which includes documents beyond the 100 shown) start one more attempt each, one document after another, in the background. A retry works like the poller's analysis (same queue, same auto-apply rules), also with automation off or without the inbox tag. If it succeeds, the document leaves the list; if not, it stays with the new error. A successful analysis on the **Manual** page or a re-analysis from the queue removes it too.

Seeing the section needs the permission to view or approve the queue; the buttons need the permission to analyze. A restart drops retries that have not run yet.

### After an upgrade

Documents tracked before this version are not analysed again by the poller. Those without a known analysis are still taken by the next scheduled batch.

---

## Scheduled batch analysis

A scheduled batch analyses the inbox documents that are due, at the times you choose. It takes the same documents as the poller, plus those tracked before outcomes were recorded.

**How it works:**
- Set a **cron expression** in Settings → Automation → Schedule.
- When the schedule fires, Paperless IQ analyses all due inbox documents, in groups of `batch_size`.
- The batch job and the inbox poller use the same analysis pipeline — the same LLM call, the same queue, the same creation policies.

The inbox poller and the scheduled batch job run **independently** — you can have both on at the same time.

---

## Cron expressions

Both the batch schedule and the grooming scan schedule use standard 5-field cron expressions (croniter):

```
┌──────── minute (0–59)
│  ┌───── hour (0–23)
│  │  ┌── day of month (1–31)
│  │  │  ┌─ month (1–12)
│  │  │  │  ┌── day of week (0–7, 0=Sun)
│  │  │  │  │
*  *  *  *  *
```

**Common examples:**

| Expression | Meaning |
|-----------|---------|
| `0 2 * * *` | Daily at 2:00 AM |
| `0 3 * * 0` | Every Sunday at 3:00 AM |
| `0 */6 * * *` | Every 6 hours |
| `30 1 * * 1-5` | Weekdays at 1:30 AM |

**Notes:**
- Invalid expressions are rejected on save (422 error) — the field won't accept typos.
- Schedule changes take effect within ~30 seconds without a restart.
- Leave empty to disable the schedule.

---

## The webhook

Paperless-NGX can call Paperless IQ's webhook whenever a document is added or updated. The webhook only updates the search index; analysis is started by the poller or the batch job.

**Setup:**
1. Go to **Settings → Connection**
2. Click **Register webhook** — this tells Paperless-NGX to send events to Paperless IQ

The webhook is secured with a shared secret that Paperless IQ auto-generates. You can see it in Settings → Connection and rotate it if needed.

If the webhook is registered, document updates (metadata changes from Paperless directly) also trigger a re-embed of the affected document, keeping the vector store in sync.

---

## Auto-apply

When **Auto-apply** is on, every suggestion produced by the inbox poller or batch job is written directly back to Paperless-NGX without any human review step. Suggestions still appear in the Queue page, but they arrive pre-approved.

The exception: a suggestion that would leave the document without tags stays **pending** for you to decide. See [Auto-apply](Document-Analysis.md#auto-apply).

**Recommended approach:** start with auto-apply **off** while you tune your prompts and creation policies. Once the suggestions look consistently good for your archive, enable auto-apply for hands-off operation.

**Partial automation:** you can enable auto-apply for some document types only by setting per-document-type analysis modes and using the Manual page for exceptions.

---

## Embedding refresh after automation

When a suggestion is approved (or auto-applied), the document's metadata changes. Since Paperless IQ embeds a metadata prefix with each chunk, those vectors become slightly stale after a metadata update.

The **embedding refresh mode** controls when re-embedding happens:

| Mode | Behaviour |
|------|-----------|
| `immediate` (default) | Re-embed immediately after every approval |
| `daily` | Mark the document dirty and re-embed all dirty docs once per day at `embed_refresh_hour` (UTC) |
| `manual` | Mark dirty and wait for the user to flush via Processing → Flush pending |

`daily` and `manual` are useful for metered embedding APIs or large grooming merges — they batch multiple changes into a single re-embed per document. See [[Settings#embedding-refresh]] for full details.

---

## Access control

Automation controls are visible in **Settings → Automation** to users with the `can_settings` permission. The automation state (running / paused) is visible on the **Processing** page to all users with `can_view_queue`.
