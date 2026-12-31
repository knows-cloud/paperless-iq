import { Badge, Box, Button, Group, Select, Text, TextInput } from "@mantine/core";
import { useTranslation } from "react-i18next";
import type { ContractProposal } from "../../api";
import { cannotKeep, CONTRACT_END, editsFor, inputValue, isLocked, OPTIONS, type Draft } from "./draft";

interface Props {
  proposal: ContractProposal;
  name: string;
  draft: Draft;
  onDraft: (draft: Draft) => void;
  editable: boolean;
  documentLink: (id: number) => React.ReactNode;
}

export function FieldRow({ proposal, name, draft, onDraft, editable, documentLink }: Props) {
  const { t } = useTranslation();
  const field = proposal.fields[name];
  const current = proposal.current[name] ?? "";
  const conflict = draft.conflicts.includes(name);
  const locked = isLocked(proposal, draft, name);
  const value = inputValue(proposal, draft, name);
  const open = proposal.status === "pending" || proposal.status === "failed";

  const set = (next: string) => onDraft({ ...draft, values: { ...draft.values, [name]: next } });
  const toggleLock = () => {
    const { [name]: _dropped, ...values } = draft.values;
    const unlocked = locked ? [...draft.unlocked, name] : draft.unlocked.filter(n => n !== name);
    onDraft({ ...draft, values, unlocked });
  };

  // Field names and option labels are values in Paperless, so they are not translated.
  const input = name in OPTIONS ? (
    <Select
      aria-label={name}
      data={OPTIONS[name]}
      value={value || null}
      onChange={next => set(next ?? "")}
      clearable
    />
  ) : (
    <TextInput
      aria-label={name}
      type={name === CONTRACT_END ? "date" : "text"}
      value={value}
      onChange={e => set(e.currentTarget.value)}
    />
  );
  const emptied = editable && editsFor(proposal, draft)[name] === null;

  return (
    <Box>
      <Group gap="xs" mb={4}>
        <Text size="sm" fw={600}>{name}</Text>
        {field.state === "uncertain" && <Badge color="yellow" variant="light">{t("contracts.review.uncertain")}</Badge>}
        {field.state === "owned" && <Badge color="gray" variant="light">{t("contracts.review.setByHand")}</Badge>}
      </Group>
      <Text size="sm" style={{ overflowWrap: "anywhere" }}>
        <Text span c="dimmed">{t(open ? "contracts.review.current" : "contracts.review.before")} </Text>
        {current || "—"}
        {field.state === "value" && (
          <>
            <Text span c="dimmed"> → {t("contracts.review.proposed")} </Text>
            <Text span fw={600}>{field.value}</Text>
          </>
        )}
      </Text>
      {editable && (
        <Group gap="xs" mt={4} align="center">
          {!locked && <Box style={{ flex: "1 1 180px", maxWidth: 320 }}>{input}</Box>}
          {field.state === "owned" && !conflict && (
            <Button variant="default" size="compact-sm" onClick={toggleLock} aria-label={`${t(locked ? "contracts.review.change" : "contracts.review.keep")}: ${name}`}>
              {t(locked ? "contracts.review.change" : "contracts.review.keep")}
            </Button>
          )}
        </Group>
      )}
      {open && conflict && !cannotKeep(proposal, draft, name) && (
        <Text size="xs" c="red">{t("contracts.review.conflictField")}</Text>
      )}
      {editable && cannotKeep(proposal, draft, name) && value === "" && (
        <Text size="xs" c="red">{t("contracts.review.cannotKeep")}</Text>
      )}
      {emptied && <Text size="xs" c="orange">{t("contracts.review.emptied")}</Text>}
      {field.reason && (
        <Text size="xs" c="dimmed">
          {t(`contracts.reason.${field.reason}`)}
          {field.stated ? ` (${field.stated})` : ""}
        </Text>
      )}
      {field.quote && (
        <Text size="xs" c="dimmed" fs="italic" style={{ overflowWrap: "anywhere" }}>“{field.quote}”</Text>
      )}
      {field.source_document_id !== null && field.source_document_id !== proposal.document_id && (
        <Text size="xs" c="dimmed" style={{ overflowWrap: "anywhere" }}>
          {t("contracts.review.source")} {documentLink(field.source_document_id)}
        </Text>
      )}
    </Box>
  );
}
