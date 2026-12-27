import { useState } from "react";
import { Anchor, Badge, Group, Text } from "@mantine/core";
import { useTranslation } from "react-i18next";
import type { GroomingEvidence, GroomingEvidenceAction } from "../api";

export function parseEvidence(raw: Record<string, unknown>): GroomingEvidence | null {
  if (raw.analysis_mode !== "grooming" || !raw.evidence_json) return null;
  try {
    return JSON.parse(String(raw.evidence_json)) as GroomingEvidence;
  } catch {
    return null;
  }
}

// All-adds grooming suggestions can't clobber: the card defaults the document's
// current tags to included, so tags gained after the scan survive approval.
export function isAddOnly(evidence: GroomingEvidence | null): boolean {
  return evidence !== null
    && evidence.actions.length > 0
    && evidence.actions.every(a => a.action === "add");
}

const EVIDENCE_ICONS: Record<string, string> = { add: "＋", remove: "−", replace: "⇄", review: "?" };
const EVIDENCE_COLORS: Record<string, string> = { add: "teal", remove: "red", replace: "blue", review: "yellow" };

export function EvidenceRow({ action }: { action: GroomingEvidenceAction }) {
  const { t } = useTranslation();
  const [expanded, setExpanded] = useState(false);
  const passage = action.best_passage || "";
  const truncated = passage.length > 150 && !expanded;
  return (
    <Group gap="xs" align="flex-start" wrap="nowrap">
      <Badge size="sm" variant="light" color={EVIDENCE_COLORS[action.action] ?? "gray"} style={{ flexShrink: 0 }}>
        {EVIDENCE_ICONS[action.action] ?? "·"} {action.entity_name}
        {action.action === "replace" && action.replacement_entity_name ? ` → ${action.replacement_entity_name}` : ""}
      </Badge>
      {action.action === "review" && (
        <Badge size="sm" variant="filled" color="yellow" style={{ flexShrink: 0 }}>
          {t("queue.needsDecision")}
        </Badge>
      )}
      <Text size="xs" c="dimmed" style={{ minWidth: 0 }}>
        {t("queue.evidenceSimilarity", { score: action.score.toFixed(2) })}
        {action.cohort_percentile !== null && action.cohort_percentile !== undefined
          ? ` · ${t("queue.evidencePercentile", { pct: action.cohort_percentile })}`
          : ""}
        {passage && (
          <>
            {" · "}
            <Text span size="xs" fs="italic">
              "{truncated ? passage.slice(0, 150) + "…" : passage}"
            </Text>
            {passage.length > 150 && (
              <Anchor size="xs" ml={4} onClick={() => setExpanded(e => !e)}>
                {expanded ? t("queue.evidenceLess") : t("queue.evidenceMore")}
              </Anchor>
            )}
          </>
        )}
      </Text>
    </Group>
  );
}
