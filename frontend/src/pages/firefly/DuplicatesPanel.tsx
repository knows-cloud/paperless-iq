import { useEffect, useRef, useState } from "react";
import { Paper, Stack, Text, Group, Button, Radio, Badge, Alert, Loader, Progress, Table, Autocomplete } from "@mantine/core";
import { IconGitMerge, IconSearch } from "@tabler/icons-react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { api, type FireflyBackfillOffer, type FireflyCounterpartyRef } from "../../api";
import { BackfillOffers } from "./BackfillOffers";
import { cleanestName, findByName, useCounterparties } from "./counterpartyNames";

interface MergeStats {
  merged: number;
  errors: Array<{ source: number; target: number; error: string }>;
  renamed?: Array<{ id: number; name: string }>;
  backfill?: FireflyBackfillOffer[];
}

function DuplicateGroup({ group, disabled, onMerge }: {
  group: FireflyCounterpartyRef[]; disabled: boolean;
  onMerge: (pairs: Array<[number, number]>, names: Record<number, string>) => void;
}) {
  const { t, i18n } = useTranslation();
  const counts = useQuery({
    queryKey: ["ff-count", group.map(a => a.id).join(",")],
    queryFn: () => Promise.all(group.map(a => api.countFireflyCounterparty(a.id))),
    staleTime: 60_000,
  });
  const n = (id: number) => counts.data?.find(c => c.id === id)?.transactions;
  // default target: the account with most bookings, else the one with spellings
  const best = [...group].sort((x, y) => (n(y.id) ?? 0) - (n(x.id) ?? 0) || y.aliases.length - x.aliases.length)[0];
  const [target, setTarget] = useState<string | null>(null);
  const [name, setName] = useState(() => cleanestName(group.map(a => a.name)));
  const accounts = useCounterparties();
  const type = group[0].type;
  const names = [...new Set(accounts.filter(a => a.type === type).map(a => a.name))];
  // a name that already belongs to an account decides the target; otherwise the chosen account is renamed
  const owner = findByName(accounts, type, name);
  const outside = owner && !group.some(a => a.id === owner.id) ? owner : undefined;
  const chosen = outside ? String(outside.id) : owner ? String(owner.id) : target ?? String(best.id);
  const targetName = outside?.name ?? group.find(a => String(a.id) === chosen)?.name ?? "";
  const others = group.filter(a => String(a.id) !== chosen);
  const rename = !owner && name.trim() && name.trim() !== targetName ? name.trim() : "";
  return (
    <Paper withBorder p="sm" radius="sm">
      <Autocomplete size="xs" mb="xs" w={340} label={t("firefly.duplicates.name")} value={name} data={names} limit={10}
        onChange={setName} description={outside ? t("firefly.duplicates.intoExisting", { target: outside.name }) : undefined} />
      <Text size="xs" c="dimmed" mb={4}>{t("firefly.duplicates.keep")}</Text>
      <Radio.Group value={chosen} onChange={v => { setTarget(v); }}>
        <Stack gap={4}>
          {group.map(a => (
            <Group key={a.id} gap="xs" wrap="nowrap">
              <Radio size="xs" value={String(a.id)} label={a.name} disabled={Boolean(owner)} />
              <Badge size="xs" variant="light" color={a.type === "expense" ? "orange" : "teal"}>
                {t(`firefly.counterparties.type.${a.type}`)}
              </Badge>
              <Text size="xs" c="dimmed">
                {counts.isLoading ? "…" : t("firefly.duplicates.bookings", { n: n(a.id) ?? "?" })}
                {a.last_activity ? ` · ${new Date(a.last_activity).toLocaleDateString(i18n.language)}` : ""}
              </Text>
            </Group>
          ))}
        </Stack>
      </Radio.Group>
      <Button mt="xs" size="xs" variant="light" leftSection={<IconGitMerge size={14} />} disabled={disabled}
        onClick={() => {
          const final = rename || targetName;
          if (window.confirm(t("firefly.duplicates.confirm", { n: others.length, target: final }))) {
            onMerge(others.map(a => [a.id, Number(chosen)] as [number, number]), rename ? { [Number(chosen)]: rename } : {});
          }
        }}>
        {t("firefly.duplicates.mergeInto", { target: rename || targetName })}
      </Button>
    </Paper>
  );
}

export function DuplicatesPanel() {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const [requested, setRequested] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const dups = useQuery({ queryKey: ["ff-duplicates"], queryFn: api.getFireflyDuplicates, enabled: requested });
  const job = useQuery({
    queryKey: ["ff-match"], queryFn: api.getFireflyMatch,
    refetchInterval: q => (q.state.data?.running ? 1500 : false),
  });
  const running = Boolean(job.data?.running);
  const lastMerge = job.data?.job === "merge" && !running ? (job.data.stats as unknown as MergeStats | null) : null;
  const afterJob = () => qc.invalidateQueries({ queryKey: ["ff-match"] });
  const wasRunning = useRef(false);
  useEffect(() => {
    if (wasRunning.current && !running) {
      qc.invalidateQueries({ queryKey: ["ff-duplicates"] });
      qc.invalidateQueries({ queryKey: ["ff-counterparties"] });
      qc.invalidateQueries({ queryKey: ["ff-count"] });
    }
    wasRunning.current = running;
  }, [running, qc]);
  const merge = useMutation({
    mutationFn: ({ pairs, names }: { pairs: Array<[number, number]>; names: Record<number, string> }) =>
      api.mergeFireflyCounterparties(pairs, names),
    onSuccess: afterJob, onError: (e: Error) => setError(e.message),
  });
  const auto = useMutation({
    mutationFn: api.autoMergeFirefly, onSuccess: afterJob, onError: (e: Error) => setError(e.message),
  });
  const progress = job.data?.progress;

  return (
    <Paper withBorder p="md" radius="md">
      <Group justify="space-between" mb={4}>
        <Text fw={600}>{t("firefly.duplicates.title")}</Text>
        <Button size="xs" variant="light" leftSection={<IconSearch size={14} />} loading={dups.isFetching}
          onClick={() => { setRequested(true); if (requested) dups.refetch(); }}>
          {t(requested ? "firefly.duplicates.recheck" : "firefly.duplicates.check")}
        </Button>
      </Group>
      <Text size="sm" c="dimmed" mb="sm">{t("firefly.duplicates.hint")}</Text>
      {error && <Alert color="red" variant="light" mb="sm" withCloseButton onClose={() => setError(null)}>{error}</Alert>}
      {running && job.data?.job === "merge" && (
        <Stack gap={4} mb="sm">
          <Group gap="xs"><Loader size="xs" /><Text size="sm">{t("firefly.job.running.merge")}</Text></Group>
          {progress && progress.total > 0 && <Progress value={(100 * progress.done) / progress.total} size="sm" />}
        </Stack>
      )}
      {lastMerge && (
        <Alert color={lastMerge.errors?.length ? "yellow" : "teal"} variant="light" mb="sm">
          {t("firefly.duplicates.done", { n: lastMerge.merged, failed: lastMerge.errors?.length ?? 0 })}
          {!!lastMerge.renamed?.length && <Text size="sm">{t("firefly.duplicates.renamed", { n: lastMerge.renamed.length })}</Text>}
          {(lastMerge.errors ?? []).map(e => <Text key={`${e.source}`} size="xs">#{e.source} → #{e.target}: {e.error}</Text>)}
          <BackfillOffers offers={lastMerge.backfill ?? []} onError={setError} />
        </Alert>
      )}
      {dups.error && <Alert color="red" variant="light">{(dups.error as Error).message}</Alert>}
      {dups.data && (
        <Stack gap="md">
          <div>
            <Group justify="space-between" mb="xs">
              <Text size="sm" fw={500}>{t("firefly.duplicates.patterns", { n: dups.data.pattern_matches.length })}</Text>
              {dups.data.pattern_matches.length > 0 && (
                <Button size="xs" leftSection={<IconGitMerge size={14} />} disabled={running} loading={auto.isPending}
                  onClick={() => { if (window.confirm(t("firefly.duplicates.autoConfirm", { n: dups.data!.pattern_matches.length }))) auto.mutate(); }}>
                  {t("firefly.duplicates.autoMerge")}
                </Button>
              )}
            </Group>
            {dups.data.pattern_matches.length === 0
              ? <Text size="xs" c="dimmed">{t("firefly.duplicates.patternsNone")}</Text>
              : (
                <Table verticalSpacing={2}>
                  <Table.Tbody>
                    {dups.data.pattern_matches.map(m => (
                      <Table.Tr key={m.account.id}>
                        <Table.Td><Text size="sm">{m.account.name}</Text></Table.Td>
                        <Table.Td><Text size="xs" c="dimmed">→</Text></Table.Td>
                        <Table.Td><Text size="sm" fw={500}>
                          {m.action === "rename" ? t("firefly.duplicates.renameTo", { name: m.target_name }) : m.target_name}
                        </Text></Table.Td>
                        <Table.Td><Text size="xs" c="dimmed" ff="monospace">{m.owner.patterns.join(", ")}</Text></Table.Td>
                      </Table.Tr>
                    ))}
                  </Table.Tbody>
                </Table>
              )}
          </div>
          <div>
            <Text size="sm" fw={500} mb="xs">{t("firefly.duplicates.similar", { n: dups.data.groups.length })}</Text>
            {dups.data.groups.length === 0
              ? <Text size="xs" c="dimmed">{t("firefly.duplicates.similarNone")}</Text>
              : (
                <Stack gap="xs">
                  {dups.data.groups.map(g => (
                    <DuplicateGroup key={g.map(a => a.id).join("-")} group={g} disabled={running}
                      onMerge={(pairs, names) => merge.mutate({ pairs, names })} />
                  ))}
                </Stack>
              )}
          </div>
        </Stack>
      )}
    </Paper>
  );
}
