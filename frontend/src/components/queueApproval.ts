// What approving a queue card sends, and which cards bulk approve takes (D-54).

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "../api";
import { isAddOnly, parseEvidence } from "./GroomingEvidence";
import { isSafeForBulk } from "./queueConfidence";

export interface QueueItem {
  id: string;
  document_id: number;
  title: string | null;
  tags: string[];
  correspondent: string | null;
  document_type: string | null;
  storage_path: string | null;
  custom_fields: Record<string, unknown>;
  created: string | null;
}

/** The choices made on the queue cards, keyed by suggestion id (tags by document id). */
export interface CardChoices {
  edits: Record<string, QueueItem>;
  /** true keeps or adds a tag, false removes it. */
  tagOverrides: Record<string, Record<string, boolean>>;
  contentApply: Record<string, boolean>;
  currentTags: Record<number, string[]>;
}

export interface ApproveArgs {
  id: string;
  item: QueueItem;
  docId: number;
  includeCurrentByDefault?: boolean;
}

/** Approve one card with exactly what it shows. */
export function sendApproval(
  { id, item, docId, includeCurrentByDefault }: ApproveArgs,
  { tagOverrides, contentApply, currentTags }: CardChoices,
) {
  const current = currentTags[docId] ?? [];
  const overrides = tagOverrides[id] ?? {};
  // Suggested tags are kept unless removed. Add-only grooming suggestions also keep the
  // current ones, so nothing the user applied meanwhile is dropped.
  const names = new Set([...current, ...item.tags, ...Object.keys(overrides)]);
  const tags = [...names].filter(tag =>
    overrides[tag] ?? (item.tags.includes(tag) || (Boolean(includeCurrentByDefault) && current.includes(tag))),
  );

  return api.approveItem(id, {
    edits: {
      title: item.title,
      tags,
      correspondent: item.correspondent,
      document_type: item.document_type,
      storage_path: item.storage_path,
      custom_fields: item.custom_fields,
      created: item.created,
    },
    merge_tags: false, // we send the complete desired set
    // Default ON; backend only writes content when the suggestion actually has it.
    apply_content: contentApply[id] ?? true,
  });
}

/** One card per document: the suggestion shown in its open tab. */
export interface OpenCard {
  docId: number;
  raw: Record<string, unknown>;
  item: QueueItem;
}

/** Split the open suggestions into the ones approved by default and those needing opt-in. */
export function splitForBulk(cards: OpenCard[], { edits, tagOverrides, contentApply, currentTags }: CardChoices) {
  const safe: ApproveArgs[] = [];
  const rest: ApproveArgs[] = [];
  for (const { docId, raw, item } of cards) {
    const current = currentTags[docId];
    const addOnly = isAddOnly(parseEvidence(raw));
    // Without the current tags an add-only suggestion would drop them.
    if (addOnly && !current) continue;
    const isSafe = isSafeForBulk(raw, {
      edited: Boolean(edits[item.id]) || Object.keys(tagOverrides[item.id] ?? {}).length > 0,
      writesContent: Boolean(raw.extracted_content) && (contentApply[item.id] ?? true),
      currentTags: current,
    });
    (isSafe ? safe : rest).push({ id: item.id, item, docId, includeCurrentByDefault: addOnly });
  }
  return { safe, rest };
}

/** Approve one request at a time; a failure does not stop the others. Returns the errors. */
export function useBulkApprove(send: (target: ApproveArgs) => Promise<unknown>) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (targets: ApproveArgs[]) => {
      const errors: string[] = [];
      for (const target of targets) {
        try {
          await send(target);
        } catch (err: unknown) {
          errors.push(`#${target.docId}: ${(err as Error).message}`);
        }
      }
      return errors;
    },
    onSettled: () => qc.invalidateQueries({ queryKey: ["queue"] }),
  });
}
