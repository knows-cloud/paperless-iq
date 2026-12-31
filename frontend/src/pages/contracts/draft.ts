/** What the reviewer typed on a proposal, and what accepting it sends. */

import type { ContractEdits, ContractProposal } from "../../api";

// Field names and option labels exactly as in Paperless (backend/contracts/fields.py).
export const CONTRACT_END = "Vertragsende";
export const CONTRACT_NUMBER = "Vertragsnummer";
export const FIELD_ORDER = [CONTRACT_END, "Kündigungsfrist", "Verlängerung", CONTRACT_NUMBER, "Vertragsstatus"];
export const OPTIONS: Record<string, string[]> = {
  Kündigungsfrist: ["12 Monate", "6 Monate", "3 Monate", "1 Monat", "14 Tage", "1 Tag"],
  Verlängerung: ["12 Monate", "24 Monate", "monatlich", "endet automatisch", "unbefristet"],
  Vertragsstatus: ["aktiv", "inaktiv"],
};
export const REVIEW_TAG = "Fristen prüfen";

export interface Draft {
  /** Typed values by field name; a field without an entry was not touched. */
  values: Record<string, string>;
  /** Hand-set fields the reviewer chose to change. */
  unlocked: string[];
  /** Fields a refused accept named as changed by hand: they need the reviewer's decision. */
  conflicts: string[];
}

export const EMPTY_DRAFT: Draft = { values: {}, unlocked: [], conflicts: [] };

/** ``value`` as the field's input can hold it; "" if it cannot. */
function asInput(name: string, value: string): string {
  if (name === CONTRACT_END) return /^\d{4}-\d{2}-\d{2}$/.test(value) ? value : "";
  // Paperless may spell an option in another case; the backend accepts that as the same one.
  if (name in OPTIONS) return OPTIONS[name].find(o => o.toLowerCase() === value.toLowerCase()) ?? "";
  return value;
}

/** A conflicting field starts with what Paperless holds, a value field with the proposal. */
function baseline(proposal: ContractProposal, draft: Draft, name: string): string {
  const field = proposal.fields[name];
  if (!draft.conflicts.includes(name) && field.state !== "owned") return field.value ?? "";
  return asInput(name, proposal.current[name] ?? "");
}

export function isLocked(proposal: ContractProposal, draft: Draft, name: string): boolean {
  return proposal.fields[name].state === "owned"
    && !draft.unlocked.includes(name) && !draft.conflicts.includes(name);
}

export function inputValue(proposal: ContractProposal, draft: Draft, name: string): string {
  return draft.values[name] ?? baseline(proposal, draft, name);
}

/** A hand-set value the input cannot show: it can be replaced here, but not kept. */
export function cannotKeep(proposal: ContractProposal, draft: Draft, name: string): boolean {
  const held = proposal.current[name] ?? "";
  return draft.conflicts.includes(name) && held !== "" && asInput(name, held) === "";
}

/** The draft after an accept was refused because ``fields`` were changed by hand. */
export function withConflicts(draft: Draft, fields: string[]): Draft {
  // An input emptied before the reviewer saw the value must not empty it.
  const values = Object.fromEntries(
    Object.entries(draft.values).filter(([name, value]) => !fields.includes(name) || value.trim()),
  );
  return { ...draft, values, conflicts: [...new Set([...draft.conflicts, ...fields])] };
}

/** Only real edits. A conflicting field is always decided: keeping is sending the current value. */
export function editsFor(proposal: ContractProposal, draft: Draft): ContractEdits {
  const edits: ContractEdits = {};
  for (const name of Object.keys(proposal.fields)) {
    if (isLocked(proposal, draft, name)) continue;
    const value = inputValue(proposal, draft, name).trim();
    if (draft.conflicts.includes(name)) {
      // An untouched input must never empty a value it just could not show.
      if (value !== "" || name in draft.values || !proposal.current[name]) edits[name] = value || null;
    } else if (value !== baseline(proposal, draft, name).trim()) {
      edits[name] = value || null;
    }
  }
  return edits;
}

/** Whether accepting adds the review tag: an uncertain field stays empty. */
export function addsReviewTag(proposal: ContractProposal, draft: Draft): boolean {
  const edits = editsFor(proposal, draft);
  return Object.entries(proposal.fields).some(
    ([name, field]) => field.state === "uncertain" && !(name in edits) && !proposal.current[name],
  );
}
