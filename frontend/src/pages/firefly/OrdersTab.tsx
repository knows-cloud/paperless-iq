import { useState } from "react";
import {
  Stack, Paper, Text, Group, Select, Button, TextInput, FileInput, Table, Badge, Alert,
  ActionIcon, Tooltip, Loader, SimpleGrid, Anchor,
} from "@mantine/core";
import { IconTrash, IconUpload } from "@tabler/icons-react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { api, type FireflyUpload } from "../../api";

const MAX_BYTES = 5 * 1024 * 1024;

function fmtMoney(v: string, lang: string): string {
  const n = Number(v);
  return Number.isFinite(n) ? n.toLocaleString(lang, { style: "currency", currency: "EUR" }) : v;
}

export function OrdersTab({ onOpenProposals }: { onOpenProposals?: () => void }) {
  const { t, i18n } = useTranslation();
  const qc = useQueryClient();
  const profiles = useQuery({ queryKey: ["ff-profiles"], queryFn: api.getFireflyProfiles });
  const parsers = useQuery({ queryKey: ["ff-parsers"], queryFn: api.getFireflyParsers });
  const uploads = useQuery({ queryKey: ["ff-uploads"], queryFn: api.getFireflyUploads });
  const summary = useQuery({ queryKey: ["ff-summary"], queryFn: api.getFireflyOrderSummary });

  const [profileId, setProfileId] = useState<string | null>(null);
  const [newName, setNewName] = useState("");
  const [newParser, setNewParser] = useState<string | null>("azad_items_csv");
  const [files, setFiles] = useState<File[]>([]);
  const [results, setResults] = useState<Array<{ file: string; ok: boolean; data?: FireflyUpload; error?: string }>>([]);
  const [uploading, setUploading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [matchStarted, setMatchStarted] = useState(false);

  const refresh = () => {
    for (const k of ["ff-profiles", "ff-uploads", "ff-summary"]) qc.invalidateQueries({ queryKey: [k] });
  };

  const createProfile = useMutation({
    mutationFn: () => api.createFireflyProfile(newName.trim(), newParser ?? "azad_items_csv"),
    onSuccess: p => { setNewName(""); setProfileId(String(p.id)); setError(null); refresh(); },
    onError: (e: Error) => setError(e.message),
  });

  const deleteUpload = useMutation({
    mutationFn: (id: number) => api.deleteFireflyUpload(id),
    onSuccess: refresh,
    onError: (e: Error) => setError(e.message),
  });

  async function handleUpload() {
    if (!profileId || files.length === 0) return;
    setUploading(true);
    setResults([]);
    setError(null);
    const out: typeof results = [];
    for (const f of files) {
      if (f.size > MAX_BYTES) {
        out.push({ file: f.name, ok: false, error: t("firefly.orders.tooLarge") });
        continue;
      }
      try {
        const data = await api.uploadFireflyOrders(Number(profileId), f.name, await f.text());
        out.push({ file: f.name, ok: true, data });
      } catch (e: unknown) {
        out.push({ file: f.name, ok: false, error: (e as Error).message });
      }
    }
    setResults(out);
    setFiles([]);
    setUploading(false);
    refresh();
    // New items → match right away so the proposals are ready to review.
    setMatchStarted(false);
    if (out.some(r => r.ok && (r.data?.items_new ?? 0) > 0)) {
      try {
        qc.setQueryData(["ff-match"], await api.startFireflyMatch());
        setMatchStarted(true);
      } catch {
        // another job is running — the user can start matching later
      }
    }
  }

  const profileList = profiles.data ?? [];
  const profileName = (id: number) => profileList.find(p => p.id === id)?.name ?? `#${id}`;
  const s = summary.data;

  return (
    <Stack gap="md">
      {error && <Alert color="red" variant="light" withCloseButton onClose={() => setError(null)}>{error}</Alert>}

      <SimpleGrid cols={{ base: 1, md: 2 }} spacing="md">
        <Paper withBorder p="md" radius="md">
          <Text fw={600} mb="xs">{t("firefly.orders.uploadTitle")}</Text>
          <Text size="sm" c="dimmed" mb="md">{t("firefly.orders.uploadHint")}</Text>
          <Stack gap="sm">
            <Select
              label={t("firefly.orders.profile")}
              placeholder={t("firefly.orders.profilePlaceholder")}
              data={profileList.map(p => ({ value: String(p.id), label: p.name }))}
              value={profileId}
              onChange={setProfileId}
              nothingFoundMessage={t("firefly.orders.noProfiles")}
            />
            <FileInput
              label={t("firefly.orders.files")}
              placeholder={t("firefly.orders.filesPlaceholder")}
              accept=".csv,text/csv"
              multiple
              clearable
              value={files}
              onChange={v => setFiles(v ?? [])}
            />
            <Group>
              <Button
                leftSection={<IconUpload size={16} />}
                onClick={handleUpload}
                loading={uploading}
                disabled={!profileId || files.length === 0}
              >
                {t("firefly.orders.uploadBtn")}
              </Button>
            </Group>
            {matchStarted && (
              <Alert color="blue" variant="light" p="xs">
                <Text size="sm">
                  {t("firefly.orders.matchStarted")}{" "}
                  {onOpenProposals && <Anchor size="sm" component="button" onClick={onOpenProposals}>{t("firefly.orders.toProposals")}</Anchor>}
                </Text>
              </Alert>
            )}
            {results.map(r => (
              <Alert key={r.file} color={r.ok ? (r.data?.already_uploaded ? "gray" : "teal") : "red"} variant="light" p="xs">
                <Text size="sm" fw={500}>{r.file}</Text>
                <Text size="sm">
                  {!r.ok ? r.error
                    : r.data?.already_uploaded ? t("firefly.orders.alreadyUploaded")
                    : t("firefly.orders.resultLine", {
                        orders: r.data?.orders ?? 0, newItems: r.data?.items_new ?? 0,
                        dup: r.data?.items_duplicate ?? 0, skipped: r.data?.rows_skipped ?? 0,
                        from: r.data?.date_from ?? "?", to: r.data?.date_to ?? "?",
                      })}
                </Text>
                {r.ok && (r.data?.skipped?.length ?? 0) > 0 && (
                  <Text size="xs" c="dimmed">
                    {r.data!.skipped!.slice(0, 5).map(x => `${t("firefly.orders.line")} ${x.line}: ${x.reason}`).join(" · ")}
                  </Text>
                )}
              </Alert>
            ))}
          </Stack>
        </Paper>

        <Paper withBorder p="md" radius="md">
          <Text fw={600} mb="xs">{t("firefly.orders.profilesTitle")}</Text>
          <Text size="sm" c="dimmed" mb="md">{t("firefly.orders.profilesHint")}</Text>
          <Stack gap="sm">
            {profileList.map(p => (
              <Group key={p.id} justify="space-between">
                <Text size="sm">{p.name}</Text>
                <Badge variant="light">{t("firefly.orders.profileCounts", { orders: p.orders, items: p.items })}</Badge>
              </Group>
            ))}
            <Group align="flex-end" gap="sm" wrap="wrap">
              <TextInput
                label={t("firefly.orders.newProfile")}
                placeholder={t("firefly.orders.newProfilePlaceholder")}
                value={newName}
                onChange={e => setNewName(e.target.value)}
                style={{ flex: 1, minWidth: 180 }}
              />
              <Select
                label={t("firefly.orders.format")}
                data={(parsers.data ?? []).map(p => ({ value: p.key, label: p.label }))}
                value={newParser}
                onChange={setNewParser}
                style={{ flex: 1, minWidth: 180 }}
              />
              <Button variant="default" onClick={() => createProfile.mutate()} loading={createProfile.isPending} disabled={!newName.trim()}>
                {t("firefly.orders.createProfile")}
              </Button>
            </Group>
          </Stack>
        </Paper>
      </SimpleGrid>

      <Paper withBorder p="md" radius="md">
        <Group justify="space-between" mb="sm">
          <Text fw={600}>{t("firefly.orders.summaryTitle")}</Text>
          {s && <Text size="sm" c="dimmed">{t("firefly.orders.summaryTotals", {
            orders: s.orders, items: s.items,
            pct: s.items ? Math.round((100 * s.items_with_shop_category) / s.items) : 0,
          })}</Text>}
        </Group>
        {summary.isLoading ? <Loader size="sm" /> : !s || s.months.length === 0 ? (
          <Text size="sm" c="dimmed">{t("firefly.orders.empty")}</Text>
        ) : (
          <Table.ScrollContainer minWidth={420}>
            <Table striped highlightOnHover>
              <Table.Thead>
                <Table.Tr>
                  <Table.Th>{t("firefly.orders.month")}</Table.Th>
                  <Table.Th>{t("firefly.orders.profile")}</Table.Th>
                  <Table.Th ta="right">{t("firefly.orders.ordersCol")}</Table.Th>
                  <Table.Th ta="right">{t("firefly.orders.itemsCol")}</Table.Th>
                  <Table.Th ta="right">{t("firefly.orders.totalCol")}</Table.Th>
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {s.months.map(m => (
                  <Table.Tr key={`${m.month}-${m.profile_id}`}>
                    <Table.Td>{m.month}</Table.Td>
                    <Table.Td>{profileName(m.profile_id)}</Table.Td>
                    <Table.Td ta="right">{m.orders}</Table.Td>
                    <Table.Td ta="right">{m.items}</Table.Td>
                    <Table.Td ta="right">{fmtMoney(m.total, i18n.language)}</Table.Td>
                  </Table.Tr>
                ))}
              </Table.Tbody>
            </Table>
          </Table.ScrollContainer>
        )}
      </Paper>

      <Paper withBorder p="md" radius="md">
        <Text fw={600} mb="sm">{t("firefly.orders.uploadsTitle")}</Text>
        {(uploads.data ?? []).length === 0 ? (
          <Text size="sm" c="dimmed">{t("firefly.orders.noUploads")}</Text>
        ) : (
          <Table.ScrollContainer minWidth={520}>
            <Table>
              <Table.Thead>
                <Table.Tr>
                  <Table.Th>{t("firefly.orders.file")}</Table.Th>
                  <Table.Th>{t("firefly.orders.profile")}</Table.Th>
                  <Table.Th>{t("firefly.orders.period")}</Table.Th>
                  <Table.Th ta="right">{t("firefly.orders.newCol")}</Table.Th>
                  <Table.Th />
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {(uploads.data ?? []).map(u => (
                  <Table.Tr key={u.id}>
                    <Table.Td>{u.filename || `#${u.id}`}</Table.Td>
                    <Table.Td>{profileName(u.profile_id)}</Table.Td>
                    <Table.Td>{u.date_from} – {u.date_to}</Table.Td>
                    <Table.Td ta="right">{u.items_new}</Table.Td>
                    <Table.Td>
                      <Tooltip label={t("firefly.orders.deleteUpload")}>
                        <ActionIcon
                          variant="subtle" color="red" aria-label={t("firefly.orders.deleteUpload")}
                          onClick={() => { if (window.confirm(t("firefly.orders.deleteConfirm"))) deleteUpload.mutate(u.id); }}
                        >
                          <IconTrash size={16} />
                        </ActionIcon>
                      </Tooltip>
                    </Table.Td>
                  </Table.Tr>
                ))}
              </Table.Tbody>
            </Table>
          </Table.ScrollContainer>
        )}
      </Paper>
    </Stack>
  );
}
