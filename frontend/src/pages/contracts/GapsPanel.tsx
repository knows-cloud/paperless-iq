import { useState } from "react";
import { Accordion, Alert, Stack, Table, Text } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { api, type ContractGap } from "../../api";
import { useMoney } from "../firefly/PlanningTab";

const SECTION = "gaps";

/** Recurring payments without a contract document; asks Firefly and Paperless only once opened. */
export function GapsPanel() {
  const { t } = useTranslation();
  const [open, setOpen] = useState<string | null>(null);
  const gaps = useQuery({ queryKey: ["contract-gaps"], queryFn: api.getContractGaps, enabled: open === SECTION });
  const data = gaps.data;

  return (
    <Accordion variant="contained" radius="md" value={open} onChange={setOpen}>
      <Accordion.Item value={SECTION}>
        <Accordion.Control>{t("contracts.gaps.title")}</Accordion.Control>
        <Accordion.Panel>
          <Stack gap="sm">
            <Text size="sm" c="dimmed">{t("contracts.gaps.description")}</Text>
            {gaps.error && <Alert color="red" variant="light">{gaps.error.message}</Alert>}
            {gaps.isLoading && <Text size="sm">{t("common.loading")}</Text>}
            {data && (
              <>
                <GapList title={t("contracts.gaps.noDocument")} rows={data.no_document} currency={data.currency} />
                <GapList
                  title={t("contracts.gaps.noCorrespondent")}
                  hint={t("contracts.gaps.noCorrespondentHint")}
                  rows={data.no_correspondent}
                  currency={data.currency}
                />
              </>
            )}
          </Stack>
        </Accordion.Panel>
      </Accordion.Item>
    </Accordion>
  );
}

function GapList({ title, hint, rows, currency }: {
  title: string; hint?: string; rows: ContractGap[]; currency: string;
}) {
  const { t, i18n } = useTranslation();
  const money = useMoney(currency);
  return (
    <Stack gap={4}>
      <Text fw={600} size="sm">{title}</Text>
      {hint && <Text size="xs" c="dimmed">{hint}</Text>}
      {rows.length === 0 ? (
        <Text size="sm" c="dimmed">{t("contracts.gaps.none")}</Text>
      ) : (
        <Table.ScrollContainer minWidth={420}>
          <Table aria-label={title}>
            <Table.Thead>
              <Table.Tr>
                <Table.Th>{t("contracts.gaps.name")}</Table.Th>
                <Table.Th>{t("firefly.planning.subs.frequency")}</Table.Th>
                <Table.Th ta="right">{t("contracts.gaps.amount")}</Table.Th>
                <Table.Th>{t("contracts.gaps.last")}</Table.Th>
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {rows.map((row, i) => (
                <Table.Tr key={i}>
                  <Table.Td>{row.name}</Table.Td>
                  <Table.Td>{t(`firefly.planning.freq.${row.frequency}`)}</Table.Td>
                  <Table.Td ta="right">{money(row.amount)}</Table.Td>
                  {/* With a time, else the date is read as UTC and may show the day before. */}
                  <Table.Td>{new Date(`${row.last}T00:00:00`).toLocaleDateString(i18n.language)}</Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      )}
    </Stack>
  );
}
