import { Alert, Anchor, Badge, Button, Group, Paper, SimpleGrid, Text } from "@mantine/core";
import { useTranslation } from "react-i18next";
import type { ContractEdits, ContractProposal } from "../../api";
import { addsReviewTag, CONTRACT_NUMBER, editsFor, FIELD_ORDER, REVIEW_TAG, type Draft } from "./draft";
import { FieldRow } from "./FieldRow";

const STATUS_COLORS: Record<ContractProposal["status"], string> = {
  pending: "blue",
  accepted: "teal",
  rejected: "gray",
  failed: "red",
};

interface Props {
  proposal: ContractProposal;
  draft: Draft;
  onDraft: (draft: Draft) => void;
  canApprove: boolean;
  /** Base URL of Paperless; "" shows the titles without links. */
  paperlessUrl: string;
  /** No decision can be sent right now. */
  busy: boolean;
  /** Why the last decision on this card was refused. */
  error: string | null;
  onAccept: (edits: ContractEdits) => void;
  onReject: () => void;
}

export function ProposalCard({
  proposal, draft, onDraft, canApprove, paperlessUrl, busy, error, onAccept, onReject,
}: Props) {
  const { t, i18n } = useTranslation();
  const open = proposal.status === "pending" || proposal.status === "failed";
  const editable = canApprove && open;
  const number = proposal.fields[CONTRACT_NUMBER]?.value ?? proposal.current[CONTRACT_NUMBER];
  const correspondent = proposal.correspondent_name ?? t("contracts.review.noCorrespondent");
  const conflicts = draft.conflicts.filter(name => name in proposal.fields);

  const documentLink = (id: number) => {
    const title = proposal.document_titles[id] || `#${id}`;
    return paperlessUrl ? (
      <Anchor inherit href={`${paperlessUrl}/documents/${id}/details`} target="_blank" rel="noopener noreferrer">
        {title}
      </Anchor>
    ) : title;
  };

  return (
    <Paper withBorder p="md" radius="md" component="section" aria-label={[correspondent, number].filter(Boolean).join(" ")}>
      <Group gap="xs" mb={4}>
        <Text fw={700}>{correspondent}</Text>
        {number && <Text size="sm" c="dimmed">{number}</Text>}
        <Badge variant="light" color={STATUS_COLORS[proposal.status]}>{t(`contracts.status.${proposal.status}`)}</Badge>
        {proposal.flags.includes("no_number") && (
          <Badge variant="light" color="yellow">{t("contracts.review.noNumber")}</Badge>
        )}
      </Group>
      <Text size="sm" mb="md" style={{ overflowWrap: "anywhere" }}>
        {t("contracts.review.target")} {documentLink(proposal.document_id)}
      </Text>
      {proposal.source === "cancellation" && (
        <Text size="sm" mb="md">{t("contracts.review.cancellation")}</Text>
      )}

      <SimpleGrid cols={{ base: 1, sm: 2 }} spacing="md" mb="md">
        {FIELD_ORDER.filter(name => name in proposal.fields).map(name => (
          <FieldRow
            key={name}
            proposal={proposal}
            name={name}
            draft={draft}
            onDraft={onDraft}
            editable={editable}
            documentLink={documentLink}
          />
        ))}
      </SimpleGrid>

      {open && conflicts.length > 0 && (
        <Alert color="red" variant="light" mb="sm">
          {t("contracts.review.conflict", { fields: conflicts.join(", ") })}
        </Alert>
      )}
      {(error ?? proposal.error) && <Alert color="red" variant="light" mb="sm">{error ?? proposal.error}</Alert>}
      {open && addsReviewTag(proposal, draft) && (
        <Alert color="yellow" variant="light" mb="sm">{t("contracts.review.addsTag", { tag: REVIEW_TAG })}</Alert>
      )}
      {proposal.decided_at && (
        <Text size="xs" c="dimmed">
          {new Date(proposal.decided_at).toLocaleString(i18n.language)}
          {proposal.decided_by ? ` · ${proposal.decided_by}` : ""}
        </Text>
      )}
      {editable && (
        <Group gap="sm">
          <Button color="teal" disabled={busy} onClick={() => onAccept(editsFor(proposal, draft))}>
            {t("contracts.review.accept")}
          </Button>
          <Button variant="default" disabled={busy} onClick={onReject}>{t("common.reject")}</Button>
        </Group>
      )}
    </Paper>
  );
}
