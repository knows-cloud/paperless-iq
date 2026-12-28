import { useState } from "react";
import { useTranslation } from "react-i18next";
import { Text, Group, Box, Paper, Badge, Anchor } from "@mantine/core";
import { Passage, Source } from "./MarkdownText";

const PREVIEW = 220;

function PassageText({ label, passage }: { label: string; passage: Passage }) {
  const { t } = useTranslation();
  const [expanded, setExpanded] = useState(false);
  const needsTruncation = passage.text.length > PREVIEW;
  const displayText = expanded || !needsTruncation ? passage.text : passage.text.slice(0, PREVIEW) + "…";

  return (
    <Box
      mt="xs"
      p="xs"
      style={{
        background: "var(--mantine-color-default-hover)",
        borderRadius: "var(--mantine-radius-sm)",
        borderLeft: "2px solid var(--mantine-color-teal-4)",
      }}
    >
      <Text size="xs" fw={700} c="dimmed">[{label}]</Text>
      <Text size="xs" c="dimmed" style={{ whiteSpace: "pre-wrap", lineHeight: 1.55 }}>
        {displayText}
      </Text>
      {needsTruncation && (
        <Anchor
          component="button"
          size="xs"
          mt={4}
          onClick={() => setExpanded(e => !e)}
        >
          {expanded
            ? `▲ ${t("discovery.showLess")}`
            : `▼ ${t("discovery.moreChars", { count: String(passage.text.length - PREVIEW) })}`}
        </Anchor>
      )}
    </Box>
  );
}

/**
 * One document in the sources panel of the Discovery page: the passages the answer cites, or
 * the best one if it names none. A document the answer does not cite is greyed out.
 */
export function SourceCard({ src, index, highlighted }: { src: Source; index: number; highlighted: boolean }) {
  const { t } = useTranslation();
  const cited = src.passages.filter(p => p.cited);
  const passages = cited.length ? cited : src.passages.slice(0, 1);
  const scoreColor = src.score > 0.75 ? "teal" : src.score > 0.5 ? "yellow" : "gray";

  return (
    <Paper
      id={`source-${index + 1}`}
      withBorder
      p="sm"
      radius="md"
      mb="sm"
      style={{
        transition: "background 0.3s, border-color 0.3s",
        opacity: src.cited ? 1 : 0.6,
        ...(highlighted ? {
          background: "var(--mantine-color-teal-light)",
          borderColor: "var(--mantine-color-teal-3)",
        } : {}),
      }}
    >
      <Group gap="xs" align="flex-start" wrap="nowrap">
        <Box
          style={{
            background: src.cited ? "var(--mantine-color-teal-6)" : "var(--mantine-color-gray-6)",
            color: "white",
            borderRadius: "50%",
            width: 20, height: 20, minWidth: 20,
            display: "flex", alignItems: "center", justifyContent: "center",
            fontSize: "0.65rem", fontWeight: 700, flexShrink: 0, marginTop: 2,
          }}
        >
          {index + 1}
        </Box>

        <Box style={{ flex: 1, minWidth: 0 }}>
          <Text size="sm" fw={600} mb={4} style={{ wordBreak: "break-word", lineHeight: 1.35 }}>
            {src.title || t("discovery.documentFallback", { id: String(src.document_id) })}
          </Text>

          <Group gap={6} wrap="wrap">
            <Badge size="xs" variant="outline" color="gray" style={{ fontFamily: "monospace" }}>
              #{src.document_id}
            </Badge>
            <Badge size="xs" color={scoreColor} variant="light">
              {Math.round(src.score * 100)}%
            </Badge>
            {!src.cited && (
              <Badge size="xs" color="gray" variant="light">
                {t("discovery.notCited")}
              </Badge>
            )}
            <Anchor href={src.deeplink_url} target="_blank" rel="noopener noreferrer" size="xs" ml="auto">
              {t("discovery.open")} ↗
            </Anchor>
          </Group>

          {passages.map(p => (
            <PassageText key={p.label} label={`${index + 1}${p.label}`} passage={p} />
          ))}
        </Box>
      </Group>
    </Paper>
  );
}
