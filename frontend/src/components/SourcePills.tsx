import { Box, Group, Text } from "@mantine/core";
import { useTranslation } from "react-i18next";
import type { Source } from "./MarkdownText";

/** The numbered source references below an answer; `onSelect` gets the citation number. */
export function SourcePills({ sources, onSelect }: { sources: Source[]; onSelect: (n: number) => void }) {
  const { t } = useTranslation();
  return (
    <Group gap={4} mt={4} pl={2}>
      <Text size="xs" c="dimmed">
        {sources.length === 1
          ? t("discovery.oneSource")
          : t("discovery.sourceCount", { count: String(sources.length) })} →
      </Text>
      {sources.map((src, j) => (
        <Box
          key={j}
          component="button"
          type="button"
          title={`${src.title || `#${src.document_id}`} (ID ${src.document_id})${src.cited ? "" : ` – ${t("discovery.notCited")}`}`}
          onClick={() => onSelect(j + 1)}
          style={{
            display: "inline-flex", alignItems: "center", justifyContent: "center",
            width: 18, height: 18, borderRadius: "50%",
            background: src.cited ? "var(--mantine-color-teal-6)" : "var(--mantine-color-gray-5)",
            color: "white",
            fontSize: "0.6rem", fontWeight: 700,
            border: "none", cursor: "pointer",
            lineHeight: 1,
          }}
        >
          {j + 1}
        </Box>
      ))}
    </Group>
  );
}
