import { Fragment, useMemo, useState } from "react";
import {
  Stack, Paper, Text, Group, Button, Badge, Alert, Loader, Table, Select, TextInput, SegmentedControl,
  TagsInput, Checkbox, NumberInput, ActionIcon, Tooltip,
} from "@mantine/core";
import { IconCheck, IconSearch, IconRefresh, IconPlayerPlay, IconChevronRight, IconChevronDown, IconPlus } from "@tabler/icons-react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { api, type FireflyCounterparty } from "../../api";
import { SpellingsEditor } from "./SpellingsEditor";
import { DuplicatesPanel } from "./DuplicatesPanel";

const PAGE = 100;

function sameTags(a: string[], b: string[]) {
  return [...a].sort().join(" ") === [...b].sort().join(" ");
}

export function CounterpartyRow({ a, categories, onError }: { a: FireflyCounterparty; categories: string[]; onError: (m: string) => void }) {
  const { t, i18n } = useTranslation();
  const qc = useQueryClient();
  const [category, setCategory] = useState(a.category);
  const [tags, setTags] = useState<string[]>(a.tags);
  const [ignored, setIgnored] = useState(a.ignored);
  const dirty = category !== a.category || !sameTags(tags, a.tags) || ignored !== a.ignored;
  const save = useMutation({
    mutationFn: async () => {
      const r = await api.updateFireflyCounterparty(a.id, category, category ? tags : [], !category && ignored);
      // Ask here: the refresh below remounts this row, which would drop any dialog state.
      if (r.uncategorised > 0 && window.confirm(t("firefly.backfill.confirm", { name: a.name, category, n: r.uncategorised }))) {
        const done = await api.backfillFireflyCounterparty(a.id, category);
        if (done.failed.length) onError(t("firefly.backfill.failed", { n: done.failed.length, error: done.failed[0].error }));
      }
    },
    // onSettled: the rule is saved even if the backfill fails.
    onSettled: () => {
      qc.invalidateQueries({ queryKey: ["ff-counterparties"] });
      qc.invalidateQueries({ queryKey: ["ff-new-counterparties"] });
      qc.invalidateQueries({ queryKey: ["ff-uncategorised"] });
    },
    onError: (e: Error) => onError(e.message),
  });
  const [open, setOpen] = useState(false);
  const data = !a.category || categories.includes(a.category) ? categories : [a.category, ...categories];
  const spellings = a.aliases.length + a.patterns.length;
  return (
    <Fragment>
    <Table.Tr>
      <Table.Td>
        <Group gap={4} wrap="nowrap">
          <ActionIcon size="sm" variant="subtle" onClick={() => setOpen(!open)}
            aria-label={t("firefly.spellings.toggle")} aria-expanded={open}>
            {open ? <IconChevronDown size={14} /> : <IconChevronRight size={14} />}
          </ActionIcon>
          <Text size="sm" style={{ wordBreak: "break-word" }}>{a.name}</Text>
          {spellings > 0 && (
            <Tooltip label={[...a.aliases, ...a.patterns].slice(0, 8).join(" · ")}>
              <Badge size="xs" variant="outline" color="gray">{t("firefly.spellings.count", { n: spellings })}</Badge>
            </Tooltip>
          )}
        </Group>
      </Table.Td>
      <Table.Td visibleFrom="md">
        <Badge size="xs" variant="light" color={a.own ? "blue" : a.type === "expense" ? "orange" : "teal"}>
          {t(a.own ? "firefly.counterparties.type.own" : `firefly.counterparties.type.${a.type}`)}
        </Badge>
      </Table.Td>
      <Table.Td visibleFrom="md">
        <Text size="xs" c="dimmed">{a.last_activity ? new Date(a.last_activity).toLocaleDateString(i18n.language) : "–"}</Text>
      </Table.Td>
      <Table.Td miw={160}>
        {a.own
          ? <Text size="xs" c="dimmed">{t("firefly.counterparties.ownNoRule")}</Text>
          : <Select size="xs" searchable clearable data={data} value={category || null}
              placeholder={t("firefly.counterparties.noRule")} onChange={v => setCategory(v ?? "")} />}
      </Table.Td>
      <Table.Td miw={140}>
        {a.own ? null : category
          ? <TagsInput size="xs" value={tags} onChange={setTags} placeholder={t("firefly.counterparties.tagsPlaceholder")} />
          : <Checkbox size="xs" checked={ignored} onChange={e => setIgnored(e.currentTarget.checked)}
              label={t("firefly.counterparties.ignore")} />}
      </Table.Td>
      <Table.Td>
        {dirty && (
          <Tooltip label={t("firefly.counterparties.save")}>
            <ActionIcon variant="light" color="teal" aria-label={t("firefly.counterparties.save")}
              onClick={() => save.mutate()} loading={save.isPending}>
              <IconCheck size={16} />
            </ActionIcon>
          </Tooltip>
        )}
      </Table.Td>
    </Table.Tr>
    {open && (
      <Table.Tr>
        <Table.Td colSpan={6} bg="var(--mantine-color-default-hover)">
          <SpellingsEditor a={a} />
        </Table.Td>
      </Table.Tr>
    )}
    </Fragment>
  );
}

function CardPrefixes({ initial, onError }: { initial: string[]; onError: (m: string) => void }) {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const [value, setValue] = useState<string[]>(initial.map(p => p.trim()));
  const dirty = value.join("|") !== initial.map(p => p.trim()).join("|");
  const save = useMutation({
    mutationFn: () => api.updateFireflyPrefixes(value),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["ff-counterparties"] }),
    onError: (e: Error) => onError(e.message),
  });
  return (
    <Group gap="xs" align="flex-end">
      <TagsInput size="xs" w={260} label={t("firefly.counterparties.prefixes")} description={t("firefly.counterparties.prefixesHint")}
        value={value} onChange={setValue} placeholder="VISA" />
      {dirty && (
        <Button size="xs" variant="light" leftSection={<IconCheck size={14} />} loading={save.isPending} onClick={() => save.mutate()}>
          {t("firefly.spellings.save")}
        </Button>
      )}
    </Group>
  );
}

function NewCounterparty({ onError }: { onError: (m: string) => void }) {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const [name, setName] = useState("");
  const [kind, setKind] = useState<"expense" | "revenue">("expense");
  const create = useMutation({
    mutationFn: () => api.createFireflyCounterparty(name.trim(), kind),
    onSuccess: () => { setName(""); qc.invalidateQueries({ queryKey: ["ff-counterparties"] }); },
    onError: (e: Error) => onError(e.message),
  });
  return (
    <Group gap="xs" align="flex-end" wrap="wrap">
      <TextInput size="xs" w={260} label={t("firefly.counterparties.newName")} value={name}
        onChange={e => setName(e.currentTarget.value)} />
      <SegmentedControl size="xs" value={kind} onChange={v => setKind(v as "expense" | "revenue")} data={[
        { value: "expense", label: t("firefly.counterparties.type.expense") },
        { value: "revenue", label: t("firefly.counterparties.type.revenue") },
      ]} />
      <Button size="xs" variant="light" leftSection={<IconPlus size={14} />} disabled={!name.trim()}
        loading={create.isPending} onClick={() => create.mutate()}>
        {t("firefly.counterparties.create")}
      </Button>
    </Group>
  );
}

function ApplyToExisting({ onError }: { onError: (m: string) => void }) {
  const { t } = useTranslation();
  const [days, setDays] = useState<number>(365);
  const [preview, setPreview] = useState<number | null>(null);
  const [done, setDone] = useState(false);
  const check = useMutation({
    mutationFn: () => api.previewFireflyCounterpartyRules(days),
    onSuccess: r => { setPreview(r.matches); setDone(false); },
    onError: (e: Error) => onError(e.message),
  });
  const apply = useMutation({
    mutationFn: () => api.applyFireflyCounterpartyRules(days),
    onSuccess: () => { setDone(true); setPreview(null); },
    onError: (e: Error) => onError(e.message),
  });
  return (
    <Paper withBorder p="md" radius="md">
      <Text fw={600} mb={4}>{t("firefly.counterparties.applyTitle")}</Text>
      <Text size="sm" c="dimmed" mb="sm">{t("firefly.counterparties.applyHint")}</Text>
      <Group gap="sm" align="flex-end" wrap="wrap">
        <NumberInput size="xs" w={140} min={1} max={3650} value={days} label={t("firefly.counterparties.days")}
          onChange={v => { setDays(Number(v) || 1); setPreview(null); }} />
        <Button size="xs" variant="light" onClick={() => check.mutate()} loading={check.isPending}>
          {t("firefly.counterparties.preview")}
        </Button>
        {preview !== null && preview > 0 && (
          <Button size="xs" leftSection={<IconPlayerPlay size={14} />} loading={apply.isPending}
            onClick={() => { if (window.confirm(t("firefly.counterparties.applyConfirm", { n: preview, days }))) apply.mutate(); }}>
            {t("firefly.counterparties.applyButton", { n: preview })}
          </Button>
        )}
      </Group>
      {preview === 0 && <Text size="sm" c="dimmed" mt="xs">{t("firefly.counterparties.previewNone")}</Text>}
      {done && <Text size="sm" c="teal" mt="xs">{t("firefly.counterparties.applyDone")}</Text>}
    </Paper>
  );
}

export function CounterpartiesTab() {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const list = useQuery({ queryKey: ["ff-counterparties"], queryFn: () => api.getFireflyCounterparties() });
  const cats = useQuery({ queryKey: ["ff-categories"], queryFn: api.getFireflyCategories, staleTime: 5 * 60_000 });
  const [filter, setFilter] = useState("open");
  const [kind, setKind] = useState("all");
  const [search, setSearch] = useState("");
  const [limit, setLimit] = useState(PAGE);
  const [error, setError] = useState<string | null>(null);
  const reload = useMutation({
    mutationFn: () => api.getFireflyCounterparties(true),
    onSuccess: d => qc.setQueryData(["ff-counterparties"], d),
    onError: (e: Error) => setError(e.message),
  });

  const all = useMemo(() => list.data?.accounts ?? [], [list.data]);
  const counts = useMemo(() => ({
    open: all.filter(a => !a.own && !a.category && !a.ignored && a.active).length,
    mapped: all.filter(a => a.category).length,
    ignored: all.filter(a => a.ignored).length,
    own: all.filter(a => a.own).length,
  }), [all]);
  const shown = useMemo(() => {
    const q = search.trim().toLowerCase();
    return all
      .filter(a => filter === "all"
        || (filter === "open" && !a.own && !a.category && !a.ignored && a.active)
        || (filter === "mapped" && a.category)
        || (filter === "ignored" && a.ignored)
        || (filter === "own" && a.own))
      .filter(a => kind === "all" || a.type === kind || filter === "own")
      .filter(a => !q || a.name.toLowerCase().includes(q) || a.category.toLowerCase().includes(q)
        || a.tags.some(x => x.toLowerCase().includes(q)) || a.aliases.some(x => x.toLowerCase().includes(q)))
      .sort((x, y) => String(y.last_activity ?? "").localeCompare(String(x.last_activity ?? "")));
  }, [all, filter, kind, search]);

  if (list.isLoading) return <Loader size="sm" />;
  if (list.error) return <Alert color="red" variant="light">{(list.error as Error).message}</Alert>;
  const d = list.data;
  if (!d) return null;

  return (
    <Stack gap="md">
      {error && <Alert color="red" variant="light" withCloseButton onClose={() => setError(null)}>{error}</Alert>}
      <Paper withBorder p="md" radius="md">
        <Group justify="space-between" mb={4}>
          <Text fw={600}>{t("firefly.counterparties.title")}</Text>
          <Tooltip label={t("firefly.counterparties.reload")}>
            <ActionIcon variant="subtle" onClick={() => reload.mutate()} loading={reload.isPending} aria-label={t("firefly.counterparties.reload")}>
              <IconRefresh size={16} />
            </ActionIcon>
          </Tooltip>
        </Group>
        <Text size="sm" c="dimmed">{t("firefly.counterparties.hint", { group: d.group })}</Text>
        <Text size="sm" c="dimmed" mt={4}>{t("firefly.spellings.hint")}</Text>
        <Group mt="sm" align="flex-end" gap="xl" wrap="wrap">
          <NewCounterparty onError={setError} />
          <CardPrefixes initial={d.prefixes} onError={setError} />
        </Group>
        {!d.group_exists && <Alert mt="sm" color="blue" variant="light">{t("firefly.counterparties.noGroup", { group: d.group })}</Alert>}
        {d.foreign_rules.length > 0 && (
          <Alert mt="sm" color="yellow" variant="light">
            {t("firefly.counterparties.foreign", { n: d.foreign_rules.length, titles: d.foreign_rules.slice(0, 5).join(", ") })}
          </Alert>
        )}
        {d.orphans.length > 0 && (
          <Alert mt="sm" color="yellow" variant="light">
            {t("firefly.counterparties.orphans", { n: d.orphans.length, ids: d.orphans.slice(0, 10).join(", ") })}
          </Alert>
        )}
      </Paper>

      <Paper withBorder p="md" radius="md">
        <Group justify="space-between" mb="sm" wrap="wrap" gap="sm">
          <Group gap="sm" wrap="wrap">
            <SegmentedControl size="xs" value={filter} onChange={v => { setFilter(v); setLimit(PAGE); }} data={[
              { value: "open", label: `${t("firefly.counterparties.filter.open")} (${counts.open})` },
              { value: "mapped", label: `${t("firefly.counterparties.filter.mapped")} (${counts.mapped})` },
              { value: "ignored", label: `${t("firefly.counterparties.filter.ignored")} (${counts.ignored})` },
              { value: "own", label: `${t("firefly.counterparties.filter.own")} (${counts.own})` },
              { value: "all", label: `${t("firefly.counterparties.filter.all")} (${all.length})` },
            ]} />
            <SegmentedControl size="xs" value={kind} onChange={setKind} data={[
              { value: "all", label: t("firefly.counterparties.filter.all") },
              { value: "expense", label: t("firefly.counterparties.type.expense") },
              { value: "revenue", label: t("firefly.counterparties.type.revenue") },
            ]} />
          </Group>
          <TextInput size="xs" w={240} leftSection={<IconSearch size={14} />} value={search}
            placeholder={t("firefly.counterparties.search")} onChange={e => { setSearch(e.currentTarget.value); setLimit(PAGE); }} />
        </Group>
        {shown.length === 0
          ? <Text size="sm" c="dimmed">{t("firefly.counterparties.empty")}</Text>
          : (
            <Table.ScrollContainer minWidth={380}>
              <Table striped highlightOnHover verticalSpacing={4}>
                <Table.Thead>
                  <Table.Tr>
                    <Table.Th>{t("firefly.counterparties.col.name")}</Table.Th>
                    <Table.Th visibleFrom="md">{t("firefly.counterparties.col.type")}</Table.Th>
                    <Table.Th visibleFrom="md">{t("firefly.counterparties.col.last")}</Table.Th>
                    <Table.Th>{t("firefly.counterparties.col.category")}</Table.Th>
                    <Table.Th>{t("firefly.counterparties.col.tags")}</Table.Th>
                    <Table.Th />
                  </Table.Tr>
                </Table.Thead>
                <Table.Tbody>
                  {shown.slice(0, limit).map(a => (
                    <CounterpartyRow key={`${a.id}:${a.category}:${a.tags.join(" ")}:${a.ignored}:${a.name}`} a={a}
                      categories={cats.data ?? []} onError={setError} />
                  ))}
                </Table.Tbody>
              </Table>
            </Table.ScrollContainer>
          )}
        {shown.length > limit && (
          <Group justify="center" mt="sm">
            <Button size="xs" variant="subtle" onClick={() => setLimit(limit + PAGE)}>
              {t("firefly.counterparties.more", { n: shown.length - limit })}
            </Button>
          </Group>
        )}
      </Paper>

      <DuplicatesPanel />
      <ApplyToExisting onError={setError} />
    </Stack>
  );
}
