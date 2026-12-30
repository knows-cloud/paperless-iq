# Contracts

An optional module that reads contract terms from the text of one document. At this stage it
only extracts and can be measured: **nothing is wired into the analysis and nothing is written
to Paperless.** Its only caller is the evaluation command below.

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
   `13 Monate`); whitespace, case and Unicode compatibility variants are ignored;
3. the value can be read from the quote (the date, period or number is in it);
4. value and quote map to the same single option.

Per field:

- **Periods** map only if they are equal: "drei Monate" → `3 Monate`, "ein Jahr" → `12 Monate`,
  "zwei Wochen" → `14 Tage`. "6 Wochen", "4 Wochen", "30 Tage", two periods or a range in one
  quote are uncertain.
- **Vertragsende** needs one stated, complete date (day, month, four-digit year). A start date
  is not an end. A date before today is uncertain and is never rolled forward by the renewal
  period; a duration ("24 Monate Mindestlaufzeit") is never turned into a date. An open-ended
  contract (`unbefristet`) has no end date unless it was cancelled.
- **Vertragsstatus** is `inaktiv` only for a provider's cancellation confirmation, also when the
  contract still runs for a while. A customer's own cancellation letter does not count.

Long documents are cut like in the analysis (70 % head, 30 % tail of `context_window_chars`).

### Limits

- The period, date and renewal wording is read in **German only**. Other languages end up
  uncertain.
- The checks prove that a value stands in the text, not that the passage is about this field. A
  withdrawal period that the model reports as the notice period with high confidence passes.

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
not be filled:

```json
{"id": "x1", "today": "2027-02-01", "text": "…", "expected": {"Kündigungsfrist": "3 Monate"}, "uncertain": ["Vertragsende"]}
```
