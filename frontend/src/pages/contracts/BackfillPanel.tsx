import { useEffect, useRef } from "react";
import { Alert, Button, Group, Modal, Paper, Progress, Stack, Text } from "@mantine/core";
import { useDisclosure } from "@mantine/hooks";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { api } from "../../api";

const KEY = ["contract-backfill"];

export function BackfillPanel({ canApprove }: { canApprove: boolean }) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const [confirming, { open, close }] = useDisclosure();
  const status = useQuery({
    queryKey: KEY,
    queryFn: api.getContractBackfill,
    refetchInterval: query => (query.state.data?.state === "running" ? 2000 : false),
  });
  const change = useMutation({
    mutationFn: (action: "start" | "cancel") =>
      action === "start" ? api.startContractBackfill() : api.cancelContractBackfill(),
    onSuccess: data => queryClient.setQueryData(KEY, data),
    onSettled: () => queryClient.invalidateQueries({ queryKey: KEY }),
  });

  const data = status.data;
  const running = data?.state === "running";
  // A run creates its proposals at the end.
  const wasRunning = useRef(false);
  useEffect(() => {
    if (wasRunning.current && !running) queryClient.invalidateQueries({ queryKey: ["contract-proposals"] });
    wasRunning.current = running;
  }, [running, queryClient]);

  const error = change.error ?? status.error;

  return (
    <Paper withBorder p="md" radius="md">
      <Stack gap="xs">
        <Text fw={600}>{t("contracts.backfill.title")}</Text>
        <Text size="sm" c="dimmed">{t("contracts.backfill.description")}</Text>
        {error && <Alert color="red" variant="light">{error.message}</Alert>}
        {status.isLoading && <Text size="sm">{t("common.loading")}</Text>}
        {data && !running && <Text size="sm">{t("contracts.backfill.pending", { count: data.pending })}</Text>}
        {data && data.state !== "idle" && (
          <Text size="sm">
            {t(`contracts.backfill.state.${data.state}`)}
            {" · "}
            {t("contracts.backfill.progress", { done: data.done, total: data.total, failed: data.failed })}
          </Text>
        )}
        {running && <Progress value={data.total ? (100 * (data.done + data.failed)) / data.total : 0} animated />}
        {data && !running && data.without_term > 0 && (
          <Text size="xs" c="dimmed">{t("contracts.backfill.withoutTerm", { count: data.without_term })}</Text>
        )}
        {canApprove && data && (
          <Group>
            {running ? (
              <Button variant="default" loading={change.isPending} onClick={() => change.mutate("cancel")}>
                {t("contracts.backfill.cancel")}
              </Button>
            ) : (
              <Button loading={change.isPending} onClick={open}>{t("contracts.backfill.start")}</Button>
            )}
          </Group>
        )}
      </Stack>
      <Modal opened={confirming} onClose={close} title={t("contracts.backfill.start")}>
        <Stack gap="sm">
          <Text size="sm">{t("contracts.backfill.confirm", { count: data?.pending ?? 0 })}</Text>
          <Group justify="flex-end">
            <Button variant="default" onClick={close}>{t("common.cancel")}</Button>
            <Button onClick={() => { close(); change.mutate("start"); }}>{t("contracts.backfill.confirmBtn")}</Button>
          </Group>
        </Stack>
      </Modal>
    </Paper>
  );
}
