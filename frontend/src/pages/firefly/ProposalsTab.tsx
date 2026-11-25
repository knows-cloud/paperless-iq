import { useState } from "react";
import {
  Stack, Paper, Text, Group, Button, Badge, Alert, Loader, Table, Accordion, SegmentedControl, Pagination,
} from "@mantine/core";
import { IconPlayerPlay } from "@tabler/icons-react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { api, type FireflyProposal } from "../../api";

const PAGE_SIZE = 50;
const CONF_COLOR: Record<string, string> = { high: "teal", medium: "yellow", low: "red" };

function fmtMoney(v: string, lang: string, currency = "EUR"): string {
  const n = Number(v);
  if (!Number.isFinite(n)) return v;
  try {
    return n.toLocaleString(lang, { style: "currency", currency: currency || "EUR" });
  } catch {
    return n.toLocaleString(lang, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }
}

function ProposalRow({ p }: { p: FireflyProposal }) {
  const { t, i18n } = useTranslation();
  const sign = p.tx_type === "deposit" ? "+" : "−";
  return (
    <Accordion.Item value={String(p.id)}>
      <Accordion.Control>
        <Group justify="space-between" wrap="nowrap" gap="sm">
          <Stack gap={2} style={{ minWidth: 0 }}>
            <Text size="sm" fw={500} truncate>{p.description || p.counterparty}</Text>
            <Group gap={6}>
              <Text size="xs" c="dimmed">{p.tx_date}</Text>
              <Badge size="xs" variant="light" color={CONF_COLOR[p.confidence]}>{t(`firefly.proposals.conf.${p.confidence}`)}</Badge>
              {p.reasons.map(r => <Badge key={r} size="xs" variant="outline" color="gray">{t(`firefly.reasons.${r}`, r)}</Badge>)}
            </Group>
          </Stack>
          <Stack gap={0} align="flex-end" style={{ flexShrink: 0 }}>
            <Text size="sm" fw={600} c={p.tx_type === "deposit" ? "teal" : undefined}>
              {sign}{fmtMoney(p.amount, i18n.language, p.currency)}
            </Text>
            <Text size="xs" c="dimmed">{t("firefly.proposals.splitCount", { n: p.splits.length })}</Text>
          </Stack>
        </Group>
      </Accordion.Control>
      <Accordion.Panel>
        <Text size="xs" c="dimmed" mb="xs">
          {t("firefly.proposals.orders")}: {p.order_ids.join(", ")} · Firefly #{p.tx_group_id}
        </Text>
        <Table.ScrollContainer minWidth={520}>
          <Table>
            <Table.Thead>
              <Table.Tr>
                <Table.Th>{t("firefly.proposals.item")}</Table.Th>
                <Table.Th>{t("firefly.proposals.category")}</Table.Th>
                <Table.Th ta="right">{t("firefly.proposals.amount")}</Table.Th>
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {p.splits.map((s, i) => (
                <Table.Tr key={`${s.item_id}-${i}`}>
                  <Table.Td>
                    <Text size="sm">{s.quantity > 1 ? `${s.quantity} × ` : ""}{s.title}</Text>
                    {s.shop_category && <Text size="xs" c="dimmed">{s.shop_category}</Text>}
                  </Table.Td>
                  <Table.Td>
                    {s.category
                      ? <Group gap={6} wrap="nowrap">
                          <Text size="sm">{s.category}</Text>
                          <Badge size="xs" variant="light" color={s.category_source === "llm" ? "yellow" : "gray"}>
                            {t(`firefly.proposals.source.${s.category_source}`, s.category_source)}
                          </Badge>
                        </Group>
                      : <Text size="sm" c="red">{t("firefly.proposals.unmapped")}</Text>}
                  </Table.Td>
                  <Table.Td ta="right">{fmtMoney(s.amount, i18n.language, p.currency)}</Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      </Accordion.Panel>
    </Accordion.Item>
  );
}

export function ProposalsTab() {
  const { t, i18n } = useTranslation();
  const qc = useQueryClient();
  const [conf, setConf] = useState("all");
  const [page, setPage] = useState(1);

  const match = useQuery({
    queryKey: ["ff-match"],
    queryFn: api.getFireflyMatch,
    refetchInterval: q => (q.state.data?.running ? 2000 : false),
  });
  const running = Boolean(match.data?.running);
  const proposals = useQuery({
    queryKey: ["ff-proposals", conf, page, match.data?.finished_at],
    queryFn: () => api.getFireflyProposals({
      status: "pending", confidence: conf === "all" ? undefined : conf,
      limit: PAGE_SIZE, offset: (page - 1) * PAGE_SIZE,
    }),
    enabled: !running,
  });
  const start = useMutation({
    mutationFn: api.startFireflyMatch,
    onSuccess: data => qc.setQueryData(["ff-match"], data),
  });

  const st = match.data?.stats;
  const counts = proposals.data?.counts ?? {};
  const pending = (c: string) => counts[`pending:${c}`] ?? 0;
  const totalPending = pending("high") + pending("medium") + pending("low");
  const pages = Math.max(1, Math.ceil((proposals.data?.total ?? 0) / PAGE_SIZE));

  return (
    <Stack gap="md">
      <Paper withBorder p="md" radius="md">
        <Group justify="space-between" align="flex-start" mb="xs">
          <div>
            <Text fw={600}>{t("firefly.proposals.runTitle")}</Text>
            <Text size="sm" c="dimmed">{t("firefly.proposals.runHint")}</Text>
          </div>
          <Button leftSection={<IconPlayerPlay size={16} />} onClick={() => start.mutate()} loading={running || start.isPending}>
            {t("firefly.proposals.runBtn")}
          </Button>
        </Group>
        {start.error && <Alert color="red" variant="light" mt="sm">{(start.error as Error).message}</Alert>}
        {match.data?.error && <Alert color="red" variant="light" mt="sm">{match.data.error}</Alert>}
        {running && <Group gap="xs" mt="sm"><Loader size="xs" /><Text size="sm">{t("firefly.proposals.running")}</Text></Group>}
        {!running && st && (
          <Stack gap={4} mt="sm">
            <Text size="sm">{t("firefly.proposals.statsOrders", { matched: st.orders_matched, total: st.orders_total, tx: st.transactions_matched })}</Text>
            <Text size="sm">{t("firefly.proposals.statsProposals", {
              created: st.proposals_created, updated: st.proposals_updated, kept: st.proposals_kept, removed: st.proposals_removed,
            })}</Text>
            {(st.skipped_already_split > 0 || st.refunds_unmatched > 0) && (
              <Text size="sm" c="dimmed">{t("firefly.proposals.statsSkipped", { split: st.skipped_already_split, refunds: st.refunds_unmatched })}</Text>
            )}
            {st.llm_queries > 0 && (
              <Text size="sm" c="dimmed">{t("firefly.proposals.statsLlm", { queries: st.llm_queries, rules: st.llm_rules_created })}</Text>
            )}
            {match.data?.finished_at && (
              <Text size="xs" c="dimmed">{t("firefly.proposals.finishedAt", { at: new Date(match.data.finished_at).toLocaleString(i18n.language) })}</Text>
            )}
          </Stack>
        )}
        {!running && st && st.unmatched_orders.length > 0 && (
          <Accordion variant="contained" mt="sm">
            <Accordion.Item value="unmatched">
              <Accordion.Control>
                <Text size="sm">{t("firefly.proposals.unmatchedTitle", { n: st.unmatched_orders.length })}</Text>
              </Accordion.Control>
              <Accordion.Panel>
                <Text size="xs" c="dimmed" mb="xs">{t("firefly.proposals.unmatchedHint")}</Text>
                <Table.ScrollContainer minWidth={420}>
                  <Table>
                    <Table.Tbody>
                      {st.unmatched_orders.map(o => (
                        <Table.Tr key={`${o.profile_id}-${o.order_id}`}>
                          <Table.Td><Text size="sm" ff="monospace">{o.order_id}</Text></Table.Td>
                          <Table.Td>{o.order_date}</Table.Td>
                          <Table.Td ta="right">{t("firefly.proposals.itemsCount", { n: o.items })}</Table.Td>
                          <Table.Td ta="right">{fmtMoney(o.total, i18n.language)}</Table.Td>
                        </Table.Tr>
                      ))}
                    </Table.Tbody>
                  </Table>
                </Table.ScrollContainer>
              </Accordion.Panel>
            </Accordion.Item>
          </Accordion>
        )}
      </Paper>

      <Paper withBorder p="md" radius="md">
        <Group justify="space-between" mb="sm" wrap="wrap">
          <Text fw={600}>{t("firefly.proposals.listTitle")}</Text>
          <SegmentedControl
            size="xs"
            value={conf}
            onChange={v => { setConf(v); setPage(1); }}
            data={[
              { value: "all", label: `${t("firefly.proposals.conf.all")} (${totalPending})` },
              { value: "high", label: `${t("firefly.proposals.conf.high")} (${pending("high")})` },
              { value: "medium", label: `${t("firefly.proposals.conf.medium")} (${pending("medium")})` },
              { value: "low", label: `${t("firefly.proposals.conf.low")} (${pending("low")})` },
            ]}
          />
        </Group>
        <Text size="sm" c="dimmed" mb="sm">{t("firefly.proposals.listHint")}</Text>
        {proposals.isLoading ? <Loader size="sm" />
          : proposals.error ? <Alert color="red" variant="light">{(proposals.error as Error).message}</Alert>
          : (proposals.data?.items.length ?? 0) === 0 ? <Text size="sm" c="dimmed">{t("firefly.proposals.empty")}</Text>
          : (
            <Stack gap="sm">
              <Accordion variant="separated" chevronPosition="left">
                {proposals.data!.items.map(p => <ProposalRow key={p.id} p={p} />)}
              </Accordion>
              {pages > 1 && <Pagination total={pages} value={page} onChange={setPage} size="sm" />}
            </Stack>
          )}
      </Paper>
    </Stack>
  );
}
