import { useEffect, useMemo, useState } from "react";
import {
  Stack, Paper, Text, Group, Button, Badge, Alert, Loader, Table, Select, Checkbox, SegmentedControl,
  Modal, NumberInput, TextInput, MultiSelect, Tooltip, Collapse, Anchor, SimpleGrid,
} from "@mantine/core";
import { IconRefresh, IconPlus, IconPlayerPlay, IconStack2 } from "@tabler/icons-react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  api, type FireflyPlanning, type PlanCategory, type PlanLevel, type PlanLevels, type PlanBudget,
  type PlanSubscription, type PlanSubscriptionSuggestion, type PlanFrequency,
} from "../../api";

const LEVELS: PlanLevel[] = ["aggressive", "realistic", "keep"];
const FREQS: PlanFrequency[] = ["weekly", "monthly", "quarterly", "half-year", "yearly"];
const COMMA_LOCALES = ["de", "fr", "it", "es"];

export function useMoney(currency: string) {
  const { i18n } = useTranslation();
  return useMemo(() => {
    const fmt = currency
      ? new Intl.NumberFormat(i18n.language, { style: "currency", currency, maximumFractionDigits: 2 })
      : new Intl.NumberFormat(i18n.language, { maximumFractionDigits: 2 });
    return (v: string | number | null | undefined) => (v == null || v === "" ? "–" : fmt.format(Number(v)));
  }, [currency, i18n.language]);
}

function useSeparators() {
  const { i18n } = useTranslation();
  const comma = COMMA_LOCALES.includes(i18n.language.slice(0, 2));
  return comma ? { decimalSeparator: ",", thousandSeparator: "." } : { decimalSeparator: ".", thousandSeparator: "," };
}

function Bars({ series, level }: { series: string[]; level?: number }) {
  const vals = series.map(Number);
  const max = Math.max(...vals, level ?? 0, 1);
  return (
    <Group gap={2} align="flex-end" h={28} wrap="nowrap" style={{ position: "relative" }}>
      {vals.map((v, i) => (
        <div key={i} title={v.toFixed(2)} style={{
          width: 6, height: Math.max(1, (v / max) * 28),
          background: level != null && v > level ? "var(--mantine-color-orange-5)" : "var(--mantine-color-blue-5)",
          borderRadius: 1,
        }} />
      ))}
      {level != null && (
        <div style={{ position: "absolute", left: 0, right: 0, bottom: (level / max) * 28, borderTop: "1px dashed var(--mantine-color-gray-6)" }} />
      )}
    </Group>
  );
}

// ── Subscriptions ─────────────────────────────────────────────────────────────

function SubscriptionDialog({ s, onClose }: { s: PlanSubscriptionSuggestion | null; onClose: () => void }) {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const sep = useSeparators();
  const [name, setName] = useState("");
  const [lo, setLo] = useState<number | string>(0);
  const [hi, setHi] = useState<number | string>(0);
  const [freq, setFreq] = useState<PlanFrequency>("monthly");
  const [link, setLink] = useState(true);
  useEffect(() => {
    if (!s) return;
    setName(s.name); setLo(Number(s.amount_min)); setHi(Number(s.amount_max)); setFreq(s.frequency); setLink(true);
  }, [s]);
  const save = useMutation({
    mutationFn: () => api.createFireflySubscription({
      name: name.trim(), account_id: s!.account_id, amount_min: Number(lo), amount_max: Number(hi), frequency: freq,
      anchor: s!.last, link_from: link ? s!.first : null,
    }),
    onSuccess: () => { qc.invalidateQueries({ queryKey: ["ff-planning"] }); onClose(); },
  });
  return (
    <Modal opened={!!s} onClose={onClose} title={t("firefly.planning.subs.createTitle")}>
      {s && (
        <Stack gap="sm">
          <Text size="sm" c="dimmed">{t("firefly.planning.subs.createHint", { counterparty: s.counterparty })}</Text>
          <TextInput label={t("firefly.planning.name")} value={name} onChange={e => setName(e.currentTarget.value)} maxLength={100} />
          <Group grow>
            <NumberInput label={t("firefly.planning.subs.min")} value={lo} onChange={setLo} min={0.01} decimalScale={2} {...sep} />
            <NumberInput label={t("firefly.planning.subs.max")} value={hi} onChange={setHi} min={0.01} decimalScale={2} {...sep} />
          </Group>
          <Select label={t("firefly.planning.subs.frequency")} value={freq} allowDeselect={false}
            data={FREQS.map(f => ({ value: f, label: t(`firefly.planning.freq.${f}`) }))}
            onChange={v => setFreq((v as PlanFrequency) ?? "monthly")} />
          <Checkbox checked={link} onChange={e => setLink(e.currentTarget.checked)}
            label={t("firefly.planning.subs.linkPast", { count: s.occurrences })} />
          <Text size="xs" c="dimmed">{t("firefly.planning.subs.ruleHint")}</Text>
          {save.error && <Alert color="red">{(save.error as Error).message}</Alert>}
          <Group justify="flex-end">
            <Button variant="default" onClick={onClose}>{t("common.cancel")}</Button>
            <Button loading={save.isPending} disabled={!name.trim() || Number(lo) <= 0 || Number(hi) < Number(lo)}
              onClick={() => save.mutate()}>{t("firefly.planning.create")}</Button>
          </Group>
        </Stack>
      )}
    </Modal>
  );
}

const SUB_COLORS: Record<PlanSubscription["status"], string> = {
  ok: "green", overdue: "orange", amount_changed: "yellow", never_linked: "gray", new: "blue", inactive: "gray",
};

function SubscriptionsSection({ data }: { data: FireflyPlanning }) {
  const { t, i18n } = useTranslation();
  const qc = useQueryClient();
  const money = useMoney(data.currency);
  const [dialog, setDialog] = useState<PlanSubscriptionSuggestion | null>(null);
  const [showOther, setShowOther] = useState(false);
  const d = data.subscriptions;
  const date = (v: string | null) => (v ? new Date(v).toLocaleDateString(i18n.language) : "–");
  const update = useMutation({
    mutationFn: ({ id, body }: { id: number; body: { active?: boolean; amount_min?: number; amount_max?: number } }) =>
      api.updateFireflySubscription(id, body),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["ff-planning"] }),
  });
  const busy = (id: number) => update.isPending && update.variables?.id === id;
  const fixedMonthly = [...d.suggestions, ...d.covered].reduce((a, s) => a + Number(s.monthly), 0);
  const fixFor = (s: PlanSubscription) => {
    const last = Number(s.amount_last);
    return last > Number(s.amount_max) ? { amount_max: last } : { amount_min: last };
  };
  return (
    <Stack gap="md">
      <Text size="sm" c="dimmed">
        {t("firefly.planning.subs.intro", { total: money(fixedMonthly), count: d.suggestions.length + d.covered.length })}
      </Text>
      <Paper withBorder p="md">
        <Text fw={600} mb="xs">{t("firefly.planning.subs.suggested", { count: d.suggestions.length })}</Text>
        {d.suggestions.length === 0 ? (
          <Text size="sm" c="dimmed">{t("firefly.planning.subs.none")}</Text>
        ) : (
          <Table.ScrollContainer minWidth={300}>
            <Table striped>
              <Table.Thead>
                <Table.Tr>
                  <Table.Th>{t("firefly.planning.subs.counterparty")}</Table.Th>
                  <Table.Th visibleFrom="md">{t("firefly.planning.subs.frequency")}</Table.Th>
                  <Table.Th ta="right" visibleFrom="sm">{t("firefly.planning.subs.amount")}</Table.Th>
                  <Table.Th ta="right">{t("firefly.planning.perMonth")}</Table.Th>
                  <Table.Th visibleFrom="md">{t("firefly.planning.subs.payments")}</Table.Th>
                  <Table.Th visibleFrom="lg">{t("firefly.planning.subs.next")}</Table.Th>
                  <Table.Th />
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {d.suggestions.map(s => (
                  <Table.Tr key={s.key}>
                    <Table.Td>
                      <Text size="sm">{s.counterparty}</Text>
                      <Text size="xs" c="dimmed">
                        {[t(`firefly.planning.freq.${s.frequency}`), s.category].filter(Boolean).join(" · ")}
                      </Text>
                    </Table.Td>
                    <Table.Td visibleFrom="md">{t(`firefly.planning.freq.${s.frequency}`)}</Table.Td>
                    <Table.Td ta="right" visibleFrom="sm">
                      {s.stable ? money(s.amount_avg) : `${money(s.amount_min)} – ${money(s.amount_max)}`}
                    </Table.Td>
                    <Table.Td ta="right">{money(s.monthly)}</Table.Td>
                    <Table.Td visibleFrom="md">
                      <Tooltip label={s.dates.map(x => date(x)).join(", ")} multiline w={260}>
                        <Text size="sm">{t("firefly.planning.subs.paymentsValue", { count: s.occurrences, last: date(s.last) })}</Text>
                      </Tooltip>
                    </Table.Td>
                    <Table.Td visibleFrom="lg">{date(s.next_expected)}</Table.Td>
                    <Table.Td>
                      <Button size="xs" variant="light" px="xs" onClick={() => setDialog(s)}
                        leftSection={<IconPlus size={14} />}>
                        {t("firefly.planning.create")}
                      </Button>
                    </Table.Td>
                  </Table.Tr>
                ))}
              </Table.Tbody>
            </Table>
          </Table.ScrollContainer>
        )}
      </Paper>

      <Paper withBorder p="md">
        <Text fw={600} mb="xs">{t("firefly.planning.subs.existing", { count: d.existing.length })}</Text>
        {d.existing.length === 0 ? (
          <Text size="sm" c="dimmed">{t("firefly.planning.subs.noExisting")}</Text>
        ) : (
          <Table.ScrollContainer minWidth={300}>
            <Table striped>
              <Table.Thead>
                <Table.Tr>
                  <Table.Th>{t("firefly.planning.name")}</Table.Th>
                  <Table.Th>{t("firefly.planning.status")}</Table.Th>
                  <Table.Th ta="right" visibleFrom="sm">{t("firefly.planning.subs.amount")}</Table.Th>
                  <Table.Th visibleFrom="md">{t("firefly.planning.subs.frequency")}</Table.Th>
                  <Table.Th visibleFrom="md">{t("firefly.planning.subs.lastPayment")}</Table.Th>
                  <Table.Th />
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {d.existing.map(s => (
                  <Table.Tr key={s.id}>
                    <Table.Td>
                      <Text size="sm">{s.name}</Text>
                      <Text size="xs" c="dimmed" hiddenFrom="md">
                        {[t(`firefly.planning.freq.${s.frequency}`), s.last ? date(s.last) : ""].filter(Boolean).join(" · ")}
                      </Text>
                    </Table.Td>
                    <Table.Td>
                      <Tooltip label={t(`firefly.planning.subStatusTip.${s.status}`)} multiline w={280} events={{ hover: true, focus: true, touch: true }}>
                        <Badge color={SUB_COLORS[s.status]} variant="light">{t(`firefly.planning.subStatus.${s.status}`)}</Badge>
                      </Tooltip>
                    </Table.Td>
                    <Table.Td ta="right" visibleFrom="sm">
                      {s.amount_min === s.amount_max ? money(s.amount_min) : `${money(s.amount_min)} – ${money(s.amount_max)}`}
                    </Table.Td>
                    <Table.Td visibleFrom="md">{t(`firefly.planning.freq.${s.frequency}`)}</Table.Td>
                    <Table.Td visibleFrom="md">{s.last ? `${date(s.last)} · ${money(s.amount_last)}` : "–"}</Table.Td>
                    <Table.Td>
                      {s.status === "overdue" && (
                        <Button size="xs" variant="subtle" px="xs" loading={busy(s.id)} disabled={update.isPending && !busy(s.id)}
                          onClick={() => update.mutate({ id: s.id, body: { active: false } })}>
                          {t("firefly.planning.subs.deactivate")}
                        </Button>
                      )}
                      {s.status === "amount_changed" && s.amount_last && (
                        <Button size="xs" variant="subtle" px="xs" loading={busy(s.id)} disabled={update.isPending && !busy(s.id)}
                          onClick={() => update.mutate({ id: s.id, body: fixFor(s) })}>
                          {t("firefly.planning.subs.acceptAmount", { amount: money(s.amount_last) })}
                        </Button>
                      )}
                    </Table.Td>
                  </Table.Tr>
                ))}
              </Table.Tbody>
            </Table>
          </Table.ScrollContainer>
        )}
        {update.error && <Alert color="red" mt="sm">{(update.error as Error).message}</Alert>}
      </Paper>

      {(d.covered.length > 0 || d.ended.length > 0) && (
        <div>
          <Anchor size="sm" onClick={() => setShowOther(v => !v)}>
            {t("firefly.planning.subs.other", { covered: d.covered.length, ended: d.ended.length })}
          </Anchor>
          <Collapse expanded={showOther}>
            <Stack gap={4} mt="xs">
              {d.covered.map(s => (
                <Text key={s.key} size="sm">
                  {t("firefly.planning.subs.coveredLine", {
                    counterparty: s.counterparty, subscription: s.subscription_name || `#${s.subscription_id}`,
                    amount: money(s.amount_avg), freq: t(`firefly.planning.freq.${s.frequency}`),
                  })}
                </Text>
              ))}
              {d.ended.map(s => (
                <Text key={s.key} size="sm" c="dimmed">
                  {t("firefly.planning.subs.endedLine", { counterparty: s.counterparty, amount: money(s.amount_avg), last: date(s.last) })}
                </Text>
              ))}
            </Stack>
          </Collapse>
        </div>
      )}
      <SubscriptionDialog s={dialog} onClose={() => setDialog(null)} />
    </Stack>
  );
}

// ── Budgets ───────────────────────────────────────────────────────────────────

interface BudgetDraft {
  categories: string[]; period: "monthly" | "yearly"; level: PlanLevel; name: string;
  stats?: PlanLevels;  // the card's own numbers: no request needed for this one category
}

function LevelPicker({ stats, level, onChange, money, period }: {
  stats: PlanLevels; level: PlanLevel; onChange: (l: PlanLevel) => void; money: (v: string) => string;
  period: "monthly" | "yearly";
}) {
  const { t } = useTranslation();
  if (!stats.levels) return null;
  const lv = stats.levels;
  return (
    <SimpleGrid cols={3} spacing="xs">
      {LEVELS.map(l => (
        <Paper key={l} withBorder p="xs" onClick={() => onChange(l)} style={{
          cursor: "pointer",
          borderColor: level === l ? "var(--mantine-color-blue-6)" : undefined,
          background: level === l ? "var(--mantine-color-blue-light)" : undefined,
        }}>
          <Text size="xs" c="dimmed">{t(`firefly.planning.level.${l}`)}</Text>
          <Text fw={600}>{money(lv[l].amount)}</Text>
          <Text size="xs" c="dimmed">
            {period === "yearly" || lv[l].within == null
              ? t(`firefly.planning.levelTipYearly.${l}`)
              : t("firefly.planning.within", { count: lv[l].within, months: stats.months })}
          </Text>
        </Paper>
      ))}
    </SimpleGrid>
  );
}

function BudgetDialog({ draft, onClose, data, allCategories }: {
  draft: BudgetDraft | null; onClose: () => void; data: FireflyPlanning; allCategories: string[];
}) {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const sep = useSeparators();
  const money = useMoney(data.currency);
  const [name, setName] = useState("");
  const [cats, setCats] = useState<string[]>([]);
  const [period, setPeriod] = useState<"monthly" | "yearly">("monthly");
  const [level, setLevel] = useState<PlanLevel>("realistic");
  const [amount, setAmount] = useState<number | string>("");
  const [autoType, setAutoType] = useState<"reset" | "rollover">("reset");
  const [apply, setApply] = useState(true);
  useEffect(() => {
    if (!draft) return;
    setName(draft.name); setCats(draft.categories); setPeriod(draft.period); setLevel(draft.level);
    setAmount(""); setAutoType("reset"); setApply(true);
  }, [draft]);
  const sortedCats = useMemo(() => [...cats].sort(), [cats]);
  const fromCard = !!draft?.stats && period === draft.period
    && sortedCats.join("\u0000") === [...draft.categories].sort().join("\u0000");
  const preview = useQuery({
    queryKey: ["ff-planning-preview", sortedCats, data.months, period],
    queryFn: () => api.previewFireflyBudget(sortedCats, data.months, period),
    enabled: !!draft && cats.length > 0 && !fromCard,
    staleTime: 30 * 60_000,
  });
  const stats = fromCard ? draft!.stats! : preview.data;
  const levelAmount = stats?.levels?.[level]?.amount;
  useEffect(() => { if (levelAmount) setAmount(Number(levelAmount)); }, [levelAmount]);
  const taken = new Set(data.budgets.covered.map(c => c.category));
  const nameTaken = data.budgets.names.some(n => n.toLowerCase() === name.trim().toLowerCase());
  const save = useMutation({
    mutationFn: () => api.createFireflyBudget({
      name: name.trim(), categories: cats, amount: Number(amount), period, auto_type: autoType, apply_current: apply,
    }),
    onSuccess: () => { qc.invalidateQueries({ queryKey: ["ff-planning"] }); onClose(); },
  });
  return (
    <Modal opened={!!draft} onClose={onClose} size="lg" title={t("firefly.planning.budgets.createTitle")}>
      {draft && (
        <Stack gap="sm">
          <TextInput label={t("firefly.planning.name")} value={name} onChange={e => setName(e.currentTarget.value)} maxLength={100}
            error={nameTaken ? t("firefly.planning.budgets.nameTaken") : undefined} />
          <MultiSelect label={t("firefly.planning.budgets.categories")} value={cats} onChange={setCats} searchable
            description={t("firefly.planning.budgets.categoriesHint")}
            data={allCategories.map(c => ({ value: c, label: c, disabled: taken.has(c) }))} />
          <SegmentedControl value={period} onChange={v => setPeriod(v as "monthly" | "yearly")}
            data={[{ value: "monthly", label: t("firefly.planning.budgets.monthly") },
                   { value: "yearly", label: t("firefly.planning.budgets.yearly") }]} />
          {!fromCard && preview.isLoading && <Loader size="sm" />}
          {stats && (
            <>
              {stats.series && period === "monthly" && (
                <Group gap="sm">
                  <Bars series={stats.series} level={Number(amount) || undefined} />
                  <Text size="xs" c="dimmed">
                    {t("firefly.planning.budgets.median", { amount: money(stats.median ?? "0") })}
                  </Text>
                </Group>
              )}
              <LevelPicker stats={stats} level={level} onChange={setLevel} money={money} period={period} />
            </>
          )}
          <NumberInput label={t("firefly.planning.budgets.amount", { period: t(`firefly.planning.budgets.${period}`) })}
            value={amount} onChange={setAmount} min={1} decimalScale={2} {...sep} />
          <Select label={t("firefly.planning.budgets.autoType")} value={autoType} allowDeselect={false}
            onChange={v => setAutoType((v as "reset" | "rollover") ?? "reset")}
            data={[{ value: "reset", label: t("firefly.planning.budgets.reset") },
                   { value: "rollover", label: t("firefly.planning.budgets.rollover") }]} />
          <Checkbox checked={apply} onChange={e => setApply(e.currentTarget.checked)}
            label={t(period === "monthly" ? "firefly.planning.budgets.applyMonth" : "firefly.planning.budgets.applyYear")} />
          <Text size="xs" c="dimmed">{t("firefly.planning.budgets.ruleHint")}</Text>
          {save.error && <Alert color="red">{(save.error as Error).message}</Alert>}
          <Group justify="flex-end">
            <Button variant="default" onClick={onClose}>{t("common.cancel")}</Button>
            <Button loading={save.isPending} disabled={!name.trim() || nameTaken || !cats.length || !(Number(amount) > 0)}
              onClick={() => save.mutate()}>{t("firefly.planning.create")}</Button>
          </Group>
        </Stack>
      )}
    </Modal>
  );
}

function CategoryCard({ c, money, selected, onSelect, onCreate }: {
  c: PlanCategory; money: (v: string) => string; selected: boolean; onSelect: (v: boolean) => void;
  onCreate: (level: PlanLevel) => void;
}) {
  const { t } = useTranslation();
  const [level, setLevel] = useState<PlanLevel>("realistic");
  const yearly = c.kind === "irregular";
  return (
    <Paper withBorder p="md">
      <Group justify="space-between" mb="xs" wrap="nowrap">
        <Checkbox checked={selected} onChange={e => onSelect(e.currentTarget.checked)}
          label={<Text fw={600}>{c.category}</Text>} />
        <Text size="sm" c="dimmed">
          {yearly
            ? t("firefly.planning.budgets.perYear", { amount: money(c.per_year ?? "0") })
            : t("firefly.planning.budgets.median", { amount: money(c.median ?? "0") })}
        </Text>
      </Group>
      {c.series && !yearly && <Bars series={c.series} level={Number(c.levels?.[level].amount)} />}
      <Stack gap="xs" mt="xs">
        <LevelPicker stats={c} level={level} onChange={setLevel} money={money} period={yearly ? "yearly" : "monthly"} />
        <Group justify="flex-end">
          <Button size="xs" variant="light" leftSection={<IconPlus size={14} />} onClick={() => onCreate(level)}>
            {t("firefly.planning.budgets.create")}
          </Button>
        </Group>
      </Stack>
    </Paper>
  );
}

const BUDGET_COLORS: Record<PlanBudget["status"], string> = {
  ok: "green", too_low: "orange", too_high: "yellow", unused: "gray", no_amount: "gray", too_new: "blue",
};

function BudgetsSection({ data }: { data: FireflyPlanning }) {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const money = useMoney(data.currency);
  const b = data.budgets;
  const [draft, setDraft] = useState<BudgetDraft | null>(null);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [showMore, setShowMore] = useState(false);
  const allCategories = useMemo(
    () => [...b.suggestions, ...b.more, ...b.irregular, ...b.covered, ...b.fixed].map(c => c.category).sort((x, y) => x.localeCompare(y)),
    [b],
  );
  const setAmount = useMutation({
    mutationFn: ({ id, amount }: { id: number; amount: number }) => api.updateFireflyBudgetAmount(id, amount),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["ff-planning"] }),
  });
  const applyRules = useMutation({ mutationFn: () => api.applyFireflyBudgetRules() });
  const toggle = (cat: string, on: boolean) => setSelected(prev => {
    const n = new Set(prev);
    if (on) n.add(cat); else n.delete(cat);
    return n;
  });
  const create = (c: PlanCategory, level: PlanLevel) =>
    setDraft({ categories: [c.category], period: c.kind === "irregular" ? "yearly" : "monthly", level, name: c.category, stats: c });
  const combine = () => setDraft({ categories: [...selected], period: "monthly", level: "realistic", name: "" });
  return (
    <Stack gap="md">
      <Text size="sm" c="dimmed">{t("firefly.planning.budgets.intro", { months: b.months, total: money(b.variable_total) })}</Text>
      {b.uncategorised_share > 0.05 && (
        <Alert color="yellow">
          {t("firefly.planning.budgets.uncategorised", { share: Math.round(b.uncategorised_share * 100), amount: money(b.uncategorised_total) })}
        </Alert>
      )}
      {selected.size > 1 && (
        <Group>
          <Button size="xs" leftSection={<IconStack2 size={14} />} onClick={combine}>
            {t("firefly.planning.budgets.combine", { count: selected.size })}
          </Button>
          <Button size="xs" variant="subtle" onClick={() => setSelected(new Set())}>{t("firefly.planning.budgets.clearSelection")}</Button>
        </Group>
      )}
      {b.suggestions.length === 0 ? (
        <Paper withBorder p="md"><Text size="sm" c="dimmed">{t("firefly.planning.budgets.none")}</Text></Paper>
      ) : (
        <SimpleGrid cols={{ base: 1, md: 2 }} spacing="md">
          {b.suggestions.map(c => (
            <CategoryCard key={c.category} c={c} money={money} selected={selected.has(c.category)}
              onSelect={v => toggle(c.category, v)} onCreate={l => create(c, l)} />
          ))}
        </SimpleGrid>
      )}
      {(b.more.length > 0 || b.irregular.length > 0) && (
        <div>
          <Anchor size="sm" onClick={() => setShowMore(v => !v)}>
            {t("firefly.planning.budgets.more", { count: b.more.length + b.irregular.length })}
          </Anchor>
          <Collapse expanded={showMore}>
            <SimpleGrid cols={{ base: 1, md: 2 }} spacing="md" mt="sm">
              {[...b.more, ...b.irregular].map(c => (
                <CategoryCard key={c.category} c={c} money={money} selected={selected.has(c.category)}
                  onSelect={v => toggle(c.category, v)} onCreate={l => create(c, l)} />
              ))}
            </SimpleGrid>
          </Collapse>
        </div>
      )}
      {b.fixed.length > 0 && (
        <Text size="xs" c="dimmed">{t("firefly.planning.budgets.fixed", { list: b.fixed.map(c => c.category).join(", ") })}</Text>
      )}

      <Paper withBorder p="md">
        <Group justify="space-between" mb="xs">
          <Text fw={600}>{t("firefly.planning.budgets.existing", { count: b.existing.length })}</Text>
          <Button size="xs" variant="light" leftSection={<IconPlayerPlay size={14} />} loading={applyRules.isPending}
            onClick={() => applyRules.mutate()}>
            {t("firefly.planning.budgets.applyRules")}
          </Button>
        </Group>
        {applyRules.data && (
          <Text size="xs" c={applyRules.data.applied ? "green" : "dimmed"} mb="xs">
            {t(applyRules.data.applied ? "firefly.planning.budgets.applied" : "firefly.planning.budgets.noRules")}
          </Text>
        )}
        {b.existing.length === 0 ? (
          <Text size="sm" c="dimmed">{t("firefly.planning.budgets.noExisting")}</Text>
        ) : (
          <Table.ScrollContainer minWidth={300}>
            <Table striped>
              <Table.Thead>
                <Table.Tr>
                  <Table.Th>{t("firefly.planning.name")}</Table.Th>
                  <Table.Th>{t("firefly.planning.status")}</Table.Th>
                  <Table.Th ta="right">{t("firefly.planning.perMonth")}</Table.Th>
                  <Table.Th visibleFrom="sm">{t("firefly.planning.budgets.spent")}</Table.Th>
                  <Table.Th />
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {b.existing.map(x => (
                  <Table.Tr key={x.id}>
                    <Table.Td>{x.name}</Table.Td>
                    <Table.Td>
                      <Tooltip label={t(`firefly.planning.budgetStatusTip.${x.status}`, { over: x.over ?? 0, months: x.months })} multiline w={280} events={{ hover: true, focus: true, touch: true }}>
                        <Badge color={BUDGET_COLORS[x.status]} variant="light">{t(`firefly.planning.budgetStatus.${x.status}`)}</Badge>
                      </Tooltip>
                    </Table.Td>
                    <Table.Td ta="right">{money(x.amount)}</Table.Td>
                    <Table.Td visibleFrom="sm">
                      {x.series && x.series.length > 0 ? (
                        <Group gap="xs" wrap="nowrap">
                          <Bars series={x.series} level={x.amount ? Number(x.amount) : undefined} />
                          <Text size="xs" c="dimmed">{t("firefly.planning.budgets.median", { amount: money(x.median ?? "0") })}</Text>
                        </Group>
                      ) : "–"}
                    </Table.Td>
                    <Table.Td>
                      {x.suggestion && x.amount_source === "auto" && (
                        <Button size="xs" variant="subtle" px="xs" loading={setAmount.isPending && setAmount.variables?.id === x.id}
                          disabled={setAmount.isPending && setAmount.variables?.id !== x.id}
                          onClick={() => setAmount.mutate({ id: x.id, amount: Number(x.suggestion) })}>
                          {t("firefly.planning.budgets.setTo", { amount: money(x.suggestion) })}
                        </Button>
                      )}
                      {x.suggestion && x.amount_source !== "auto" && (
                        <Text size="xs" c="dimmed">{t("firefly.planning.budgets.suggestManual", { amount: money(x.suggestion) })}</Text>
                      )}
                    </Table.Td>
                  </Table.Tr>
                ))}
              </Table.Tbody>
            </Table>
          </Table.ScrollContainer>
        )}
        {setAmount.error && <Alert color="red" mt="sm">{(setAmount.error as Error).message}</Alert>}
      </Paper>
      <BudgetDialog draft={draft} onClose={() => { setDraft(null); setSelected(new Set()); }} data={data} allCategories={allCategories} />
    </Stack>
  );
}

export function PlanningTab() {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const [months, setMonths] = useState("12");
  const [section, setSection] = useState<"subscriptions" | "budgets">("subscriptions");
  const q = useQuery({
    queryKey: ["ff-planning", months], queryFn: () => api.getFireflyPlanning(Number(months)), staleTime: 5 * 60_000,
  });
  const refresh = useMutation({
    mutationFn: () => api.getFireflyPlanning(Number(months), true),
    onSuccess: d => qc.setQueryData(["ff-planning", months], d),
  });
  return (
    <Stack gap="md">
      <Group justify="space-between">
        <SegmentedControl value={section} onChange={v => setSection(v as "subscriptions" | "budgets")}
          data={[{ value: "subscriptions", label: t("firefly.planning.sections.subscriptions") },
                 { value: "budgets", label: t("firefly.planning.sections.budgets") }]} />
        <Group gap="xs">
          <Select size="xs" w={150} value={months} allowDeselect={false} onChange={v => setMonths(v ?? "12")}
            data={["6", "12", "24"].map(m => ({ value: m, label: t("firefly.planning.months", { count: Number(m) }) }))} />
          <Button size="xs" variant="default" leftSection={<IconRefresh size={14} />} loading={refresh.isPending}
            onClick={() => refresh.mutate()}>{t("firefly.planning.refresh")}</Button>
        </Group>
      </Group>
      {q.isLoading && <Group><Loader size="sm" /><Text size="sm" c="dimmed">{t("firefly.planning.loading")}</Text></Group>}
      {q.error && <Alert color="red">{(q.error as Error).message}</Alert>}
      {q.data && (section === "subscriptions" ? <SubscriptionsSection data={q.data} /> : <BudgetsSection data={q.data} />)}
    </Stack>
  );
}
