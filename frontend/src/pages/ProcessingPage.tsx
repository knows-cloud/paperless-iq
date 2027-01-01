import { useQuery } from "@tanstack/react-query";
import {
  Title, Paper, Text, Group, Stack, Badge, Progress,
  Box, Alert, Code,
} from "@mantine/core";
import { api } from "../api";
import { FailedAnalyses } from "../components/FailedAnalyses";
import { useTranslation } from "react-i18next";

export default function ProcessingPage({ canAnalyze }: { canAnalyze: boolean }) {
  const { t } = useTranslation();
  const status = useQuery({ queryKey: ["status"], queryFn: api.getStatus, refetchInterval: 3000, retry: false });
  const tracking = useQuery({ queryKey: ["tracking"], queryFn: api.getTrackingStats, refetchInterval: 10000, retry: false });
  const fieldLabels: [string, string][] = [
    ["title", t("common.title")],
    ["tags", t("analysis.tags_field")],
    ["correspondent", t("analysis.correspondent")],
    ["document_type", t("analysis.docType")],
    ["storage_path", t("analysis.storagePath_field")],
    ["custom_fields", t("analysis.customFields")],
    ["created", t("analysis.documentDate")],
  ];
  const d = status.data;
  const proc = d?.processing as Record<string, unknown> | undefined;
  const tr = tracking.data;

  const embeddingDone = (proc?.embedding_done as number) ?? 0;
  const embeddingTotal = Math.max(1, (proc?.embedding_total as number) ?? 1);
  const embeddingPct = Math.min(100, Math.round((embeddingDone / embeddingTotal) * 100));

  // Embed circuit-breaker: paused after repeated failures (e.g. a bad model ID).
  const embedPaused = proc?.embed_available === false;
  const embedError = (proc?.embed_last_error as string | null) ?? null;

  return (
    <Stack gap="md">
      <Title order={2}>{t("processing.title")}</Title>

      {embedPaused && (
        <Alert color="red" title={t("processing.embedPausedTitle")}>
          <Text size="sm" mb={embedError ? "xs" : 0}>{t("processing.embedPausedBody")}</Text>
          {embedError && <Code block>{embedError}</Code>}
        </Alert>
      )}

      {/* System Status */}
      <Paper withBorder p="md" radius="md">
        <Text fw={600} size="sm" mb="sm">{t("processing.systemStatus")}</Text>
        <Group gap="xl">
          <Group gap="xs">
            <Text size="sm" c="dimmed">{t("processing.llm")}:</Text>
            <Badge color={d?.llm_online ? "teal" : "red"} variant="light">
              {d?.llm_online ? t("processing.online") : t("processing.offline")}
            </Badge>
          </Group>
          <Group gap="xs">
            <Text size="sm" c="dimmed">{t("processing.embedding")}:</Text>
            <Badge color={d?.embed_online ? "teal" : "red"} variant="light">
              {d?.embed_online ? t("processing.online") : t("processing.offline")}
            </Badge>
          </Group>
          <Group gap="xs">
            <Text size="sm" c="dimmed">{t("processing.approvalQueue")}:</Text>
            <Text size="sm" fw={600}>{d?.queue_pending ?? 0} {t("common.pending")}</Text>
          </Group>
        </Group>
      </Paper>

      {/* Processing Queue */}
      <Paper withBorder p="md" radius="md">
        <Text fw={600} size="sm" mb="sm">{t("processing.queue")}</Text>
        {proc?.active_task ? (
          <Group gap="sm">
            <Box
              w={8} h={8}
              style={{ borderRadius: "50%", background: "var(--mantine-color-teal-5)", animation: "pulse 1.5s infinite", flexShrink: 0 }}
            />
            <Text size="sm" fw={500}>{String(proc.active_task)}</Text>
            {proc.active_priority != null && (
              <Badge variant="light" size="sm">{String(proc.active_priority)}</Badge>
            )}
          </Group>
        ) : (
          <Text size="sm" c="dimmed">{t("processing.idle")}</Text>
        )}
        {((proc?.pending_tasks as string[]) ?? []).length > 0 && (
          <Box mt="sm">
            <Text size="xs" fw={500} c="dimmed" mb={4}>{t("processing.waiting")}</Text>
            <Stack gap={2}>
              {((proc?.pending_tasks as string[]) ?? []).map((label, i) => (
                <Text key={i} size="sm" px="xs" py={2} style={{ borderRadius: "var(--mantine-radius-sm)", background: i % 2 === 1 ? "var(--mantine-color-default-hover)" : "transparent" }}>
                  {label}
                </Text>
              ))}
            </Stack>
          </Box>
        )}
      </Paper>

      {/* Vector Store Indexing */}
      <Paper withBorder p="md" radius="md">
        <Text fw={600} size="sm" mb="sm">{t("processing.vectorStore")}</Text>
        {proc?.embedding_active ? (
          <Stack gap="xs">
            <Group justify="space-between">
              <Text size="sm">{t("processing.indexingDocs")}</Text>
              <Text size="sm" fw={600}>{embeddingDone} / {embeddingTotal}</Text>
            </Group>
            <Progress value={embeddingPct} color="teal" animated />
          </Stack>
        ) : (
          <Text size="sm" c="dimmed">
            {d?.embedded_chunks
              ? t("processing.chunksIndexed", { chunks: String(d.embedded_chunks), docs: String(d.total_documents) })
              : t("processing.noDocsYet")}
          </Text>
        )}
      </Paper>

      <FailedAnalyses
        canAnalyze={canAnalyze}
        paperlessUrl={(d?.paperless_public_url || d?.paperless_url || "").replace(/\/$/, "")}
      />

      {/* Document Tracking */}
      <Paper withBorder p="md" radius="md">
        <Text fw={600} size="sm" mb="sm">{t("processing.tracking")}</Text>
        {tr && (
          <Stack gap="md">
            <Group gap="xl">
              <Group gap="xs">
                <Text size="sm" c="dimmed">{t("processing.trackedLabel")}</Text>
                <Text size="sm" fw={600}>{tr.tracked_documents}</Text>
              </Group>
              <Group gap="xs">
                <Text size="sm" c="dimmed">{t("common.approved")}</Text>
                <Text size="sm" fw={600} c="teal">{tr.suggestions_approved}</Text>
              </Group>
              <Group gap="xs">
                <Text size="sm" c="dimmed">{t("common.rejected")}</Text>
                <Text size="sm" fw={600} c="red">{tr.suggestions_rejected}</Text>
              </Group>
              <Group gap="xs">
                <Text size="sm" c="dimmed">{t("common.pending")}</Text>
                <Text size="sm" fw={600}>{tr.suggestions_pending}</Text>
              </Group>
            </Group>
            {Object.keys(tr.field_acceptance).length > 0 && (
              <Box>
                <Text size="sm" fw={500}>{t("processing.acceptedUnchanged")}</Text>
                <Text size="xs" c="dimmed" mb={4}>{t("processing.acceptedUnchangedHint")}</Text>
                <Group gap="xl">
                  {fieldLabels.map(([field, label]) => {
                    const stat = tr.field_acceptance[field];
                    return stat && (
                      <Group gap="xs" key={field}>
                        <Text size="sm" c="dimmed">{label}</Text>
                        <Text size="sm" fw={600}>{Math.round(stat.rate * 100)}%</Text>
                        <Text size="xs" c="dimmed">({stat.unchanged}/{stat.reviewed})</Text>
                      </Group>
                    );
                  })}
                </Group>
              </Box>
            )}
            <Text size="xs" c="dimmed">{t("processing.trackingHint")}</Text>
          </Stack>
        )}
      </Paper>

      <style>{`@keyframes pulse { 0%,100%{opacity:1} 50%{opacity:0.3} }`}</style>
    </Stack>
  );
}
