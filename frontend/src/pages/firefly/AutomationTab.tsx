import { useEffect, useRef, useState } from "react";
import {
  Stack, Paper, Text, Group, Button, Badge, Alert, Loader, Table, Select, TextInput, Switch, Checkbox,
  Modal, NumberInput, TagsInput, ActionIcon, Tooltip, Progress, List, Code, Textarea,
} from "@mantine/core";
import { IconPlayerPlay, IconEye, IconPlus, IconPencil, IconTrash, IconArrowBackUp, IconFlask } from "@tabler/icons-react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  api, type FireflyAutomationRule, type FireflyAutomationResult, type FireflyAutomationTry, type FireflyAutomationRun, type FireflySplitPart,
} from "../../api";
import { useCounterparties } from "./counterpartyNames";

type Kind = "description" | "split";
const PLACEHOLDER = /\{([a-z][a-z0-9_]{0,19})\}/g;

function placeholders(template: string): string[] {
  return [...new Set([...template.matchAll(PLACEHOLDER)].map(m => m[1]))];
}

function useAccountOptions(filter: (type: string) => boolean) {
  return useCounterparties().filter(a => filter(a.type)).map(a => ({ value: String(a.id), label: a.name }));
}

function ResultView({ r }: { r: FireflyAutomationResult }) {
  const { t } = useTranslation();
  const accounts = useCounterparties();
  const name = (id: number) => accounts.find(a => a.id === id)?.name ?? `#${id}`;
  return (
    <Stack gap={4}>
      <Text size="sm" fw={500}>{t(`firefly.automation.kind.${r.kind}`)}: {t("firefly.automation.changes", { n: r.changes.length })}</Text>
      {r.changes.length > 0 && (
        <List size="xs" spacing={2}>
          {r.changes.slice(0, 25).map(c => (
            <List.Item key={`${c.rule}-${c.group_id}`}>
              {c.date} · {c.rule}:{" "}
              {c.items ? c.items.map(i => `„${i.before.slice(0, 60)}“ → „${i.after.slice(0, 60)}“`).join("; ")
                : `${c.description ?? ""} (${c.amount}) → ${(c.parts ?? []).map(p => `${p.amount} ${name(p.destination_id)}${p.category ? ` / ${p.category}` : ""}`).join(" + ")}`}
            </List.Item>
          ))}
          {r.changes.length > 25 && <List.Item>… +{r.changes.length - 25}</List.Item>}
        </List>
      )}
      {r.skipped.length > 0 && (
        <Alert color="yellow" variant="light" p="xs">
          <Text size="xs" fw={500}>{t("firefly.automation.skipped", { n: r.skipped.length })}</Text>
          {r.skipped.slice(0, 10).map(s => <Text key={`${s.rule}-${s.group_id}`} size="xs">{s.description}: {s.reason}</Text>)}
        </Alert>
      )}
      {r.failed.length > 0 && (
        <Alert color="red" variant="light" p="xs">
          {r.failed.map(f => <Text key={`${f.rule}-${f.group_id}`} size="xs">#{f.group_id}: {f.error}</Text>)}
        </Alert>
      )}
    </Stack>
  );
}

/** Try the rule as currently edited on a pasted booking text — reads and writes nothing in Firefly. */
function TryPanel({ kind, config }: { kind: Kind; config: FireflyAutomationRule["config"] }) {
  const { t } = useTranslation();
  const accounts = useCounterparties();
  const name = (id: number) => accounts.find(a => a.id === id)?.name ?? `#${id}`;
  const [text, setText] = useState("");
  const [amount, setAmount] = useState<number | string>("");
  const [result, setResult] = useState<FireflyAutomationTry | null>(null);
  const [error, setError] = useState<string | null>(null);
  const run = useMutation({
    mutationFn: () => api.tryFireflyAutomationRule(kind, config, text, Number(amount) || 0),
    onSuccess: r => { setResult(r); setError(null); },
    onError: (e: Error) => { setResult(null); setError(e.message); },
  });
  return (
    <Paper withBorder p="xs" radius="sm">
      <Text size="sm" fw={500}>{t("firefly.automation.try.title")}</Text>
      <Text size="xs" c="dimmed" mb={4}>{t("firefly.automation.try.hint")}</Text>
      <Textarea size="xs" autosize minRows={2} maxRows={6} value={text} onChange={e => setText(e.currentTarget.value)}
        placeholder={t("firefly.automation.try.textPlaceholder")} />
      <Group gap="xs" mt={4} align="flex-end">
        {kind === "split" && (
          <NumberInput size="xs" w={140} label={t("firefly.automation.try.amount")} decimalScale={2} min={0}
            decimalSeparator="," thousandSeparator="." value={amount} onChange={setAmount} />
        )}
        <Button size="xs" variant="light" leftSection={<IconFlask size={14} />} disabled={!text.trim()}
          loading={run.isPending} onClick={() => run.mutate()}>
          {t("firefly.automation.try.run")}
        </Button>
      </Group>
      {error && <Text size="xs" c="red" mt={4}>{error}</Text>}
      {result && (
        <Text size="xs" mt={4} c={result.matched && !result.reason ? "teal" : result.matched ? "orange" : "dimmed"}>
          {!result.matched ? t("firefly.automation.try.noMatch")
            : result.reason ? t("firefly.automation.try.noSplit", { reason: result.reason })
            : kind === "description" ? t("firefly.automation.try.description", { text: result.description ?? "" })
            : (result.parts ?? []).map(p => `${p.amount} → ${name(p.destination_id)}${p.category ? ` / ${p.category}` : ""}${p.tags.length ? ` [${p.tags.join(", ")}]` : ""}`).join("  ·  ")}
        </Text>
      )}
    </Paper>
  );
}

function RuleEditor({ kind, rule, onClose }: { kind: Kind; rule: FireflyAutomationRule | null; onClose: () => void }) {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const cats = useQuery({ queryKey: ["ff-categories"], queryFn: api.getFireflyCategories, staleTime: 5 * 60_000 });
  const counterpartyOptions = useAccountOptions(type => type === "expense" || type === "revenue");
  const destinationOptions = useAccountOptions(type => type !== "revenue");
  const c = rule?.config ?? {};
  const [name, setName] = useState(rule?.name ?? "");
  const [active, setActive] = useState(rule?.active ?? true);
  const [accountId, setAccountId] = useState<string | null>(c.account_id ? String(c.account_id) : null);
  const [contains, setContains] = useState(c.contains ?? "");
  const [after, setAfter] = useState(c.after ?? "");
  const [until, setUntil] = useState(c.until ?? "");
  const [toNotes, setToNotes] = useState(c.original_to_notes ?? true);
  const [template, setTemplate] = useState(c.template ?? "");
  const [parts, setParts] = useState<Record<string, FireflySplitPart>>(
    Object.fromEntries((c.parts ?? []).map(p => [p.amount, p])));
  const [error, setError] = useState<string | null>(null);
  const names = placeholders(template);
  const part = (n: string): FireflySplitPart =>
    parts[n] ?? { amount: n, destination_id: null, category: "", tags: [], description: "" };
  const setPart = (n: string, patch: Partial<FireflySplitPart>) => setParts(prev => ({ ...prev, [n]: { ...part(n), ...patch } }));
  const config: FireflyAutomationRule["config"] = kind === "description"
    ? { account_id: accountId ? Number(accountId) : null, contains, after, until, original_to_notes: toNotes }
    : { account_id: accountId ? Number(accountId) : null, template, parts: names.map(n => part(n)) };
  const save = useMutation({
    mutationFn: () => api.saveFireflyAutomationRule({ id: rule?.id, kind, name: name.trim(), active, config }),
    onSuccess: () => { qc.invalidateQueries({ queryKey: ["ff-automation-rules"] }); onClose(); },
    onError: (e: Error) => setError(e.message),
  });
  return (
    <Stack gap="sm">
      {error && <Alert color="red" variant="light">{error}</Alert>}
      <TextInput label={t("firefly.automation.name")} value={name} onChange={e => setName(e.currentTarget.value)} />
      {kind === "description" ? (
        <>
          <TextInput label={t("firefly.automation.desc.contains")} description={t("firefly.automation.desc.containsHint")}
            value={contains} onChange={e => setContains(e.currentTarget.value)} placeholder="purpose:" />
          <Group grow>
            <TextInput label={t("firefly.automation.desc.after")} value={after} onChange={e => setAfter(e.currentTarget.value)} placeholder="purpose:" />
            <TextInput label={t("firefly.automation.desc.until")} value={until} onChange={e => setUntil(e.currentTarget.value)} />
          </Group>
          <Select label={t("firefly.automation.counterpartyOptional")} data={counterpartyOptions} value={accountId}
            onChange={setAccountId} searchable clearable />
          <Checkbox label={t("firefly.automation.desc.toNotes")} checked={toNotes} onChange={e => setToNotes(e.currentTarget.checked)} />
        </>
      ) : (
        <>
          <Select label={t("firefly.automation.split.counterparty")} description={t("firefly.automation.split.counterpartyHint")}
            data={counterpartyOptions} value={accountId} onChange={setAccountId} searchable />
          <TextInput label={t("firefly.automation.split.template")} description={t("firefly.automation.split.templateHint")}
            value={template} onChange={e => setTemplate(e.currentTarget.value)} placeholder="Principal {principal} Interest {interest}" />
          {names.map(n => (
            <Paper key={n} withBorder p="xs" radius="sm">
              <Text size="sm" fw={500} mb={4}><Code>{`{${n}}`}</Code></Text>
              <Group grow align="flex-start">
                <Select size="xs" label={t("firefly.automation.split.destination")} data={destinationOptions}
                  value={part(n).destination_id ? String(part(n).destination_id) : null} searchable clearable
                  placeholder={t("firefly.automation.split.sameCounterparty")}
                  onChange={v => setPart(n, { destination_id: v ? Number(v) : null })} />
                <Select size="xs" label={t("firefly.automation.split.category")} data={cats.data ?? []} value={part(n).category || null}
                  searchable clearable onChange={v => setPart(n, { category: v ?? "" })} />
                <TagsInput size="xs" label={t("firefly.automation.split.tags")} value={part(n).tags}
                  onChange={v => setPart(n, { tags: v })} />
              </Group>
            </Paper>
          ))}
        </>
      )}
      <TryPanel kind={kind} config={config} />
      <Switch label={t("firefly.automation.active")} checked={active} onChange={e => setActive(e.currentTarget.checked)} />
      <Group justify="flex-end">
        <Button variant="default" onClick={onClose}>{t("common.cancel")}</Button>
        <Button onClick={() => save.mutate()} loading={save.isPending} disabled={!name.trim()}>{t("firefly.spellings.save")}</Button>
      </Group>
    </Stack>
  );
}

function RuleList({ kind }: { kind: Kind }) {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const rules = useQuery({ queryKey: ["ff-automation-rules"], queryFn: api.getFireflyAutomationRules });
  const accounts = useCounterparties();
  const [editing, setEditing] = useState<FireflyAutomationRule | null | "new">(null);
  const [preview, setPreview] = useState<{ rule: string; result: FireflyAutomationResult } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const list = (rules.data ?? []).filter(r => r.kind === kind);
  const toggle = useMutation({
    mutationFn: (r: FireflyAutomationRule) => api.saveFireflyAutomationRule({ ...r, active: !r.active }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["ff-automation-rules"] }),
    onError: (e: Error) => setError(e.message),
  });
  const remove = useMutation({
    mutationFn: (id: number) => api.deleteFireflyAutomationRule(id),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["ff-automation-rules"] }),
    onError: (e: Error) => setError(e.message),
  });
  const test = useMutation({
    mutationFn: (r: FireflyAutomationRule) => api.testFireflyAutomationRule(r.id).then(result => ({ rule: r.name, result })),
    onSuccess: setPreview, onError: (e: Error) => setError(e.message),
  });
  const summary = (r: FireflyAutomationRule) => {
    const acc = accounts.find(a => a.id === r.config.account_id)?.name;
    return kind === "description"
      ? t("firefly.automation.desc.summary", { contains: r.config.contains, after: r.config.after || "…" })
      : `${acc ?? "?"}: ${r.config.template}`;
  };
  return (
    <Paper withBorder p="md" radius="md">
      <Group justify="space-between" mb={4}>
        <Text fw={600}>{t(`firefly.automation.kind.${kind}`)}</Text>
        <Button size="xs" variant="light" leftSection={<IconPlus size={14} />} onClick={() => setEditing("new")}>
          {t("firefly.automation.newRule")}
        </Button>
      </Group>
      <Text size="sm" c="dimmed" mb="sm">{t(`firefly.automation.hint.${kind}`)}</Text>
      {error && <Alert color="red" variant="light" mb="sm" withCloseButton onClose={() => setError(null)}>{error}</Alert>}
      {list.length === 0 ? <Text size="xs" c="dimmed">{t("firefly.automation.none")}</Text> : (
        <Table verticalSpacing={4}>
          <Table.Tbody>
            {list.map(r => (
              <Table.Tr key={r.id}>
                <Table.Td w={60}><Switch size="xs" checked={r.active} onChange={() => toggle.mutate(r)} aria-label={t("firefly.automation.active")} /></Table.Td>
                <Table.Td><Text size="sm" fw={500}>{r.name}</Text><Text size="xs" c="dimmed">{summary(r)}</Text></Table.Td>
                <Table.Td w={120}>
                  <Group gap={4} wrap="nowrap">
                    <Tooltip label={t("firefly.automation.test")}>
                      <ActionIcon variant="subtle" onClick={() => test.mutate(r)} loading={test.isPending && test.variables?.id === r.id}
                        aria-label={t("firefly.automation.test")}><IconFlask size={16} /></ActionIcon>
                    </Tooltip>
                    <Tooltip label={t("firefly.automation.edit")}>
                      <ActionIcon variant="subtle" onClick={() => setEditing(r)} aria-label={t("firefly.automation.edit")}><IconPencil size={16} /></ActionIcon>
                    </Tooltip>
                    <Tooltip label={t("firefly.rules.delete")}>
                      <ActionIcon variant="subtle" color="red" aria-label={t("firefly.rules.delete")}
                        onClick={() => { if (window.confirm(t("firefly.automation.deleteConfirm", { name: r.name }))) remove.mutate(r.id); }}>
                        <IconTrash size={16} />
                      </ActionIcon>
                    </Tooltip>
                  </Group>
                </Table.Td>
              </Table.Tr>
            ))}
          </Table.Tbody>
        </Table>
      )}
      <Modal opened={editing !== null} onClose={() => setEditing(null)} size="xl"
        title={t(editing === "new" ? "firefly.automation.newRule" : "firefly.automation.edit")}>
        {editing !== null && <RuleEditor kind={kind} rule={editing === "new" ? null : editing} onClose={() => setEditing(null)} />}
      </Modal>
      <Modal opened={preview !== null} onClose={() => setPreview(null)} size="xl" title={t("firefly.automation.previewTitle", { rule: preview?.rule ?? "" })}>
        {preview && <><Text size="xs" c="dimmed" mb="xs">{t("firefly.automation.previewHint")}</Text><ResultView r={preview.result} /></>}
      </Modal>
    </Paper>
  );
}

function RunPanel() {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const settings = useQuery({ queryKey: ["settings"], queryFn: api.getSettings });
  const [days, setDays] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const job = useQuery({
    queryKey: ["ff-match"], queryFn: api.getFireflyMatch,
    refetchInterval: q => (q.state.data?.running ? 1500 : false),
  });
  const running = Boolean(job.data?.running);
  const isAutomation = job.data?.job === "automation";
  const result = isAutomation && !running ? (job.data?.stats as unknown as FireflyAutomationRun | null) : null;
  const wasRunning = useRef(false);
  useEffect(() => {
    if (wasRunning.current && !running) qc.invalidateQueries({ queryKey: ["ff-automation-log"] });
    wasRunning.current = running;
  }, [running, qc]);
  const run = useMutation({
    mutationFn: (dryRun: boolean) => api.runFireflyAutomation(dryRun, days ?? undefined),
    onSuccess: s => qc.setQueryData(["ff-match"], s), onError: (e: Error) => setError(e.message),
  });
  const s = settings.data as Record<string, unknown> | undefined;
  const groups = (s?.firefly_rerun_groups as string[] | undefined) ?? [];
  const rerunMode = String(s?.firefly_rerun_mode ?? "auto");
  return (
    <Paper withBorder p="md" radius="md">
      <Text fw={600} mb={4}>{t("firefly.automation.runTitle")}</Text>
      <Text size="sm" c="dimmed" mb="xs">{t("firefly.automation.runHint")}</Text>
      <List size="sm" type="ordered" mb="sm">
        <List.Item>{t("firefly.automation.step.description")}</List.Item>
        <List.Item>{rerunMode === "off" ? t("firefly.automation.step.rerunOff")
          : rerunMode === "auto" ? t("firefly.automation.step.rerunAuto")
          : groups.length ? t("firefly.automation.step.rerun", { groups: groups.join(", ") }) : t("firefly.automation.step.rerunNone")}</List.Item>
        <List.Item>{t("firefly.automation.step.split")}</List.Item>
        <List.Item>{s?.firefly_auto_merge ? t("firefly.automation.step.merge") : t("firefly.automation.step.mergeOff")}</List.Item>
        <List.Item>{t("firefly.automation.step.budgets")}</List.Item>
      </List>
      <Text size="xs" c="dimmed" mb="sm">
        {s?.firefly_automation_cron ? t("firefly.automation.scheduled", { cron: String(s.firefly_automation_cron) }) : t("firefly.automation.manualOnly")}
      </Text>
      {error && <Alert color="red" variant="light" mb="sm" withCloseButton onClose={() => setError(null)}>{error}</Alert>}
      <Group gap="sm" align="flex-end">
        <NumberInput size="xs" w={130} min={1} max={400} label={t("firefly.counterparties.days")}
          value={days ?? Number(s?.firefly_automation_days ?? 14)} onChange={v => setDays(Number(v) || null)} />
        <Button size="xs" variant="light" leftSection={<IconEye size={14} />} disabled={running} onClick={() => run.mutate(true)}>
          {t("firefly.automation.dryRun")}
        </Button>
        <Button size="xs" leftSection={<IconPlayerPlay size={14} />} disabled={running}
          onClick={() => { if (window.confirm(t("firefly.automation.runConfirm"))) run.mutate(false); }}>
          {t("firefly.automation.runNow")}
        </Button>
      </Group>
      {running && isAutomation && (
        <Stack gap={4} mt="sm">
          <Group gap="xs"><Loader size="xs" /><Text size="sm">{t("firefly.job.running.automation")}</Text></Group>
          {job.data?.progress && <Progress value={(100 * job.data.progress.done) / Math.max(1, job.data.progress.total)} size="sm" />}
        </Stack>
      )}
      {!running && isAutomation && job.data?.error && <Alert mt="sm" color="red" variant="light">{job.data.error}</Alert>}
      {result && (
        <Stack gap="xs" mt="sm">
          <Badge variant="light" color={result.dry_run ? "blue" : "teal"}>
            {t(result.dry_run ? "firefly.automation.wasDryRun" : "firefly.automation.wasApplied", { days: result.days })}
          </Badge>
          <ResultView r={result.description} />
          {result.rerun.length > 0 && (
            <Text size="sm">{t("firefly.automation.rerunResult")}: {result.rerun.map(r => `${r.group} (${t(`firefly.automation.rerunStatus.${r.status}`)}${r.rules?.length ? `: ${r.rules.join(", ")}` : ""})`).join(", ")}</Text>
          )}
          <ResultView r={result.split} />
          {result.merge && (
            <Stack gap={2}>
              <Text size="sm">
                {result.merge.would_merge
                  ? t("firefly.automation.wouldMerge", { n: result.merge.would_merge.length })
                  : t("firefly.duplicates.done", { n: result.merge.merged, failed: result.merge.errors?.length ?? 0 })}
              </Text>
              {result.merge.would_merge?.map((m, i) => <Text key={i} size="xs">{m.source} → {m.target}</Text>)}
              {!!result.merge.would_rename?.length && (
                <Text size="sm">{t("firefly.automation.wouldRename", { n: result.merge.would_rename.length })}</Text>
              )}
              {result.merge.would_rename?.map((m, i) => (
                <Text key={i} size="xs">{m.source} → {t("firefly.duplicates.renameTo", { name: m.target })}</Text>
              ))}
              {!!result.merge.renamed?.length && (
                <Text size="sm">{t("firefly.duplicates.renamed", { n: result.merge.renamed.length })}</Text>
              )}
              {result.merge.errors?.map((e, i) => <Text key={i} size="xs">#{e.source} → #{e.target}: {e.error}</Text>)}
            </Stack>
          )}
          {result.budgets && result.budgets.status !== "no_group" && (
            <Text size="sm">{t(`firefly.automation.budgetsStatus.${result.budgets.status}`)}</Text>
          )}
        </Stack>
      )}
    </Paper>
  );
}

function LogPanel() {
  const { t, i18n } = useTranslation();
  const qc = useQueryClient();
  const log = useQuery({ queryKey: ["ff-automation-log"], queryFn: api.getFireflyAutomationLog });
  const [error, setError] = useState<string | null>(null);
  const undo = useMutation({
    mutationFn: (id: number) => api.revertFireflyAutomation(id),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["ff-automation-log"] }),
    onError: (e: Error) => setError(e.message),
  });
  const rows = log.data ?? [];
  return (
    <Paper withBorder p="md" radius="md">
      <Text fw={600} mb={4}>{t("firefly.automation.logTitle")}</Text>
      <Text size="sm" c="dimmed" mb="sm">{t("firefly.automation.logHint")}</Text>
      {error && <Alert color="red" variant="light" mb="sm" withCloseButton onClose={() => setError(null)}>{error}</Alert>}
      {log.isLoading ? <Loader size="sm" /> : rows.length === 0 ? <Text size="xs" c="dimmed">{t("firefly.automation.logEmpty")}</Text> : (
        <Table.ScrollContainer minWidth={640}>
          <Table striped verticalSpacing={4}>
            <Table.Tbody>
              {rows.map(e => (
                <Table.Tr key={e.id}>
                  <Table.Td><Text size="xs">{e.created_at ? new Date(e.created_at).toLocaleString(i18n.language) : ""}</Text></Table.Td>
                  <Table.Td><Badge size="xs" variant="light">{t(`firefly.automation.kind.${e.kind}`)}</Badge></Table.Td>
                  <Table.Td><Text size="xs" fw={500}>{e.rule_name}</Text><Text size="xs" c="dimmed">#{e.group_id} · {e.summary}</Text></Table.Td>
                  <Table.Td>
                    {e.status === "applied" ? (
                      <Button size="compact-xs" variant="subtle" color="orange" leftSection={<IconArrowBackUp size={12} />}
                        loading={undo.isPending && undo.variables === e.id}
                        onClick={() => { if (window.confirm(t("firefly.automation.undoConfirm"))) undo.mutate(e.id); }}>
                        {t("firefly.automation.undo")}
                      </Button>
                    ) : <Badge size="xs" color="gray" variant="light">{t(`firefly.automation.status.${e.status}`)}</Badge>}
                  </Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      )}
    </Paper>
  );
}

export function AutomationTab() {
  return (
    <Stack gap="md">
      <RunPanel />
      <RuleList kind="description" />
      <RuleList kind="split" />
      <LogPanel />
    </Stack>
  );
}
