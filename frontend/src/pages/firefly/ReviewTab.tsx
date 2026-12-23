import { useMemo, useState } from "react";
import {
  Stack, Paper, Text, Group, Button, Badge, Alert, Loader, Table, Select, Checkbox, SegmentedControl,
} from "@mantine/core";
import { IconSparkles, IconCheck } from "@tabler/icons-react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { api, type FireflyUncategorised, type FireflyCategoriseResult } from "../../api";
import { CounterpartyRow } from "./CounterpartiesTab";

const key = (r: { group_id: number; journal_id: number }) => `${r.group_id}:${r.journal_id}`;

function Uncategorised({ categories }: { categories: string[] }) {
  const { t, i18n } = useTranslation();
  const qc = useQueryClient();
  const [days, setDays] = useState("30");
  const [chosen, setChosen] = useState<Record<string, string>>({});
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [remember, setRemember] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<FireflyCategoriseResult | null>(null);
  const qk = ["ff-uncategorised", days];
  const list = useQuery({ queryKey: qk, queryFn: () => api.getFireflyUncategorised(Number(days)) });
  const llm = useMutation({
    mutationFn: () => api.getFireflyUncategorised(Number(days), true),
    onSuccess: (d: FireflyUncategorised) => qc.setQueryData(qk, d),
    onError: (e: Error) => setError(e.message),
  });
  const rows = useMemo(() => list.data?.rows ?? [], [list.data]);
  const value = (r: (typeof rows)[number]) => chosen[key(r)] ?? r.suggestion;
  const ready = rows.filter(r => selected.has(key(r)) && value(r));
  const apply = useMutation({
    mutationFn: () => api.categoriseFirefly(
      ready.map(r => ({ group_id: r.group_id, journal_id: r.journal_id, category: value(r), account_id: r.account_id })),
      remember,
    ),
    onSuccess: r => {
      setResult(r); setSelected(new Set()); setChosen({});
      qc.invalidateQueries({ queryKey: ["ff-uncategorised"] });
      qc.invalidateQueries({ queryKey: ["ff-counterparties"] });
      qc.invalidateQueries({ queryKey: ["ff-new-counterparties"] });
    },
    onError: (e: Error) => setError(e.message),
  });
  const toggle = (k: string, on: boolean) => setSelected(prev => {
    const next = new Set(prev);
    if (on) next.add(k); else next.delete(k);
    return next;
  });
  const withValue = rows.filter(r => value(r));
  const fmt = new Intl.NumberFormat(i18n.language, { minimumFractionDigits: 2, maximumFractionDigits: 2 });

  return (
    <Paper withBorder p="md" radius="md">
      <Group justify="space-between" mb={4} wrap="wrap">
        <Text fw={600}>{t("firefly.review.uncategorised.title")}</Text>
        <SegmentedControl size="xs" value={days} onChange={v => { setDays(v); setSelected(new Set()); }} data={[
          { value: "30", label: t("firefly.review.days", { n: 30 }) },
          { value: "90", label: t("firefly.review.days", { n: 90 }) },
          { value: "365", label: t("firefly.review.days", { n: 365 }) },
        ]} />
      </Group>
      <Text size="sm" c="dimmed" mb="sm">{t("firefly.review.uncategorised.hint")}</Text>
      {error && <Alert color="red" variant="light" mb="sm" withCloseButton onClose={() => setError(null)}>{error}</Alert>}
      {result && (
        <Alert color={result.failed.length ? "yellow" : "teal"} variant="light" mb="sm" withCloseButton onClose={() => setResult(null)}>
          {t("firefly.review.uncategorised.done", {
            n: result.categorised, skipped: result.skipped.length, failed: result.failed.length, rules: result.rules_written,
          })}
        </Alert>
      )}
      {list.isLoading ? <Loader size="sm" /> : list.error ? (
        <Alert color="red" variant="light">{(list.error as Error).message}</Alert>
      ) : rows.length === 0 ? (
        <Text size="sm" c="dimmed">{t("firefly.review.uncategorised.empty")}</Text>
      ) : (
        <>
          <Group gap="sm" mb="sm" wrap="wrap">
            <Button size="xs" variant="subtle" onClick={() => setSelected(new Set(withValue.map(key)))}>
              {t("firefly.review.uncategorised.selectSuggested", { n: withValue.length })}
            </Button>
            {list.data?.llm_available && rows.some(r => !r.suggestion) && (
              <Button size="xs" variant="light" color="yellow" leftSection={<IconSparkles size={14} />}
                loading={llm.isPending} onClick={() => llm.mutate()}>
                {t("firefly.review.uncategorised.askLlm")}
              </Button>
            )}
            <Checkbox size="xs" checked={remember} onChange={e => setRemember(e.currentTarget.checked)}
              label={t("firefly.review.uncategorised.remember")} />
            <Button size="xs" leftSection={<IconCheck size={14} />} disabled={ready.length === 0}
              loading={apply.isPending} onClick={() => apply.mutate()}>
              {t("firefly.review.uncategorised.apply", { n: ready.length })}
            </Button>
          </Group>
          <Table.ScrollContainer minWidth={380}>
            <Table striped highlightOnHover verticalSpacing={4}>
              <Table.Thead>
                <Table.Tr>
                  <Table.Th w={32} />
                  <Table.Th visibleFrom="sm">{t("firefly.review.col.date")}</Table.Th>
                  <Table.Th>{t("firefly.review.col.counterparty")}</Table.Th>
                  <Table.Th visibleFrom="md">{t("firefly.review.col.description")}</Table.Th>
                  <Table.Th ta="right">{t("firefly.review.col.amount")}</Table.Th>
                  <Table.Th>{t("firefly.review.col.category")}</Table.Th>
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {rows.map(r => {
                  const k = key(r);
                  const v = value(r);
                  return (
                    <Table.Tr key={k}>
                      <Table.Td>
                        <Checkbox size="xs" checked={selected.has(k)} disabled={!v}
                          aria-label={t("firefly.review.col.select")} onChange={e => toggle(k, e.currentTarget.checked)} />
                      </Table.Td>
                      <Table.Td visibleFrom="sm"><Text size="xs">{new Date(r.date).toLocaleDateString(i18n.language)}</Text></Table.Td>
                      <Table.Td>
                        <Text size="sm">{r.counterparty || "–"}</Text>
                        <Text size="xs" c="dimmed" hiddenFrom="sm">{new Date(r.date).toLocaleDateString(i18n.language)}</Text>
                        <Text size="xs" c="dimmed" hiddenFrom="md" lineClamp={1}>{r.description}</Text>
                      </Table.Td>
                      <Table.Td maw={320} visibleFrom="md">
                        <Text size="xs" c="dimmed" lineClamp={2}>{r.description}</Text>
                        {r.splits > 1 && <Badge size="xs" variant="outline">{t("firefly.review.split", { n: r.splits })}</Badge>}
                      </Table.Td>
                      <Table.Td ta="right">
                        <Text size="sm" c={r.type === "deposit" ? "teal" : undefined}>
                          {r.type === "deposit" ? "+" : "−"}{fmt.format(Number(r.amount))} {r.currency}
                        </Text>
                      </Table.Td>
                      <Table.Td miw={170}>
                        <Group gap={4} wrap="nowrap">
                          <Select size="xs" searchable clearable data={categories} value={v || null}
                            placeholder={t("firefly.review.pick")}
                            onChange={c => { setChosen(prev => ({ ...prev, [k]: c ?? "" })); toggle(k, Boolean(c)); }} />
                          {r.suggestion && v === r.suggestion && (
                            <Badge size="xs" variant="light" color={r.suggestion_source === "llm" ? "yellow" : "blue"}>
                              {t(`firefly.review.source.${r.suggestion_source}`)}
                            </Badge>
                          )}
                        </Group>
                      </Table.Td>
                    </Table.Tr>
                  );
                })}
              </Table.Tbody>
            </Table>
          </Table.ScrollContainer>
        </>
      )}
    </Paper>
  );
}

function NewCounterparties({ categories }: { categories: string[] }) {
  const { t } = useTranslation();
  const [days, setDays] = useState("7");
  const [error, setError] = useState<string | null>(null);
  const list = useQuery({ queryKey: ["ff-new-counterparties", days], queryFn: () => api.getFireflyNewCounterparties(Number(days)) });
  return (
    <Paper withBorder p="md" radius="md">
      <Group justify="space-between" mb={4} wrap="wrap">
        <Text fw={600}>{t("firefly.review.newCounterparties.title")}</Text>
        <SegmentedControl size="xs" value={days} onChange={setDays} data={[
          { value: "7", label: t("firefly.review.days", { n: 7 }) },
          { value: "30", label: t("firefly.review.days", { n: 30 }) },
        ]} />
      </Group>
      <Text size="sm" c="dimmed" mb="sm">{t("firefly.review.newCounterparties.hint")}</Text>
      {error && <Alert color="red" variant="light" mb="sm" withCloseButton onClose={() => setError(null)}>{error}</Alert>}
      {list.isLoading ? <Loader size="sm" /> : list.error ? (
        <Alert color="red" variant="light">{(list.error as Error).message}</Alert>
      ) : (list.data ?? []).length === 0 ? (
        <Text size="sm" c="dimmed">{t("firefly.review.newCounterparties.empty")}</Text>
      ) : (
        <Table.ScrollContainer minWidth={380}>
          <Table striped verticalSpacing={4}>
            <Table.Tbody>
              {(list.data ?? []).map(a => (
                <CounterpartyRow key={`${a.id}:${a.category}:${a.ignored}`} a={a} categories={categories} onError={setError} />
              ))}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      )}
    </Paper>
  );
}

export function ReviewTab() {
  const cats = useQuery({ queryKey: ["ff-categories"], queryFn: api.getFireflyCategories, staleTime: 5 * 60_000 });
  const categories = cats.data ?? [];
  return (
    <Stack gap="md">
      {cats.error && <Alert color="yellow" variant="light">{(cats.error as Error).message}</Alert>}
      <Uncategorised categories={categories} />
      <NewCounterparties categories={categories} />
    </Stack>
  );
}
