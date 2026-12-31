# Firefly III

Paperless IQ can keep the bookings in a [Firefly III](https://www.firefly-iii.org/) instance tidy: it splits shop orders into categorised items, maintains clean counterparty accounts and their category rules, cleans up bank texts after each import, and shows whether the daily bank import is healthy.

The module is **off by default**. It talks to Firefly III only through its REST API — it never touches the Firefly database or host, and the bank import itself keeps running in Firefly's own Data Importer (or whatever tooling you use).

---

## Setting it up

1. In Firefly III, create a **Personal Access Token** (Options → Profile → OAuth → Personal access tokens).
2. In Paperless IQ, go to **Settings → Firefly III**, turn on **Enable module**, enter the Firefly III URL (as reachable from the Paperless IQ server) and the token, and click **Test connection**.
3. Save. The **Firefly III** page appears for users with the `can_firefly` permission (Settings → Access Control). Paperless-NGX admins get it automatically when `sync_ng_admins` is on.

The token is stored encrypted. Firefly III tokens are always read-write; Paperless IQ only writes what you approve or what a rule you created does, and every write is recorded in the audit log. If Firefly III sits behind single sign-on, read the note at the end of the Firefly section in [[Settings]] before exposing the API.

---

## Shop orders

A card payment to an online shop is usually one booking for a whole basket. Paperless IQ splits it into one split per item, each with its own category.

1. **Create a shop profile** (Shop orders tab) and **upload the shop's order export**. The first supported format is the items CSV of the *Amazon Order History Reporter* browser extension. Columns are recognised by name (several spellings and languages, unit or total price, `,` or `;` separated). If a required column cannot be found, a dialog asks you to assign it; the assignment is remembered per profile in your browser. Re-uploading the same file does nothing; overlapping exports are de-duplicated per item.
2. **Matching** looks for bookings that mention an order number (pattern configurable) and distributes the amount over the order's items. Splits always add up exactly; split and partial shipments are handled.
3. **Proposals** show the suggested splits. Edit categories, approve or reject. Approving many proposals at once works through a random sample: if more than one sample proposal needed correcting, bulk approval stops and shows the rules responsible.
4. **Apply** writes the approved splits to Firefly III. The original booking is kept in place (so the bank importer still recognises it as a duplicate) and tagged `piq:split`. **Revert** restores the booking exactly as it was.

**Item rules** decide the category of an item: product id first, then the longest matching shop category path, then a keyword in the title. Corrections you make while approving become learned rules. Optionally the configured LLM suggests a category for unknown items — only item titles and shop category paths are sent, never bank texts, amounts or account names.

A **re-match schedule** retries orders whose bank booking had not arrived yet (rules only, no LLM).

---

## Counterparties

The **Counterparties** tab lists the expense and revenue accounts in Firefly III.

### Category rules per counterparty

Give a counterparty a category (and tags) and Paperless IQ maintains one Firefly rule per category in a rule group it owns (default *PIQ – counterparty categories*). New bookings without a category get it automatically when they are imported; **Apply to existing bookings** catches up on older ones. Counterparties you deliberately want to leave without a rule can be marked *Deliberately no rule*, so they stop showing up as new.

### Canonical names and spellings

Banks spell the same merchant in many ways (`VISA CORNER BAKERY 0815 MAIN ST`, `Corner Bakery`, …). Expand a row to manage its **canonical name** and the spellings that belong to it:

- **Exact spellings** — strings exactly as they appear in bank texts.
- **Wildcard patterns**, for example `*Deliverio*`. Patterns need at least three fixed characters.
- **Exceptions**, for example `*Deliverio Tools*`: matching names are never merged or renamed, whether they match by exact spelling, card prefix or pattern.
- **Rename** keeps the old name as a spelling. Typing a name that already exists offers to **merge** into that account instead.
- **Card prefixes** (for example `VISA `) are set once at the top; spellings with the prefix are implied and shown in grey.
- **Own accounts** (asset and liability accounts, filter *Own accounts*) can get exact spellings too, for example the name a transfer to your savings account shows up under.

Spellings are stored as `piq:alias` / `piq:pattern` / `piq:exclude` lines in the Firefly account notes, so they stay with your Firefly data. Firefly's Data Importer only matches exact names; import tooling that builds the importer's account mapping can read the `piq:alias` lines (see [[Settings]] for the format).

**Find duplicates** suggests accounts that are probably the same counterparty (equal names after removing card prefixes, legal forms and order numbers, or a short name of at least four characters whose words start the longer one) and lists the accounts that match another account's spellings or patterns, with what would happen to each (merge or rename). Similar names are only suggestions. Pick the name to keep and merge: every booking is moved, spellings and the category rule are folded into the remaining account, and the merged account is deleted once it is empty.

### Existing bookings without category

A rule only fires for **new** bookings. So when you save a rule, Paperless IQ counts this account's withdrawals and deposits without a category (all time) and asks whether to apply the category, and the rule's tags, to them. If you decline, only the rule is written. After a merge into an account with a rule, the result box above the duplicate list offers the same for the bookings the merge moved. If a merge fails part-way, it offers the ones already moved, provided the remaining account has its own rule; confirm that before you retry the merge, because the new result replaces the offer. Merges done by an automation run make no offer; categorise those bookings in the Review tab or save the rule again. If the rule was changed after the question was asked, nothing is written. A category that is already set is never overwritten, every batch is recorded in the audit log, and the budget rules run over the affected days afterwards.

### Import and export

Under **Settings → Firefly III → Data exchange (CSV)** you can export and import the category rules and, separately, the spellings as CSV. Imports always show a check first; if a spelling already belongs to an automatically created duplicate account, the import offers to merge those duplicates first. Exports neutralise values that a spreadsheet would treat as formulas.

> **Refunds from an expense account.** The Data Importer maps a name to one account regardless of direction, and a deposit cannot come "from" an expense account. Older importer versions reported an error; newer ones create a new revenue account named after the raw bank text. **Apply all** under *Find duplicates* (or the automation step, if enabled) folds that account into your revenue account of the same name, or renames it if you have none. To prevent it at import time, give the revenue account the same exact spelling — expense and revenue accounts may share one.

---

## Review

- **Bookings without category** — with a suggestion from the counterparty rules (or, on request, the LLM). Categorise in bulk, optionally remembering the choice as a counterparty rule.
- **New counterparties without rule** — accounts used recently that have neither a rule nor a "no rule" mark.

---

## Recurring payments without a contract

If the [contracts module](Contracts.md#recurring-payments-without-a-contract) is on too, the
Contracts page lists recurring payments whose counterparty has no contract document in Paperless.
It only reads.

---

## Automation after the bank import

The **Automation** tab runs a fixed pipeline over the last days of bookings (default 14):

1. **Description rules** — clean up bank texts. A rule takes the text after a marker (optionally up to a second marker) as the new description and can keep the original in the notes. Example: *contains* `purpose:`, *after* `purpose:` turns `mandateref:…,purpose:Rent March` into `Rent March`.
2. **Re-run Firefly rules** — Firefly applies its rules when a booking is created, while it still has the raw bank text. After descriptions changed, the rules run again over those days so rules that match the clean text fire too. *Automatic* runs every active rule group except groups whose actions would apply twice (appending text, switching accounts, piggy banks — they are listed in the result); you can also pick groups or turn it off.
3. **Split rules** — split a single payment whose text contains several amounts, such as a loan instalment `Principal {principal} Interest {interest}`. Each placeholder becomes a split with its own account, category and tags. It only splits when the amounts add up to the booking exactly.
4. **Merge spelling and pattern matches** (optional) — fold newly created accounts into the account whose spelling or pattern they match, or rename them (refunds, see above). The dry run lists both. Moved bookings get no category from this step.

Rules use plain text and fixed amount placeholders — no regular expressions. Use **Try with sample text** in the rule editor to check a rule against a pasted booking text, **Test** to preview a rule on real bookings, and **Dry run** to see the whole pipeline without writing. Every change appears in the change list and can be undone individually.

Set a schedule under **Settings → Firefly III** shortly after your daily bank import, for example `40 7 * * *`. Schedules are read in the Firefly time zone setting (summer time included), not UTC.

---

## Status

The **Status** tab shows the health of the bank import: last run, last success, number of imported bookings and when the bank consent expires, with warnings for an expiring consent, a failed last run, or no success for 36 hours. The data comes from either

- a **Prometheus** server (metrics with a configurable prefix, e.g. written by a textfile collector after each import), or
- a small **JSON document** your import tooling publishes.

Paperless IQ only reads it. See [[Settings]] for the metric names and JSON fields.
