import { Table, Text } from "@mantine/core";
import { useTranslation } from "react-i18next";
import type { DiscoveryDebugInfo } from "../api";
import type { Source } from "./MarkdownText";

const score = (value: number | null) => (value === null ? "–" : value.toFixed(3));

const filterValue = (value: string | number[]) => (Array.isArray(value) ? value.join(", ") : value);

/** How the search behind one answer went; `sources` marks what the answer got to read. */
export function DiscoveryDebug({ debug, sources = [] }: { debug: DiscoveryDebugInfo; sources?: Source[] }) {
  const { t } = useTranslation();
  const filters = Object.entries(debug.filters);

  return (
    <details style={{ marginTop: 4, paddingLeft: 2 }}>
      <summary style={{ cursor: "pointer" }}>
        <Text span size="xs" c="dimmed">{t("discovery.debug.title")}</Text>
      </summary>
      <Text size="xs" mt={4}>
        <b>{t("discovery.debug.searchQuery")}:</b> {debug.search_question}
      </Text>
      <Text size="xs">
        <b>{t("discovery.debug.filters")}:</b>{" "}
        {filters.length ? filters.map(([key, value]) => `${key} = ${filterValue(value)}`).join("; ") : "–"}
      </Text>
      <Table.ScrollContainer minWidth={420}>
        <Table fz="xs" verticalSpacing={2}>
          <Table.Thead>
            <Table.Tr>
              <Table.Th>{t("discovery.debug.candidate")}</Table.Th>
              <Table.Th>{t("discovery.debug.dense")}</Table.Th>
              <Table.Th>{t("discovery.debug.sparse")}</Table.Th>
              <Table.Th>{t("discovery.debug.rerank")}</Table.Th>
              {filters.length > 0 && <Table.Th>{t("discovery.debug.matchesFilter")}</Table.Th>}
            </Table.Tr>
          </Table.Thead>
          <Table.Tbody>
            {debug.candidates.map(c => {
              const source = sources.findIndex(s => s.document_id === c.document_id);
              return (
                <Table.Tr key={`${c.document_id}-${c.chunk_index}`}>
                  <Table.Td>
                    {source >= 0 && <b>[{source + 1}] </b>}
                    {c.title || "—"} (#{c.document_id} · {c.chunk_index})
                  </Table.Td>
                  <Table.Td>{score(c.dense_score)}</Table.Td>
                  <Table.Td>{score(c.sparse_score)}</Table.Td>
                  <Table.Td>{score(c.rerank_score)}</Table.Td>
                  {filters.length > 0 && <Table.Td>{c.matches_filter ? "✓" : ""}</Table.Td>}
                </Table.Tr>
              );
            })}
          </Table.Tbody>
        </Table>
      </Table.ScrollContainer>
      <Text size="xs" c="dimmed">{t("discovery.debug.legend")}</Text>
    </details>
  );
}
