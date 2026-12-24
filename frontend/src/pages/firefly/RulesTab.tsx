import { useMemo, useState } from "react";
import {
  Stack, Paper, Text, Group, Button, Badge, Alert, Loader, Table, Select, TextInput, SegmentedControl,
  ActionIcon, Tooltip,
} from "@mantine/core";
import { IconTrash, IconCheck, IconSearch } from "@tabler/icons-react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { api, type FireflyRule } from "../../api";

const SOURCE_COLOR: Record<string, string> = { manual: "blue", learned: "teal", llm: "yellow" };

function RuleRow({ r, categories, onError }: { r: FireflyRule; categories: string[]; onError: (m: string) => void }) {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const refresh = () => qc.invalidateQueries({ queryKey: ["ff-rules"] });
  const update = useMutation({
    mutationFn: (category: string) => api.updateFireflyRule(r.id, category),
    onSuccess: refresh, onError: (e: Error) => onError(e.message),
  });
  const remove = useMutation({
    mutationFn: () => api.deleteFireflyRule(r.id),
    onSuccess: refresh, onError: (e: Error) => onError(e.message),
  });
  const data = categories.includes(r.category) ? categories : [r.category, ...categories];
  return (
    <Table.Tr>
      <Table.Td visibleFrom="sm"><Text size="xs" c="dimmed">{t(`firefly.rules.kind.${r.kind}`)}</Text></Table.Td>
      <Table.Td>
        <Text size="sm" ff={r.kind === "asin" ? "monospace" : undefined} style={{ wordBreak: "break-word" }}>{r.pattern}</Text>
        <Text size="xs" c="dimmed" hiddenFrom="sm">{t(`firefly.rules.kind.${r.kind}`)} · {r.items}</Text>
      </Table.Td>
      <Table.Td miw={150}>
        <Select
          size="xs" searchable data={data} value={r.category} allowDeselect={false}
          onChange={v => { if (v && v !== r.category) update.mutate(v); }}
          disabled={update.isPending}
        />
      </Table.Td>
      <Table.Td visibleFrom="md">
        <Badge size="sm" variant="light" color={SOURCE_COLOR[r.source]}>{t(`firefly.proposals.source.${r.source}`)}</Badge>
      </Table.Td>
      <Table.Td ta="right" visibleFrom="sm">{r.items}</Table.Td>
      <Table.Td>
        <Group gap={4} wrap="nowrap">
          {r.source === "llm" && (
            <Tooltip label={t("firefly.rules.confirm")}>
              <ActionIcon variant="subtle" color="teal" aria-label={t("firefly.rules.confirm")}
                onClick={() => update.mutate(r.category)} loading={update.isPending}>
                <IconCheck size={16} />
              </ActionIcon>
            </Tooltip>
          )}
          <Tooltip label={t("firefly.rules.delete")}>
            <ActionIcon variant="subtle" color="red" aria-label={t("firefly.rules.delete")}
              onClick={() => { if (window.confirm(t("firefly.rules.deleteConfirm"))) remove.mutate(); }}>
              <IconTrash size={16} />
            </ActionIcon>
          </Tooltip>
        </Group>
      </Table.Td>
    </Table.Tr>
  );
}

export function RulesTab() {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const rules = useQuery({ queryKey: ["ff-rules"], queryFn: api.getFireflyRules });
  const cats = useQuery({ queryKey: ["ff-categories"], queryFn: api.getFireflyCategories, staleTime: 5 * 60_000 });
  const [source, setSource] = useState("all");
  const [search, setSearch] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [kind, setKind] = useState<string | null>("shop_category_prefix");
  const [pattern, setPattern] = useState("");
  const [category, setCategory] = useState<string | null>(null);

  const create = useMutation({
    mutationFn: () => api.createFireflyRule(kind ?? "shop_category_prefix", pattern.trim(), category ?? ""),
    onSuccess: () => { setPattern(""); setError(null); qc.invalidateQueries({ queryKey: ["ff-rules"] }); },
    onError: (e: Error) => setError(e.message),
  });

  const all = useMemo(() => rules.data ?? [], [rules.data]);
  const count = (s: string) => all.filter(r => r.source === s).length;
  const shown = useMemo(() => {
    const q = search.trim().toLowerCase();
    return all.filter(r => (source === "all" || r.source === source)
      && (!q || r.pattern.toLowerCase().includes(q) || r.category.toLowerCase().includes(q)));
  }, [all, source, search]);
  const categories = cats.data ?? [];
  const shownLlm = shown.filter(r => r.source === "llm");
  const confirmAll = useMutation({
    mutationFn: () => api.confirmFireflyRules(shownLlm.map(r => r.id)),
    onSuccess: () => { setError(null); qc.invalidateQueries({ queryKey: ["ff-rules"] }); },
    onError: (e: Error) => setError(e.message),
  });

  return (
    <Stack gap="md">
      {error && <Alert color="red" variant="light" withCloseButton onClose={() => setError(null)}>{error}</Alert>}
      {cats.error && <Alert color="yellow" variant="light">{(cats.error as Error).message}</Alert>}

      <Paper withBorder p="md" radius="md">
        <Text fw={600} mb="xs">{t("firefly.rules.title")}</Text>
        <Text size="sm" c="dimmed" mb="md">{t("firefly.rules.hint")}</Text>
        <Group justify="space-between" mb="sm" wrap="wrap" gap="sm">
          <SegmentedControl
            size="xs" value={source} onChange={setSource}
            data={[
              { value: "all", label: `${t("firefly.proposals.conf.all")} (${all.length})` },
              { value: "llm", label: `${t("firefly.proposals.source.llm")} (${count("llm")})` },
              { value: "manual", label: `${t("firefly.proposals.source.manual")} (${count("manual")})` },
              { value: "learned", label: `${t("firefly.proposals.source.learned")} (${count("learned")})` },
            ]}
          />
          <Group gap="sm" wrap="wrap">
          {shownLlm.length > 0 && (
            <Button
              size="xs" variant="light" color="teal" leftSection={<IconCheck size={14} />}
              loading={confirmAll.isPending}
              onClick={() => { if (window.confirm(t("firefly.rules.confirmAllPrompt", { n: shownLlm.length }))) confirmAll.mutate(); }}
            >
              {t("firefly.rules.confirmAll", { n: shownLlm.length })}
            </Button>
          )}
          <TextInput
            size="xs" leftSection={<IconSearch size={14} />} placeholder={t("firefly.rules.search")}
            value={search} onChange={e => setSearch(e.target.value)} style={{ minWidth: 220 }}
          />
          </Group>
        </Group>
        {rules.isLoading ? <Loader size="sm" /> : shown.length === 0 ? (
          <Text size="sm" c="dimmed">{t("firefly.rules.empty")}</Text>
        ) : (
          <Table.ScrollContainer minWidth={360}>
            <Table striped highlightOnHover>
              <Table.Thead>
                <Table.Tr>
                  <Table.Th visibleFrom="sm">{t("firefly.rules.kindCol")}</Table.Th>
                  <Table.Th>{t("firefly.rules.patternCol")}</Table.Th>
                  <Table.Th>{t("firefly.proposals.category")}</Table.Th>
                  <Table.Th visibleFrom="md">{t("firefly.rules.sourceCol")}</Table.Th>
                  <Table.Th ta="right" visibleFrom="sm">{t("firefly.rules.itemsCol")}</Table.Th>
                  <Table.Th />
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {shown.map(r => <RuleRow key={r.id} r={r} categories={categories} onError={setError} />)}
              </Table.Tbody>
            </Table>
          </Table.ScrollContainer>
        )}
      </Paper>

      <Paper withBorder p="md" radius="md">
        <Text fw={600} mb="sm">{t("firefly.rules.newTitle")}</Text>
        <Group align="flex-end" gap="sm" wrap="wrap">
          <Select
            label={t("firefly.rules.kindCol")} value={kind} onChange={setKind} allowDeselect={false}
            data={(["shop_category_prefix", "keyword", "asin"] as const).map(k => ({ value: k, label: t(`firefly.rules.kind.${k}`) }))}
            style={{ minWidth: 180 }}
          />
          <TextInput
            label={t("firefly.rules.patternCol")} placeholder={t(`firefly.rules.placeholder.${kind ?? "shop_category_prefix"}`)}
            value={pattern} onChange={e => setPattern(e.target.value)} style={{ flex: 1, minWidth: 220 }}
          />
          <Select
            label={t("firefly.proposals.category")} searchable data={categories} value={category} onChange={setCategory}
            style={{ minWidth: 200 }}
          />
          <Button onClick={() => create.mutate()} loading={create.isPending} disabled={!pattern.trim() || !category}>
            {t("firefly.rules.add")}
          </Button>
        </Group>
      </Paper>
    </Stack>
  );
}
