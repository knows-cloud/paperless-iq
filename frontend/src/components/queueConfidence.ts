// Reads the per-field confidence and evidence of a queue suggestion (D-53, D-54).

type Confidence = "high" | "medium" | "low";

export interface FieldNote {
  level: Confidence | null;
  quote: string | null;
}

type Raw = Record<string, unknown>;

const NOTED_FIELDS = ["title", "tags", "correspondent", "document_type", "storage_path", "created"];

const isEmpty = (v: unknown) => v === null || v === undefined || v === "" || (Array.isArray(v) && v.length === 0);

function parseMap(json: unknown): Raw {
  if (typeof json !== "string") return {};
  try {
    const value: unknown = JSON.parse(json);
    return value !== null && typeof value === "object" ? (value as Raw) : {};
  } catch {
    return {};
  }
}

function valuedFields(raw: Raw): string[] {
  const custom = Object.entries((raw.custom_fields as Raw | null | undefined) ?? {});
  return [
    ...NOTED_FIELDS.filter(f => !isEmpty(raw[f])),
    ...custom.filter(([, v]) => !isEmpty(v)).map(([name]) => `cf:${name}`),
  ];
}

/** One entry per field that has a suggested value. A missing rating stays `null`. */
export function fieldNotes(raw: Raw): Record<string, FieldNote> {
  // Grooming stores another shape in evidence_json and rates nothing.
  const grooming = raw.analysis_mode === "grooming";
  const levels = grooming ? {} : parseMap(raw.confidence_json);
  const quotes = grooming ? {} : parseMap(raw.evidence_json);
  return Object.fromEntries(
    valuedFields(raw).map(field => {
      const level = levels[field];
      const quote = quotes[field];
      return [field, {
        level: level === "high" || level === "medium" || level === "low" ? level : null,
        quote: typeof quote === "string" && quote ? quote : null,
      }];
    }),
  );
}

/** True only if there is at least one suggested value and every one is rated `high`. */
export function isAllHigh(raw: Raw): boolean {
  const notes = Object.values(fieldNotes(raw));
  return notes.length > 0 && notes.every(n => n.level === "high");
}

export interface BulkState {
  /** The card differs from the suggestion: fields or tags changed, or a vision run. */
  edited: boolean;
  /** Approving would also overwrite the document text, which carries no rating. */
  writesContent: boolean;
  /** `undefined` while the document's tags are not loaded. */
  currentTags: string[] | undefined;
}

/** Whether bulk approve may include a suggestion without the user's opt-in (D-54). */
export function isSafeForBulk(raw: Raw, { edited, writesContent, currentTags }: BulkState): boolean {
  // An empty tag list removes all tags, and there is no rating for it.
  const wipesTags = isEmpty(raw.tags) && currentTags?.length !== 0;
  // Paperless deletes the custom fields an approval leaves out and clears the empty ones.
  const touchesCustomFields = Object.keys((raw.custom_fields as Raw | null | undefined) ?? {}).length > 0;
  return !edited && !writesContent && !wipesTags && !touchesCustomFields && isAllHigh(raw);
}
