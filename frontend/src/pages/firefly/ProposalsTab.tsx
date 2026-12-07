import { useMemo, useState } from "react";
import {
  Stack, Paper, Text, Group, Button, Badge, Alert, Loader, Table, Accordion, SegmentedControl, Pagination,
  Checkbox, Select, Modal, List, Progress, SimpleGrid, Anchor,
} from "@mantine/core";
import { IconPlayerPlay, IconCheck, IconX, IconRefresh, IconUpload, IconArrowBackUp, IconDice } from "@tabler/icons-react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { api, type FireflyProposal, type FireflySample, type FireflySampleCommit } from "../../api";

const PAGE_SIZE = 50;
const CONF_COLOR: Record<string, string> = { high: "teal", medium: "yellow", low: "red" };
const MAIN_STATUSES = ["pending", "approved", "applied"] as const;
const MORE_STATUSES = ["failed", "rejected", "reverted"] as const;
type Status = typeof MAIN_STATUSES[number] | typeof MORE_STATUSES[number];

function fmtMoney(v: string, lang: string, currency = "EUR"): string {
  const n = Number(v);
  if (!Number.isFinite(n)) return v;
  try {
    return n.toLocaleString(lang, { style: "currency", currency: currency || "EUR" });
  } catch {
    return n.toLocaleString(lang, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }
}

function isCorrected(p: FireflyProposal): boolean {
  return p.splits.some(s => s.category_source === "edited" && s.suggested !== s.category);
}

interface RowProps {
  p: FireflyProposal;
  categories: string[];
  editable: boolean;
  selected?: boolean;
  onToggle?: () => void;
  onChanged: (p: FireflyProposal) => void;
  onError: (m: string) => void;
}

function ProposalRow({ p, categories, editable, selected, onToggle, onChanged, onError }: RowProps) {
  const { t, i18n } = useTranslation();
  const sign = p.tx_type === "deposit" ? "+" : "−";
  const edit = useMutation({
    mutationFn: ({ index, category }: { index: number; category: string }) => api.editFireflySplit(p.id, index, category),
    onSuccess: onChanged,
    onError: (e: Error) => onError(e.message),
  });
  return (
    <Accordion.Item value={String(p.id)}>
      <Group gap={0} wrap="nowrap" align="center">
        {onToggle && (
          <Checkbox ml="sm" checked={!!selected} onChange={onToggle} aria-label={t("firefly.proposals.select")} />
        )}
        <Accordion.Control style={{ flex: 1, minWidth: 0 }}>
          <Group justify="space-between" wrap="nowrap" gap="sm">
            <Stack gap={2} style={{ minWidth: 0 }}>
              <Text size="sm" fw={500} truncate>{p.description || p.counterparty}</Text>
              <Group gap={6}>
                <Text size="xs" c="dimmed">{p.tx_date}</Text>
                <Badge size="xs" variant="light" color={CONF_COLOR[p.confidence]}>{t(`firefly.proposals.conf.${p.confidence}`)}</Badge>
                {p.reasons.map(r => <Badge key={r} size="xs" variant="outline" color="gray">{t(`firefly.reasons.${r}`, r)}</Badge>)}
                {isCorrected(p) && <Badge size="xs" variant="light" color="blue">{t("firefly.proposals.corrected")}</Badge>}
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
      </Group>
      <Accordion.Panel>
        {p.error && <Alert color="red" variant="light" mb="xs" p="xs"><Text size="sm">{p.error}</Text></Alert>}
        <Text size="xs" c="dimmed" mb="xs">
          {t("firefly.proposals.orders")}: {p.order_ids.join(", ")} · Firefly #{p.tx_group_id}
          {p.applied_at && ` · ${t("firefly.proposals.appliedAt", { at: new Date(p.applied_at).toLocaleString(i18n.language) })}`}
        </Text>
        <Table.ScrollContainer minWidth={560}>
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
                  <Table.Td miw={220}>
                    {editable ? (
                      <Group gap={6} wrap="nowrap">
                        <Select
                          size="xs" searchable allowDeselect={false} style={{ flex: 1 }}
                          data={s.category && !categories.includes(s.category) ? [s.category, ...categories] : categories}
                          value={s.category} placeholder={t("firefly.proposals.unmapped")}
                          error={!s.category}
                          onChange={v => { if (v && v !== s.category) edit.mutate({ index: i, category: v }); }}
                          disabled={edit.isPending}
                        />
                        <Badge size="xs" variant="light" color={s.category_source === "llm" ? "yellow" : s.category_source === "edited" ? "blue" : "gray"}>
                          {t(`firefly.proposals.source.${s.category_source}`, s.category_source)}
                        </Badge>
                      </Group>
                    ) : s.category ? (
                      <Group gap={6} wrap="nowrap">
                        <Text size="sm">{s.category}</Text>
                        <Badge size="xs" variant="light" color={s.category_source === "llm" ? "yellow" : "gray"}>
                          {t(`firefly.proposals.source.${s.category_source}`, s.category_source)}
                        </Badge>
                      </Group>
                    ) : <Text size="sm" c="red">{t("firefly.proposals.unmapped")}</Text>}
                    {s.category_source === "edited" && s.suggested !== s.category && (
                      <Text size="xs" c="dimmed">{t("firefly.proposals.wasSuggested", { cat: s.suggested ?? t("firefly.proposals.unmapped") })}</Text>
                    )}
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

function SampleModal({ sample, categories, onClose, onDone, onApply }: {
  sample: FireflySample; categories: string[]; onClose: () => void; onDone: () => void; onApply: () => void;
}) {
  const { t } = useTranslation();
  const [items, setItems] = useState(sample.sample);
  const [result, setResult] = useState<FireflySampleCommit | null>(null);
  const [error, setError] = useState<string | null>(null);
  const corrected = items.filter(isCorrected).length;
  const commit = useMutation({
    mutationFn: () => api.commitFireflySample(sample.token),
    onSuccess: r => { setResult(r); if (r.approved) onDone(); },
    onError: (e: Error) => setError(e.message),
  });
  return (
    <Modal opened onClose={onClose} size="xl" title={t("firefly.sample.title")}>
      <Stack gap="sm">
        <Text size="sm">{t("firefly.sample.intro", { n: items.length, total: sample.population })}</Text>
        {error && <Alert color="red" variant="light">{error}</Alert>}
        {result?.approved && (
          <Alert color="teal" variant="light">{t("firefly.sample.approved", { n: result.changed ?? 0, rules: result.learned_rules ?? 0 })}</Alert>
        )}
        {result && !result.approved && (
          <Alert color="orange" variant="light" title={t("firefly.sample.stoppedTitle", { n: result.corrected })}>
            <Text size="sm" mb="xs">{t("firefly.sample.stoppedHint")}</Text>
            <List size="sm">
              {result.corrections.map((c, i) => (
                <List.Item key={i}>
                  {c.rule
                    ? t("firefly.sample.ruleLine", { pattern: c.rule.pattern, from: c.suggested ?? "—", to: c.corrected_to.join(", "), n: c.proposals.length })
                    : t("firefly.sample.noRuleLine", { from: c.suggested ?? "—", to: c.corrected_to.join(", "), n: c.proposals.length })}
                </List.Item>
              ))}
            </List>
          </Alert>
        )}
        {!result?.approved && (
          <>
            <Accordion variant="separated" chevronPosition="left" multiple>
              {items.map(p => (
                <ProposalRow
                  key={p.id} p={p} categories={categories} editable
                  onChanged={np => setItems(prev => prev.map(x => (x.id === np.id ? np : x)))}
                  onError={setError}
                />
              ))}
            </Accordion>
            <Group justify="space-between">
              <Text size="sm" c={corrected > 1 ? "orange" : "dimmed"}>{t("firefly.sample.correctedCount", { n: corrected })}</Text>
              <Group gap="sm">
                <Button variant="default" onClick={onClose}>{t("firefly.sample.cancel")}</Button>
                <Button leftSection={<IconCheck size={16} />} onClick={() => commit.mutate()} loading={commit.isPending}>
                  {t("firefly.sample.commit", { n: sample.population })}
                </Button>
              </Group>
            </Group>
          </>
        )}
        {result?.approved && (
          <Group justify="flex-end">
            <Button variant="default" onClick={onClose}>{t("firefly.sample.close")}</Button>
            <Button leftSection={<IconUpload size={16} />} onClick={onApply}>{t("firefly.sample.applyNow")}</Button>
          </Group>
        )}
      </Stack>
    </Modal>
  );
}

export function ProposalsTab({ onOpenRules }: { onOpenRules?: () => void }) {
  const { t, i18n } = useTranslation();
  const qc = useQueryClient();
  const [statusF, setStatusF] = useState<Status>("pending");
  const [conf, setConf] = useState("all");
  const [page, setPage] = useState(1);
  const [selected, setSelected] = useState<Set<number>>(new Set());
  const [error, setError] = useState<string | null>(null);
  const [info, setInfo] = useState<string | null>(null);
  const [sample, setSample] = useState<FireflySample | null>(null);

  const job = useQuery({
    queryKey: ["ff-match"],
    queryFn: api.getFireflyMatch,
    refetchInterval: q => (q.state.data?.running ? 2000 : false),
  });
  const running = Boolean(job.data?.running);
  const cats = useQuery({ queryKey: ["ff-categories"], queryFn: api.getFireflyCategories, staleTime: 5 * 60_000 });
  const categories = cats.data ?? [];
  const proposals = useQuery({
    queryKey: ["ff-proposals", statusF, conf, page, job.data?.finished_at],
    queryFn: () => api.getFireflyProposals({
      status: statusF, confidence: statusF === "pending" && conf !== "all" ? conf : undefined,
      limit: PAGE_SIZE, offset: (page - 1) * PAGE_SIZE,
    }),
    enabled: !running,
  });
  const refresh = () => { setSelected(new Set()); qc.invalidateQueries({ queryKey: ["ff-proposals"] }); };
  const rules = useQuery({ queryKey: ["ff-rules"], queryFn: api.getFireflyRules, staleTime: 60_000 });
  const llmRules = (rules.data ?? []).filter(r => r.source === "llm").length;
  const approveAndApply = useMutation({
    mutationFn: async () => {
      const ids = [...selected];
      const r = await api.changeFireflyStatus(ids, "approve");
      const state = r.changed > 0 ? await api.applyFireflyProposals(ids) : null;
      return { r, state };
    },
    onSuccess: ({ r, state }) => {
      const reasons = [...new Set(r.skipped.map(x => x.reason))].slice(0, 3).join(" · ");
      if (r.skipped.length) setInfo(t("firefly.proposals.statusResult", { changed: r.changed, skipped: r.skipped.length, rules: r.learned_rules }) + (reasons ? ` (${reasons})` : ""));
      if (state) qc.setQueryData(["ff-match"], state);
      refresh();
    },
    onError: (e: Error) => { setError(e.message); qc.invalidateQueries({ queryKey: ["ff-match"] }); refresh(); },
  });
  const showStatus = (st: Status) => { setStatusF(st); setPage(1); setSelected(new Set()); };

  const startJob = useMutation({
    mutationFn: (kind: "match" | "apply" | "revert" | "revertSel" | "applySel") =>
      kind === "match" ? api.startFireflyMatch()
        : kind === "apply" ? api.applyFireflyProposals()
        : kind === "applySel" ? api.applyFireflyProposals([...selected])
        : kind === "revertSel" ? api.revertFireflyProposals([...selected])
        : api.revertFireflyProposals(),
    onSuccess: data => { setSelected(new Set()); qc.setQueryData(["ff-match"], data); },
    // The job may have started even if the response got lost (e.g. "Load failed"):
    // re-read the job state so a running job is shown and polled.
    onError: (e: Error) => { setError(e.message); qc.invalidateQueries({ queryKey: ["ff-match"] }); },
  });
  const status = useMutation({
    mutationFn: (action: "approve" | "reject" | "reset") => api.changeFireflyStatus([...selected], action),
    onSuccess: r => {
      const reasons = [...new Set(r.skipped.map(x => x.reason))].slice(0, 3).join(" · ");
      setInfo(t("firefly.proposals.statusResult", { changed: r.changed, skipped: r.skipped.length, rules: r.learned_rules })
        + (reasons ? ` (${reasons})` : ""));
      refresh();
    },
    onError: (e: Error) => setError(e.message),
  });
  const draw = useMutation({
    mutationFn: () => api.drawFireflySample("high"),
    onSuccess: s => { if (s.population === 0) setInfo(t("firefly.sample.none")); else setSample(s); },
    onError: (e: Error) => setError(e.message),
  });

  const counts = useMemo(() => proposals.data?.counts ?? {}, [proposals.data]);
  const byStatus = useMemo(() => {
    const out: Record<string, number> = {};
    for (const [k, v] of Object.entries(counts)) { const s = k.split(":")[0]; out[s] = (out[s] ?? 0) + v; }
    return out;
  }, [counts]);
  const pending = (c: string) => counts[`pending:${c}`] ?? 0;
  const items = proposals.data?.items ?? [];
  const pages = Math.max(1, Math.ceil((proposals.data?.total ?? 0) / PAGE_SIZE));
  const toggle = (id: number) => setSelected(prev => { const n = new Set(prev); if (n.has(id)) n.delete(id); else n.add(id); return n; });
  const allOnPage = items.length > 0 && items.every(p => selected.has(p.id));
  const st = job.data?.stats;
  const jobKind = job.data?.job;

  const replaceItem = (np: FireflyProposal) => {
    qc.setQueryData(["ff-proposals", statusF, conf, page, job.data?.finished_at],
      (old: typeof proposals.data) => old && { ...old, items: old.items.map(x => (x.id === np.id ? np : x)) });
  };

  return (
    <Stack gap="md">
      {error && <Alert color="red" variant="light" withCloseButton onClose={() => setError(null)}>{error}</Alert>}
      {info && <Alert color="blue" variant="light" withCloseButton onClose={() => setInfo(null)}>{info}</Alert>}

      <Paper withBorder p="md" radius="md">
        <SimpleGrid cols={{ base: 1, sm: 3 }} spacing="sm">
          <Paper withBorder p="sm" radius="md">
            <Text size="xs" c="dimmed" fw={600}>{t("firefly.steps.one")}</Text>
            <Text fw={600} mb={4}>{t("firefly.steps.matchTitle")}</Text>
            <Text size="xs" c="dimmed" mb="xs">{t("firefly.steps.matchHint")}</Text>
            <Button size="xs" leftSection={<IconPlayerPlay size={14} />} onClick={() => startJob.mutate("match")}
              loading={running && jobKind === "match"} disabled={running}>
              {t("firefly.proposals.runBtn")}
            </Button>
          </Paper>
          <Paper withBorder p="sm" radius="md">
            <Text size="xs" c="dimmed" fw={600}>{t("firefly.steps.two")}</Text>
            <Text fw={600} mb={4}>{t("firefly.steps.reviewTitle", { n: byStatus.pending ?? 0 })}</Text>
            {llmRules > 0 ? (
              <Text size="xs" c="orange" mb="xs">
                {t("firefly.steps.llmHint", { n: llmRules })}{" "}
                {onOpenRules && <Anchor size="xs" component="button" onClick={onOpenRules}>{t("firefly.steps.llmLink")}</Anchor>}
              </Text>
            ) : <Text size="xs" c="dimmed" mb="xs">{t("firefly.steps.reviewHint")}</Text>}
            <Group gap="xs">
              <Button size="xs" variant="light" onClick={() => showStatus("pending")} disabled={!byStatus.pending}>
                {t("firefly.steps.show")}
              </Button>
              <Button size="xs" variant="light" color="teal" leftSection={<IconDice size={14} />}
                onClick={() => draw.mutate()} loading={draw.isPending} disabled={pending("high") === 0 || running}>
                {t("firefly.steps.sample", { n: pending("high") })}
              </Button>
            </Group>
          </Paper>
          <Paper withBorder p="sm" radius="md">
            <Text size="xs" c="dimmed" fw={600}>{t("firefly.steps.three")}</Text>
            <Text fw={600} mb={4}>{t("firefly.steps.applyTitle", { n: byStatus.approved ?? 0 })}</Text>
            <Text size="xs" c="dimmed" mb="xs">{t("firefly.steps.applyHint", { n: byStatus.applied ?? 0 })}</Text>
            <Button size="xs" leftSection={<IconUpload size={14} />} disabled={running || !byStatus.approved}
              onClick={() => { if (window.confirm(t("firefly.apply.confirm", { n: byStatus.approved ?? 0 }))) startJob.mutate("apply"); }}>
              {t("firefly.apply.all", { n: byStatus.approved ?? 0 })}
            </Button>
          </Paper>
        </SimpleGrid>
        {job.data?.error && <Alert color="red" variant="light" mt="sm">{job.data.error}</Alert>}
        {running && (
          <Stack gap={4} mt="sm">
            <Group gap="xs"><Loader size="xs" /><Text size="sm">{t(`firefly.job.running.${jobKind ?? "match"}`)}</Text></Group>
            {job.data?.progress && job.data.progress.total > 0 && (
              <>
                <Progress value={(100 * job.data.progress.done) / job.data.progress.total} size="sm" />
                <Text size="xs" c="dimmed">{t("firefly.job.progress", { done: job.data.progress.done, total: job.data.progress.total })}</Text>
              </>
            )}
          </Stack>
        )}
        {!running && st && jobKind === "match" && (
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
          </Stack>
        )}
        {!running && st && (jobKind === "apply" || jobKind === "revert") && (
          <Stack gap={4} mt="sm">
            <Text size="sm">{jobKind === "apply"
              ? t("firefly.job.applyResult", { ok: st.applied ?? 0, failed: st.failed ?? 0 })
              : t("firefly.job.revertResult", { ok: st.reverted ?? 0, failed: st.failed ?? 0 })}</Text>
            {(st.errors ?? []).slice(0, 5).map(e => <Text key={e.id} size="xs" c="red">#{e.id}: {e.error}</Text>)}
          </Stack>
        )}
        {!running && job.data?.finished_at && (
          <Text size="xs" c="dimmed" mt={4}>{t("firefly.proposals.finishedAt", { at: new Date(job.data.finished_at).toLocaleString(i18n.language) })}</Text>
        )}
        {!running && st && jobKind === "match" && st.unmatched_orders.length > 0 && (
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
        <Group justify="space-between" mb="sm" wrap="wrap" gap="sm">
          <Text fw={600}>{t("firefly.proposals.listTitle")}</Text>
          <Group gap="sm" wrap="wrap">
            <SegmentedControl
              size="xs" value={(MAIN_STATUSES as readonly string[]).includes(statusF) ? statusF : ""}
              onChange={v => showStatus(v as Status)}
              data={MAIN_STATUSES.map(s => ({ value: s, label: `${t(`firefly.pstatus.${s}`)} (${byStatus[s] ?? 0})` }))}
            />
            <Select
              size="xs" w={210} placeholder={t("firefly.steps.more")} clearable
              value={(MORE_STATUSES as readonly string[]).includes(statusF) ? statusF : null}
              onChange={v => showStatus((v as Status) ?? "pending")}
              data={MORE_STATUSES.map(s => ({ value: s, label: `${t(`firefly.pstatus.${s}`)} (${byStatus[s] ?? 0})` }))}
              error={(byStatus.failed ?? 0) > 0 && statusF !== "failed" ? t("firefly.steps.failedHint", { n: byStatus.failed }) : undefined}
            />
          </Group>
        </Group>

        {statusF === "pending" && (
          <Group justify="space-between" mb="sm" wrap="wrap" gap="sm">
            <SegmentedControl
              size="xs" value={conf}
              onChange={v => { setConf(v); setPage(1); setSelected(new Set()); }}
              data={[
                { value: "all", label: `${t("firefly.proposals.conf.all")} (${byStatus.pending ?? 0})` },
                { value: "high", label: `${t("firefly.proposals.conf.high")} (${pending("high")})` },
                { value: "medium", label: `${t("firefly.proposals.conf.medium")} (${pending("medium")})` },
                { value: "low", label: `${t("firefly.proposals.conf.low")} (${pending("low")})` },
              ]}
            />
          </Group>
        )}
        {statusF === "applied" && (byStatus.applied ?? 0) > 0 && (
          <Group justify="flex-end" mb="sm">
            <Button size="xs" variant="light" color="orange" leftSection={<IconArrowBackUp size={14} />} disabled={running}
              onClick={() => { if (window.confirm(t("firefly.revert.confirmAll", { n: byStatus.applied ?? 0 }))) startJob.mutate("revert"); }}>
              {t("firefly.revert.all", { n: byStatus.applied ?? 0 })}
            </Button>
          </Group>
        )}

        <Group gap="sm" mb="sm" wrap="wrap">
          <Checkbox
            label={t("firefly.proposals.selectPage")} checked={allOnPage}
            indeterminate={!allOnPage && items.some(p => selected.has(p.id))}
            onChange={() => setSelected(allOnPage ? new Set() : new Set(items.map(p => p.id)))}
          />
          {selected.size > 0 && (
            <>
              <Text size="sm" c="dimmed">{t("firefly.proposals.selectedCount", { n: selected.size })}</Text>
              {statusF === "pending" && (
                <>
                  <Button size="xs" leftSection={<IconUpload size={14} />} loading={approveAndApply.isPending} disabled={running}
                    onClick={() => { if (window.confirm(t("firefly.apply.confirm", { n: selected.size }))) approveAndApply.mutate(); }}>
                    {t("firefly.proposals.approveApply")}
                  </Button>
                  <Button size="xs" variant="light" leftSection={<IconCheck size={14} />} onClick={() => status.mutate("approve")} loading={status.isPending}>
                    {t("firefly.proposals.approveOnly")}
                  </Button>
                </>
              )}
              {(statusF === "pending" || statusF === "approved") && (
                <Button size="xs" variant="light" color="red" leftSection={<IconX size={14} />} onClick={() => status.mutate("reject")} loading={status.isPending}>
                  {t("firefly.proposals.reject")}
                </Button>
              )}
              {statusF === "approved" && (
                <Button size="xs" leftSection={<IconUpload size={14} />} disabled={running}
                  onClick={() => { if (window.confirm(t("firefly.apply.confirm", { n: selected.size }))) startJob.mutate("applySel"); }}>
                  {t("firefly.apply.selected")}
                </Button>
              )}
              {(statusF === "applied" || statusF === "failed") && (
                <Button size="xs" variant="light" color="orange" leftSection={<IconArrowBackUp size={14} />} disabled={running}
                  onClick={() => { if (window.confirm(t("firefly.revert.confirm", { n: selected.size }))) startJob.mutate("revertSel"); }}>
                  {t("firefly.revert.selected")}
                </Button>
              )}
              {["approved", "failed", "rejected", "reverted"].includes(statusF) && (
                <Button size="xs" variant="default" leftSection={<IconRefresh size={14} />} onClick={() => status.mutate("reset")} loading={status.isPending}>
                  {t("firefly.proposals.reset")}
                </Button>
              )}
            </>
          )}
        </Group>

        <Text size="sm" c="dimmed" mb="sm">{t(`firefly.proposals.hint.${statusF}`)}</Text>
        {proposals.isLoading ? <Loader size="sm" />
          : proposals.error ? <Alert color="red" variant="light">{(proposals.error as Error).message}</Alert>
          : items.length === 0 ? <Text size="sm" c="dimmed">{t("firefly.proposals.empty")}</Text>
          : (
            <Stack gap="sm">
              <Accordion variant="separated" chevronPosition="left" multiple>
                {items.map(p => (
                  <ProposalRow
                    key={p.id} p={p} categories={categories} editable={statusF === "pending"}
                    selected={selected.has(p.id)} onToggle={() => toggle(p.id)}
                    onChanged={replaceItem} onError={setError}
                  />
                ))}
              </Accordion>
              {pages > 1 && <Pagination total={pages} value={page} onChange={setPage} size="sm" />}
            </Stack>
          )}
      </Paper>

      {sample && (
        <SampleModal
          sample={sample} categories={categories}
          onClose={() => { setSample(null); refresh(); }}
          onDone={() => qc.invalidateQueries({ queryKey: ["ff-proposals"] })}
          onApply={() => { setSample(null); startJob.mutate("apply"); showStatus("approved"); }}
        />
      )}
    </Stack>
  );
}
