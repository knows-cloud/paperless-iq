# Contracts

An optional module (off by default) that reads contract terms from documents. When a
contract document is analyzed, the terms become part of its suggestion. For the documents
already in Paperless, a backfill proposes the values per contract.

## Setup

Under **Settings → Contracts**:

1. Choose the document types that count as contracts, usually contract, contract change,
   insurance policy, premium invoice and cancellation. With none selected, no document is
   treated as a contract.
2. Check **Fields in Paperless**. Each field below and the tag are looked up by name (ignoring
   case) and shown as OK, missing, wrong type or options missing.
3. **Create missing fields and tag** creates only what is missing, select fields with all their
   options. A missing Verlängerung is created as `string`; an existing select is accepted too.
   Existing fields are never changed: fix a wrong type or add missing options in Paperless
   (Paperless may not let you change the type of a field, then you have to replace it).
4. Switch the module on and save. The setup also works while it is off.

The setup needs the permission to change settings. The user behind `PAPERLESS_TOKEN` needs to
be allowed to view and add custom fields and tags. Paperless IQ creates these fields nowhere
else.

API: `GET` and `POST /api/contracts/setup`. The other module routes answer 404 while the module
is off; only these two do not.

## Fields

Names and options are the ones used for the custom fields in Paperless-NGX.

| Field | Paperless type | Values |
|---|---|---|
| Vertragsende | date | End of the current term; empty for open-ended contracts |
| Kündigungsfrist | select | `12 Monate`, `6 Monate`, `3 Monate`, `1 Monat`, `14 Tage`, `1 Tag` |
| Verlängerung | string | `12 Monate`, `24 Monate`, `monatlich`, `endet automatisch`, `unbefristet` |
| Vertragsnummer | string | Contract or policy number as printed |
| Vertragsstatus | select | `aktiv`, `inaktiv` |

The tag for a document with an uncertain field is `Fristen prüfen`.

## Reviewing the existing contracts

For the documents already in Paperless, you work on the **Contracts** page. Its navigation entry
appears while the module is on, for users who may view the queue or approve (reload the app after
switching the module on). Without the permission to approve, the page is read-only.

### 1. Set up

Do the [setup](#setup): select the document types, create the fields and the tag, switch the
module on. While it is off, the page (`#contracts`) only points to the settings.

### 2. Read the existing documents (backfill)

The panel **Existing documents** shows how many documents still need an LLM call. **Start
backfill** asks you to confirm that number. While the run is going you see its progress and can
cancel it. **The run writes nothing to Paperless.** When it ends, one proposal per contract
appears below. [Details](#reading-existing-documents).

### 3. Check a proposal

Each card is one contract: correspondent, contract number and the **target document** the values
would be written to. Per field you see the value in Paperless (as it was when the proposal was
built), the proposed value, the quote from the text, and the source document if it is another
one. Titles link to Paperless.

- **Edit** a value in the input below it: a date for Vertragsende, the fixed options for
  Kündigungsfrist, Verlängerung and Vertragsstatus, text for Vertragsnummer. Emptying an input
  empties the field, and the card says so.
- **Uncertain** fields are empty and give the reason and the quote. Fill them in, or leave them:
  accepting then adds the tag `Fristen prüfen`, and the card says so.
- **Set by hand** marks a value of your own. It is shown read-only; **Change** turns it into an
  input, **Leave as it is** takes that back.
- **No contract number** marks a proposal that stands for a single document.

### 4. Accept or reject

**Accept** writes the card to the target document. Only what you actually changed counts as
[your value](#which-values-paperless-iq-may-overwrite). **Reject** discards the proposal and
leaves Paperless untouched. Each contract is decided on its own; there is no accept-all.

- **Proposal changed meanwhile** (a backfill run or another attempt to accept it updated it):
  nothing is written. The card says so and reloads; check it and decide again.
- **Changed by hand meanwhile:** nothing is written. The card names the fields and reloads.
  Their inputs show the current value, or what you had entered before. Accept again to write
  what the input shows; an input you empty now empties the field. A current value that is not
  one of the options (for example a free-text Verlängerung) cannot be kept this way: choose an
  option, reject, or run the backfill again, which then treats the field as yours.
- **Write failed:** the proposal moves to the status filter **Failed**, where you can accept it
  again.

The filter shows pending proposals by default, and accepted, rejected or failed ones on request.

## What happens when a document is analyzed

This applies to every analysis (manual, vision, inbox, scheduled, re-analysis) while the module
is on. The contract fields are part of the normal suggestion: review and auto-apply work as for
any other field, and nothing else writes them.

- The general analysis no longer decides the five fields, for any document. A field the
  suggestion does not name keeps its value in Paperless.
- A document counts as a contract document if its suggested document type, or without a
  suggestion its current one, is selected in the settings. Other documents cost no extra LLM
  call. A vision analysis reads the transcript, all others the text in Paperless.
- A **contract** is the correspondent plus the Vertragsnummer (spaces, punctuation and case do
  not matter). A document's number is what its Vertragsnummer field holds; the number read from
  the text counts only while the field is empty. So correcting the field moves the document to
  another contract.
- The other documents of a contract are the ones analyzed before and the ones in Paperless
  whose Vertragsnummer field holds the analyzed document's number, spelled the same way.
  Documents not read yet are read then, one LLM call each.
- The terms go on one **target** document: the newest one (by document date, then ID) that is
  not a cancellation and states a certain end date or that the contract is open-ended.
  - Vertragsende comes from the target only. Kündigungsfrist, Verlängerung and Vertragsnummer
    come from the newest document of the contract that states them.
  - Vertragsstatus is `aktiv` while the contract is open-ended or ends today or later. If a
    cancellation confirmation of the contract is known, it stays empty and the target gets the
    tag.
  - Any other document of the contract gets no contract values. Analyzing one document never
    writes to another, so after a newer contract document the older one keeps what it has.
- **Uncertain** fields stay empty and the document gets the tag `Fristen prüfen`. A document
  that is not the target gets the tag only if its end date, notice period or renewal is
  uncertain and no newer document states the term.
- **No Vertragsnummer:** the document is its own contract. If the correspondent has another
  contract document, it is unclear which contract is meant: nothing is filled in.
- A value on the document is replaced only if Paperless IQ wrote it
  ([below](#which-values-paperless-iq-may-overwrite)).
- Filled values are rated `high`, with the quote if it comes from the analyzed document.
- A field or select option missing in Paperless is skipped with a warning in the log. If
  reading the terms fails, the suggestion has no contract values; the log says why.

What was read is kept per document (table `contract_documents`) and read again when the text
changes.

## Cancellations

When you analyze a provider's **cancellation confirmation**, Paperless IQ proposes
Vertragsstatus `inaktiv` for the newest document of that contract. The confirmation must have
one of the contract document types (select your cancellation type in the [setup](#setup)).

- **It is always a proposal, also with auto-apply on**, because it changes a document other
  than the analyzed one. Decide it on the [Contracts page](#reviewing-the-existing-contracts);
  it is written only when you [accept](#accepting-and-rejecting) it. The card says that it comes
  from a cancellation, links the confirmation and quotes it.
- The confirmation gets no contract fields and is never the target. The target is chosen
  [as above](#what-happens-when-a-document-is-analyzed); an end date that has passed counts.
- **Vertragsende is not changed.** A different end date named in the confirmation is only shown
  in the quote.
- **Contract not identified:** if the confirmation has no Vertragsnummer or correspondent, no
  other document of that number is known, none of them states a term, or the cancellation is not
  [certain](#when-is-a-value-certain), there is no proposal. The confirmation's own suggestion
  gets the tag `Fristen prüfen`.
- No proposal either if you [set the status yourself](#which-values-paperless-iq-may-overwrite),
  if the document already says `inaktiv`, or if a newer document of the contract states a term
  again (the contract runs again).
- **A customer's own cancellation letter does nothing.**
- **A backfill proposal is still open** for the contract: its Vertragsstatus becomes `inaktiv`
  and the other proposed fields stay. If it was built for an older document than the target, it
  is replaced by the status proposal alone; run the backfill again for the other fields.
- Analyzing the same confirmation again changes nothing, and a rejected proposal stays
  rejected. A later backfill asks again only if it would change something besides the status, or
  for another target document. For the same document it still says `inaktiv`, unless you set the
  status yourself.
- **A rejection also covers later, different confirmations** for the same target document (say,
  a cancellation was withdrawn and the contract is cancelled again later). There is no new
  proposal; the confirmation's own suggestion gets the tag `Fristen prüfen`.

## Recurring payments without a contract

With the [Firefly III module](Firefly.md) on as well, the **Contracts** page has a collapsed
section that shows who you pay regularly although Paperless has no contract document from them.
It needs the permission `can_firefly`, is loaded only when you open it, and changes nothing in
Paperless or Firefly III.

- **Recurring payments** are the ones the Firefly planning page detects in the withdrawals of the
  last 25 months, from the same cache (30 minutes). A payment counts as running while the last one
  is not older than one and a half intervals.
- The counterparty is matched to a Paperless correspondent like a suggested name (same, spelled
  alike, or the short and the full name; never one of several).
- **A contract document** is any document of that correspondent with one of the selected contract
  document types. No backfill is needed.
- **No contract document:** the correspondent was found, but has none.
- **No matching correspondent:** there is none, or more than one could be meant. It may only be
  spelled differently in Paperless.

Each row shows the counterparty, the interval, the typical (median) amount in the main currency of
your bookings and the last payment. API: `GET /api/firefly/contract-gaps` (404 while either module
is off, 400 without selected document types).

## Which values Paperless IQ may overwrite

Paperless IQ may update a value it wrote itself, never one a human set. It remembers per document
and field what it wrote (table `contract_field_writes`) and compares that with what Paperless
holds now:

| Value in Paperless | Written by Paperless IQ before | What happens |
|---|---|---|
| empty | no | free: may be filled |
| empty | yes | you cleared it: stays empty |
| the value it wrote | yes | may be updated |
| anything else | yes or no | yours: left alone |

Dates are compared as dates, select values by their label.

A value is remembered when it is applied to Paperless unchanged: a suggestion by auto-apply or by
your approval, or a [proposal](#proposals) you accept.

- If you change, add or remove a contract field in the review queue, what was remembered for it
  is dropped.
- If you empty a field there, what was remembered stays, so the field counts as cleared by you.
  A field Paperless IQ never wrote has nothing remembered: it counts as free and can be suggested
  again.
- If the approval cannot write a field because Paperless does not offer it, what was remembered
  stays. If only the select option is missing, the field is emptied and what was remembered is
  dropped.

Nothing is remembered while the module is off.

- Values that were on a document before this was introduced count as yours.
- Paperless IQ never empties a field. A value it wrote stays if a later analysis finds none.
- The Vertragsnummer field still names the contract, also when Paperless IQ wrote it.

## Reading existing documents

Analysis only covers documents from now on. The **backfill** reads the contract documents that
are already in Paperless (those of the selected document types) and keeps what it read in
`contract_documents`. At the end it creates [proposals](#proposals) per contract. **It writes
nothing to Paperless** and creates no suggestions. It is started on the
[Contracts page](#reviewing-the-existing-contracts), or through the API:

| Route | Permission | What it does |
|---|---|---|
| `GET /api/contracts/backfill` | view queue or approve | State and counts of the scan |
| `POST /api/contracts/backfill` | approve | Start a scan |
| `POST /api/contracts/backfill/cancel` | approve | Stop after the current document |

The answer is `{"state", "total", "done", "failed", "pending", "without_term"}`. `state` is
`idle`, `running`, `done`, `failed` or `cancelled`; `total`, `done` and `failed` count the
documents of the current or last scan, `without_term` the contracts that got no proposal because
no document states a term. A scan uses the document types selected when it starts.

- **Cost:** `pending` is the number of LLM calls still to make, one per document. Ask with `GET`
  before you start. While no scan runs, that lists all contract documents in Paperless, so it takes
  a moment.
- The calls go one at a time through the same queue as analysis, so new documents are analyzed
  in between.
- **Resuming:** each document is saved as soon as it is read. A document whose text was read
  before is skipped without an LLM call (correspondent, date and number are refreshed), so after
  a cancel, failure or restart, start again. After a restart the state reads `idle`. Documents are
  read again if their text changed or a new version of PIQ reads them differently.
- A document that fails is counted, logged and skipped; the next scan tries it again. After 5
  failures in a row the scan stops with `failed` (usually the LLM provider or Paperless is down).
- A scan removes what was kept about documents that were deleted or no longer have a contract
  document type. If that cannot be checked, it is kept and counts as failed (and in `total`).
- A document whose contract type is only suggested, not yet applied, counts as not having it.
  Unless its Vertragsnummer field is set in Paperless, it is then missing from its contract until
  it is analyzed again, or a scan runs after the type was applied. A cancellation confirmation
  never gets that field, so its contract looks uncancelled during that time. A
  [cancellation proposal](#cancellations), open or decided, keeps its `inaktiv` anyway.
- A second start while a scan runs answers 409, a start without selected document types 400.
  Switching the module off ends a running scan.

## Proposals

A scan that reads to the end (not cancelled, not stopped by failures) groups what was read by
contract and keeps **one proposal per contract** for review. A scan writes nothing to Paperless;
only [accepting](#accepting-and-rejecting) a proposal does. You review them on the
[Contracts page](#reviewing-the-existing-contracts). The analysis of a cancellation confirmation
adds to the same list ([Cancellations](#cancellations)); `source` says which of the two asked.

- Contracts, the target document and where each value comes from are the same as
  [in analysis](#what-happens-when-a-document-is-analyzed), with these differences:
  - A contract without a Vertragsnummer is not held back: each such document gets its own
    proposal, flagged `no_number`.
  - A target whose end date has passed still counts: the proposal shows the stated date, without a
    value. It is never rolled forward.
  - Vertragsstatus is `inaktiv` if a cancellation confirmation is newer than the target (a
    contract that states a term again afterwards counts as running), `aktiv` while it is
    open-ended or ends today or later, else uncertain.
- A contract whose documents state no certain or past end date and are not open-ended gets no
  proposal; the scan counts it (`without_term`).
- A field is `value` (with quote and source document), `uncertain` (no value; quote, `reason` and
  for an end date the `stated` date, so you can fill it in) or `owned` (yours, shown with its
  current value, [never proposed](#which-values-paperless-iq-may-overwrite)).
- `reason` is `low_confidence`, `quote_not_found`, `not_proven`, `past_end_date` or `open_ended`.
- There is a proposal only if something would change: an empty field to fill, or a different value
  where Paperless IQ may overwrite.
- **Running again** updates a pending or failed proposal and removes it when nothing is left to
  change. A rejected one comes back only if its target document or a proposed value changed, an
  accepted one only for another target document or a new value.
- A field or select option missing in Paperless is not proposed (warning in the log). If a
  proposal cannot be built, the others are, and the scan ends as `failed`.

`GET /api/contracts/proposals?status=&page=&page_size=` (view queue or approve) lists them, last
updated first: `status` is `pending`, `accepted`, `rejected` or `failed`, all if left out. Each item
has the fields, the values Paperless held when it was built (or at the last refused accept), the
correspondent name and the document titles.

### Accepting and rejecting

| Route | Permission | What it does |
|---|---|---|
| `POST /api/contracts/proposals/{id}/accept` | approve | Write the values to the target document |
| `POST /api/contracts/proposals/{id}/reject` | approve | Discard; Paperless is not touched |

Both work on `pending` and `failed` proposals only, else 409. One proposal at a time; there is no
accept-all.

Both take a JSON body with `updated_at`, the proposal's value from the list, unchanged. Accept
takes `edits` too: `{"updated_at": "…", "edits": {"<field name>": "value" | null}}`. A proposal
that changed since (every scan updates the open ones) answers 409 with `detail.code`
`proposal_changed`: load it again.

- Put **only the fields you changed** in `edits`. They count as yours: Paperless IQ will not
  overwrite them later, even if you send the proposed value. The other proposed values are
  remembered as written by Paperless IQ.
- `null` or `""` empties the field. Emptying a value that was set by hand leaves no record of that,
  so a later scan can propose the field again.
- Vertragsende is `YYYY-MM-DD`; Kündigungsfrist, Verlängerung and Vertragsstatus take the labels of
  [Setup](#setup), written exactly like that. Anything else, or an unknown field name, is 422.

The document is read again right before the write. Only that document is written; older documents
of the contract stay as they are, and so do its other custom fields.

- An `uncertain` field that is empty and that you did not edit stays empty, and the tag
  `Fristen prüfen` is added to the document's tags.
- Each changed field gets an entry in the audit log, and the document is embedded again.

Accept answers 409 and writes nothing if

- a field to be written was set by hand since the proposal was built (`detail.code` is
  `changed_by_hand`, `detail.fields` names them).
  The proposal then shows the current values: to replace one, or to keep it, put it in `edits`.
  A field that already holds the value to be written is no conflict.
- the document is gone;
- a field or select option is missing in Paperless, or the tag is needed and missing: run the
  [setup](#setup).

If the write fails, the answer is 502 and the proposal becomes `failed` (details in the log).
Accept it again to retry. A scan that runs meanwhile waits for the decision before it touches the
proposal.

## When is a value certain?

The model reads the document in its own LLM call, separate from the metadata analysis. For each
field it returns the value as written, a confidence and a verbatim quote, and it says whether the
document is a provider's confirmation of a cancellation. Code then decides. Each field ends as:

- **value** — proven by the text,
- **absent** — the document does not mention it; no tag,
- **uncertain** — mentioned but not safe; gets the tag.

A value counts only if all of these hold:

1. the model's confidence is `high`;
2. the quote stands in the text the model was given, as a whole (`3 Monate` is not found in
   `13 Monate`, nor in `1 3 Monate`); whitespace, case and Unicode compatibility variants are
   ignored;
3. the value can be read from the quote (the date, period or number is in it);
4. value and quote map to the same single option;
5. the sentence around the quote does not say otherwise. For Vertragsende and `endet
   automatisch` the whole sentence must map to the same value. For periods this is checked when
   the sentence offers an alternative ("oder", "bzw.", "danach", "sonst 1 Monat", "3 bis 6", …).
   For `unbefristet` the sentence must not negate it ("nicht mehr unbefristet");
6. no date or period is negated. A clause with one of them and "nicht", "kein", "nie",
   "weder", "ohne" or "ausgeschlossen" is uncertain ("wird nicht um 12 Monate verlängert",
   "endet nicht zum 31.12.2027"), also when the quote leaves the negation out. A negated
   termination does not count: "sofern er nicht … gekündigt wird", "erfolgt keine Kündigung".

Per field:

- **Periods** map only if they are equal: "drei Monate" → `3 Monate`, "ein Jahr" → `12 Monate`,
  "zwei Wochen" → `14 Tage`. "6 Wochen", "4 Wochen", "30 Tage", two periods or a range are
  uncertain, also when the second one is "danach monatlich", "1 Mon." or "ein Quartal", and a
  notice period with "danach" or "später" but only one readable period. So are fractions
  ("½ Jahr") and a point in time such as "mit Ablauf eines Monats".
- **Vertragsende** needs one stated, complete date (day, month, four-digit year). Anything else
  date-like next to it (a two-digit year, a year on its own, a month name, "oder") makes it
  uncertain. A start date is not an end. A date before today is uncertain and is never rolled
  forward by the renewal period; a duration ("24 Monate Mindestlaufzeit") is never turned into a date. An open-ended
  contract (`unbefristet`) that was not cancelled has no end date: absent if none is stated,
  uncertain if one is.
- **Verlängerung** is `endet automatisch` only for wording that says so; "läuft automatisch
  weiter" or "wird automatisch erneuert" is uncertain.
- **Vertragsnummer** is returned as the document prints it.
- **Vertragsstatus** is `inaktiv` only for a provider's cancellation confirmation, also when the
  contract still runs for a while. A customer's own cancellation letter does not count. The
  quote must name the contract (`aktiv`: Vertrag, Versicherung, Abo, Tarif, …) or its end
  (`inaktiv`: Kündigung, endet, beendet).

Long documents are cut like in the analysis (70 % head, 30 % tail of `context_window_chars`).

### Limits

- The period, date and renewal wording is read in **German only**. Other languages end up
  uncertain.
- The checks prove that a value stands in the text, not that the passage is about this field. A
  withdrawal period that the model reports as the notice period with high confidence passes.
  Whether the document is a cancellation confirmation is the model's judgement.
- Only the sentence around the quote is read. An alternative in another sentence, or worded in a
  way the list does not know, is found only if the model quotes it.
- Dates on lines without punctuation or a `Label:` count as one sentence, so forms can end up
  uncertain more often than needed.

## Measuring extraction quality

```bash
python -m backend.eval contracts [--cases FILE] [--out DIR]
```

In the container:

```bash
docker compose exec paperless-iq python -m backend.eval contracts --out /data/eval/results
```

In a source checkout with its own settings database, run `uv run python -m backend.eval contracts`.

It uses the configured LLM provider and model and needs neither Paperless nor a vector store. By
default it runs the invented documents shipped in `backend/eval/contract_cases.jsonl` and writes
`contracts-<time>.json` to `data/eval/results`. The exit code is 1 if a case failed technically.

It reports, for Vertragsende and Kündigungsfrist:

- **precision** — correct values among those filled,
- **recall** — correct values among those expected,
- **ambiguous → uncertain** — the share of ambiguous cases that end uncertain,

and lists every wrong filled value of any field with its case ID. The bundled documents are
short and clean, so real scans will do worse.

A cases file has one JSON object per line. A field in neither `expected` nor `uncertain` must
not be filled. The bundled cases expect `aktiv` for every document about a running contract:

```json
{"id": "x1", "today": "2027-02-01", "text": "…", "expected": {"Kündigungsfrist": "3 Monate"}, "uncertain": ["Vertragsende"]}
```
