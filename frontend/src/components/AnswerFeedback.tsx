import { useState } from "react";
import { ActionIcon, Button, Group, Select, Stack, Text } from "@mantine/core";
import { useDebouncedValue } from "@mantine/hooks";
import { useMutation, useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { api } from "../api";
import type { Source } from "./MarkdownText";

export interface Turn {
  role: "user" | "assistant";
  content: string | null;
  sources?: Source[];
  error?: string;
}

/** The earlier turns as the server keeps them: only questions that got an answer. */
function historyBefore(turns: Turn[]) {
  const history: Array<{ role: string; content: string }> = [];
  for (let i = 0; i + 1 < turns.length; i += 2) {
    const question = turns[i].content;
    const answer = turns[i + 1].content;
    if (question && answer) history.push({ role: "user", content: question }, { role: "assistant", content: answer });
  }
  return history.slice(-8); // the server's verbatim window
}

const option = (id: number, title: string) => ({ value: String(id), label: `${title || "—"} (#${id})` });

/** Thumbs below an answer; `turns` is the conversation up to and including it. */
export function AnswerFeedback({ turns }: { turns: Turn[] }) {
  const { t } = useTranslation();
  const [picking, setPicking] = useState(false);
  const [picked, setPicked] = useState<{ value: string; label: string } | null>(null);
  const [search, setSearch] = useState("");

  const question = turns[turns.length - 2]?.content ?? "";
  const sources = turns[turns.length - 1]?.sources ?? [];
  const cited = sources.filter(s => s.cited).map(s => s.document_id).slice(0, 20);

  const save = useMutation({
    mutationFn: (ids: number[]) => api.addDiscoveryFeedback(question, ids, historyBefore(turns.slice(0, -2))),
  });

  // Mantine writes the label of a picked option into the search field; that is not a search.
  const [query] = useDebouncedValue(search === picked?.label ? "" : search.trim(), 300);
  const found = useQuery({
    queryKey: ["documents", "feedback", query],
    queryFn: () => api.getDocuments({ query, page_size: "10" }),
    enabled: query.length >= 2,
  });

  if (save.isSuccess) {
    return <Text size="xs" c="dimmed" mt={4} pl={2}>{t("discovery.feedback.saved")}</Text>;
  }

  // Without a search, the sources of the answer are offered.
  const offered = query.length >= 2
    ? (found.data?.items ?? []).map(d => option(d.id, d.title))
    : sources.map(s => option(s.document_id, s.title));
  const options = picked && !offered.some(o => o.value === picked.value) ? [picked, ...offered] : offered;

  return (
    <Stack gap={4} mt={4} pl={2}>
      <Group gap={4}>
        {cited.length > 0 && (
          <ActionIcon
            variant="subtle" color="gray" size="sm"
            aria-label={t("discovery.feedback.helpful")} title={t("discovery.feedback.helpful")}
            disabled={save.isPending}
            onClick={() => save.mutate(cited)}
          >👍</ActionIcon>
        )}
        <ActionIcon
          variant={picking ? "light" : "subtle"} color="gray" size="sm"
          aria-label={t("discovery.feedback.notHelpful")} title={t("discovery.feedback.notHelpful")}
          aria-expanded={picking}
          onClick={() => setPicking(open => !open)}
        >👎</ActionIcon>
      </Group>
      {picking && (
        <Group gap="xs" align="flex-end">
          <Select
            size="xs"
            style={{ flex: 1, maxWidth: 420 }}
            label={t("discovery.feedback.pickDocument")}
            placeholder={t("discovery.feedback.searchDocument")}
            searchable
            clearable
            searchValue={search}
            onSearchChange={setSearch}
            value={picked?.value ?? null}
            onChange={value => setPicked(options.find(o => o.value === value) ?? null)}
            data={options}
            filter={({ options: all }) => all}
            nothingFoundMessage={found.isFetching ? undefined : t("discovery.feedback.noMatch")}
          />
          <Button
            size="xs" variant="light" color="teal"
            disabled={!picked} loading={save.isPending}
            onClick={() => picked && save.mutate([Number(picked.value)])}
          >
            {t("discovery.feedback.save")}
          </Button>
        </Group>
      )}
      {(save.error || found.error) && (
        <Text size="xs" c="red">⚠ {(save.error ?? found.error)?.message}</Text>
      )}
    </Stack>
  );
}
