# Contracts

An optional module (off by default) that reads contract terms from the text of one document.
At this stage you can set it up and measure the extraction: **the extraction is not wired into
the analysis and writes no value to any document.** Its only caller is the evaluation command
below.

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

API: `GET` and `POST /api/contracts/setup`. Module routes added later answer 404 while the
module is off; only these two do not.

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
