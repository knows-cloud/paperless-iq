import { Alert, Anchor, Button, Group, Paper, Table, Text } from "@mantine/core";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { api } from "../api";

interface Props {
  canAnalyze: boolean;
  paperlessUrl: string;
}

/** Documents whose analysis failed; renders nothing while there are none. */
export function FailedAnalyses({ canAnalyze, paperlessUrl }: Props) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const queryKey = ["analysisFailures"];
  const failures = useQuery({ queryKey, queryFn: api.getAnalysisFailures, refetchInterval: 10000, retry: false });
  const retry = useMutation({
    mutationFn: api.retryAnalysisFailures,
    onSuccess: () => queryClient.invalidateQueries({ queryKey }),
  });
  const data = failures.data;
  if (!data || (data.retrying === 0 && data.failed_total === 0)) return null;

  return (
    <Paper withBorder p="md" radius="md">
      <Group justify="space-between" mb="sm">
        <Text fw={600} size="sm">{t("processing.failures.title")}</Text>
        {canAnalyze && data.failed_total > 0 && (
          <Button size="xs" variant="light" loading={retry.isPending} onClick={() => retry.mutate([])}>
            {t("processing.failures.retryAll")}
          </Button>
        )}
      </Group>
      {data.retrying > 0 && (
        <Text size="sm" c="dimmed" mb="xs">
          {t("processing.failures.retrying", { count: String(data.retrying) })}
        </Text>
      )}
      {retry.data && (
        <Text size="sm" mb="xs">{t("processing.failures.started", { count: String(retry.data.started) })}</Text>
      )}
      {retry.error && <Alert color="red" mb="xs">{retry.error.message}</Alert>}
      {data.failed.length > 0 && (
        <Table.ScrollContainer minWidth={600}>
          <Table>
            <Table.Thead>
              <Table.Tr>
                <Table.Th>{t("processing.failures.document")}</Table.Th>
                <Table.Th>{t("processing.failures.error")}</Table.Th>
                <Table.Th>{t("processing.failures.attempts")}</Table.Th>
                <Table.Th>{t("processing.failures.lastAttempt")}</Table.Th>
                {canAnalyze && <Table.Th />}
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {data.failed.map(doc => {
                const name = doc.title ?? `#${doc.document_id}`;
                return (
                  <Table.Tr key={doc.document_id}>
                    <Table.Td>
                      {paperlessUrl ? (
                        <Anchor size="sm" href={`${paperlessUrl}/documents/${doc.document_id}/details`} target="_blank" rel="noopener noreferrer">
                          {name}
                        </Anchor>
                      ) : name}
                    </Table.Td>
                    <Table.Td style={{ wordBreak: "break-word" }}>{doc.error}</Table.Td>
                    <Table.Td>{doc.attempts}</Table.Td>
                    <Table.Td>{doc.last_attempt_at && new Date(doc.last_attempt_at).toLocaleString()}</Table.Td>
                    {canAnalyze && (
                      <Table.Td>
                        <Button size="xs" variant="default" disabled={retry.isPending} onClick={() => retry.mutate([doc.document_id])}>
                          {t("processing.failures.retry")}
                        </Button>
                      </Table.Td>
                    )}
                  </Table.Tr>
                );
              })}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      )}
      {data.failed_total > data.failed.length && (
        <Text size="xs" c="dimmed" mt="xs">
          {t("processing.failures.shown", { shown: String(data.failed.length), total: String(data.failed_total) })}
        </Text>
      )}
    </Paper>
  );
}
