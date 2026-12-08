import { useEffect, useRef, useState } from "react";
import { Stack, Paper, Text, Group, Button, Alert, FileButton, Loader, List } from "@mantine/core";
import { IconUpload, IconDownload, IconGitMerge } from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { api, type FireflyCounterpartyImport, type FireflySpellingsImport } from "../../api";

function download(blob: Blob, name: string) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  a.click();
  URL.revokeObjectURL(url);
}

function ExportButton({ label, fetcher, filename, onError }: {
  label: string; fetcher: () => Promise<Blob>; filename: string; onError: (m: string) => void;
}) {
  const run = useMutation({ mutationFn: fetcher, onSuccess: b => download(b, filename), onError: (e: Error) => onError(e.message) });
  return (
    <Button size="xs" variant="default" leftSection={<IconDownload size={14} />} loading={run.isPending} onClick={() => run.mutate()}>
      {label}
    </Button>
  );
}

function RulesCsv({ onError }: { onError: (m: string) => void }) {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const [content, setContent] = useState<string | null>(null);
  const [result, setResult] = useState<FireflyCounterpartyImport | null>(null);
  const run = useMutation({
    mutationFn: ({ text, dryRun }: { text: string; dryRun: boolean }) => api.importFireflyCounterparties(text, dryRun),
    onSuccess: r => { setResult(r); if (r.applied) { setContent(null); qc.invalidateQueries({ queryKey: ["ff-counterparties"] }); } },
    onError: (e: Error) => onError(e.message),
  });
  const pick = (file: File | null) => {
    if (!file) return;
    file.text().then(text => { setContent(text); run.mutate({ text, dryRun: true }); });
  };
  return (
    <Paper withBorder p="md" radius="md">
      <Text fw={600} mb={4}>{t("firefly.counterparties.importTitle")}</Text>
      <Text size="sm" c="dimmed" mb="sm">{t("firefly.counterparties.importHint")}</Text>
      <Group gap="sm">
        <ExportButton label={t("firefly.exchange.export")} fetcher={api.exportFireflyRules}
          filename="firefly-counterparty-rules.csv" onError={onError} />
        <FileButton onChange={pick} accept=".csv,text/csv">
          {props => <Button {...props} size="xs" variant="light" leftSection={<IconUpload size={14} />} loading={run.isPending}>
            {t("firefly.exchange.import")}
          </Button>}
        </FileButton>
        {content && result && !result.applied && result.error_count === 0 && (
          <Button size="xs" color="orange" loading={run.isPending}
            onClick={() => { if (window.confirm(t("firefly.counterparties.importConfirm"))) run.mutate({ text: content, dryRun: false }); }}>
            {t("firefly.counterparties.importApply", { n: result.mapped })}
          </Button>
        )}
      </Group>
      {result && (
        <Stack gap={4} mt="sm">
          <Text size="sm">
            {t(result.applied ? "firefly.counterparties.importDone" : "firefly.counterparties.importSummary", {
              rows: result.rows, mapped: result.mapped, none: result.without_rule, rules: result.rules,
            })}
          </Text>
          {result.error_count > 0 && (
            <Alert color="red" variant="light" title={t("firefly.counterparties.importErrors", { n: result.error_count })}>
              {result.errors.map(e => <Text key={e} size="xs">{e}</Text>)}
            </Alert>
          )}
        </Stack>
      )}
    </Paper>
  );
}

function SpellingsCsv({ onError }: { onError: (m: string) => void }) {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const [content, setContent] = useState<string | null>(null);
  const [result, setResult] = useState<FireflySpellingsImport | null>(null);
  const run = useMutation({
    mutationFn: ({ text, dryRun }: { text: string; dryRun: boolean }) => api.importFireflySpellings(text, dryRun),
    onSuccess: r => { setResult(r); if (r.applied) { setContent(null); qc.invalidateQueries({ queryKey: ["ff-counterparties"] }); } },
    onError: (e: Error) => onError(e.message),
  });
  const pick = (file: File | null) => {
    if (!file) return;
    file.text().then(text => { setContent(text); run.mutate({ text, dryRun: true }); });
  };
  const job = useQuery({
    queryKey: ["ff-match"], queryFn: api.getFireflyMatch,
    refetchInterval: q => (q.state.data?.running ? 1500 : false),
  });
  const running = Boolean(job.data?.running);
  const merging = useRef(false);
  const mergeFirst = useMutation({
    mutationFn: () => api.mergeFireflyCounterparties(
      (result?.merge_first ?? []).map(m => [m.source_id, m.target_id] as [number, number])),
    onSuccess: () => { merging.current = true; qc.invalidateQueries({ queryKey: ["ff-match"] }); },
    onError: (e: Error) => onError(e.message),
  });
  useEffect(() => {
    // merge job finished → check the file again
    if (merging.current && !running && job.data?.job === "merge" && content) {
      merging.current = false;
      qc.invalidateQueries({ queryKey: ["ff-counterparties"] });
      run.mutate({ text: content, dryRun: true });
    }
  }, [running, job.data?.job, content, qc, run]);
  return (
    <Paper withBorder p="md" radius="md">
      <Text fw={600} mb={4}>{t("firefly.spellings.importTitle")}</Text>
      <Text size="sm" c="dimmed" mb="sm">{t("firefly.spellings.importHint")}</Text>
      <Group gap="sm">
        <ExportButton label={t("firefly.exchange.export")} fetcher={api.exportFireflySpellings}
          filename="firefly-counterparty-spellings.csv" onError={onError} />
        <FileButton onChange={pick} accept=".csv,text/csv">
          {props => <Button {...props} size="xs" variant="light" leftSection={<IconUpload size={14} />} loading={run.isPending}>
            {t("firefly.exchange.import")}
          </Button>}
        </FileButton>
        {content && result && !result.applied && result.error_count === 0 && result.merge_first.length === 0 && result.accounts > 0 && (
          <Button size="xs" color="orange" loading={run.isPending} onClick={() => run.mutate({ text: content, dryRun: false })}>
            {t("firefly.spellings.importApply", { n: result.accounts })}
          </Button>
        )}
      </Group>
      {result && (
        <Stack gap={4} mt="sm">
          <Text size="sm">
            {t(result.applied ? "firefly.spellings.importDone" : "firefly.spellings.importSummary", {
              rows: result.rows, accounts: result.accounts, aliases: result.aliases, patterns: result.patterns,
            })}
          </Text>
          {result.merge_first.length > 0 && (
            <Alert color="yellow" variant="light" title={t("firefly.spellings.mergeFirstTitle", { n: result.merge_first.length })}>
              <Text size="xs" mb="xs">{t("firefly.spellings.mergeFirstHint")}</Text>
              <List size="xs" mb="xs">
                {result.merge_first.slice(0, 15).map(m => (
                  <List.Item key={m.source_id}>{m.source_name} → {m.target_name}</List.Item>
                ))}
              </List>
              {running ? (
                <Group gap="xs"><Loader size="xs" /><Text size="xs">{t("firefly.job.running.merge")}</Text></Group>
              ) : (
                <Button size="xs" color="orange" leftSection={<IconGitMerge size={14} />} loading={mergeFirst.isPending}
                  onClick={() => {
                    if (window.confirm(t("firefly.spellings.mergeFirstConfirm", { n: result.merge_first.length }))) mergeFirst.mutate();
                  }}>
                  {t("firefly.spellings.mergeFirstButton", { n: result.merge_first.length })}
                </Button>
              )}
            </Alert>
          )}
          {result.error_count > 0 && (
            <Alert color="red" variant="light" title={t("firefly.counterparties.importErrors", { n: result.error_count })}>
              {result.errors.map(e => <Text key={e} size="xs">{e}</Text>)}
            </Alert>
          )}
        </Stack>
      )}
    </Paper>
  );
}

/** Settings → Firefly III: CSV export/import of counterparty rules and spellings. */
export function FireflyDataExchange() {
  const { t } = useTranslation();
  const [error, setError] = useState<string | null>(null);
  return (
    <Stack gap="md">
      <Text size="sm" c="dimmed">{t("firefly.exchange.hint")}</Text>
      {error && <Alert color="red" variant="light" withCloseButton onClose={() => setError(null)}>{error}</Alert>}
      <RulesCsv onError={setError} />
      <SpellingsCsv onError={setError} />
    </Stack>
  );
}
