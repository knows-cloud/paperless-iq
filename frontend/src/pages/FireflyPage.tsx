import { useState } from "react";
import { Title, Stack, Tabs, Paper, Text, Group, Badge, Loader, Alert, Anchor } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { api } from "../api";
import { OrdersTab } from "./firefly/OrdersTab";
import { ProposalsTab } from "./firefly/ProposalsTab";
import { RulesTab } from "./firefly/RulesTab";
import { CounterpartiesTab } from "./firefly/CounterpartiesTab";
import { ReviewTab } from "./firefly/ReviewTab";
import { AutomationTab } from "./firefly/AutomationTab";
import { PlanningTab } from "./firefly/PlanningTab";
import { ErrorBoundary } from "../components/ErrorBoundary";

type FireflyTab = "orders" | "proposals" | "rules" | "mapping" | "review" | "automation" | "planning" | "status";

function ImporterStatus() {
  const { t, i18n } = useTranslation();
  const st = useQuery({ queryKey: ["firefly-importer-status"], queryFn: api.getFireflyImporterStatus, retry: false });
  if (st.isLoading) return <Loader size="sm" />;
  if (st.error) return <Alert color="red" variant="light">{(st.error as Error).message}</Alert>;
  const d = st.data;
  if (!d) return null;
  const when = (v?: string | null) => (v ? new Date(v).toLocaleString(i18n.language) : "–");
  return (
    <Paper withBorder p="md" radius="md">
      <Text fw={600} mb="xs">{t("firefly.importer.title")}</Text>
      {!d.configured ? (
        <Text size="sm" c="dimmed">{t("firefly.importer.notConfigured")}</Text>
      ) : d.error ? (
        <Alert color="red" variant="light">{d.error}</Alert>
      ) : (
        <Stack gap={6}>
          {(d.warnings ?? []).map(w => (
            <Alert key={w} color={w === "stale" ? "yellow" : "red"} variant="light">
              {t(`firefly.importer.warn.${w}`, { days: d.consent_days_left ?? 0 })}
            </Alert>
          ))}
          <Group gap="sm">
            <Text size="sm" w={200} c="dimmed">{t("firefly.importer.lastRun")}</Text>
            <Text size="sm">{when(d.finished)}</Text>
            {d.ok === true && <Badge size="sm" color="teal" variant="light">{t("firefly.importer.ok")}</Badge>}
            {d.ok === false && <Badge size="sm" color="red" variant="light">{t("firefly.importer.failed")}</Badge>}
          </Group>
          {d.imported != null && (
            <Group gap="sm"><Text size="sm" w={200} c="dimmed">{t("firefly.importer.imported")}</Text><Text size="sm">{d.imported}</Text></Group>
          )}
          <Group gap="sm"><Text size="sm" w={200} c="dimmed">{t("firefly.importer.lastSuccess")}</Text><Text size="sm">{when(d.last_success)}</Text></Group>
          <Group gap="sm">
            <Text size="sm" w={200} c="dimmed">{t("firefly.importer.consent")}</Text>
            <Text size="sm">{when(d.consent_valid_until)}</Text>
            {d.consent_days_left != null && d.consent_days_left >= 0 && (
              <Text size="sm" c="dimmed">({t("firefly.importer.daysLeft", { n: d.consent_days_left })})</Text>
            )}
          </Group>
        </Stack>
      )}
    </Paper>
  );
}

function StatusPanel() {
  const { t } = useTranslation();
  const info = useQuery({ queryKey: ["firefly-info"], queryFn: api.getFireflyInfo, retry: false });
  if (info.isLoading) return <Loader size="sm" />;
  if (info.error) return <Alert color="red" variant="light">{(info.error as Error).message}</Alert>;
  const d = info.data;
  if (!d) return null;
  return (
    <Paper withBorder p="md" radius="md">
      <Stack gap="xs">
        <Group gap="sm">
          <Text fw={600}>{t("firefly.status.connection")}</Text>
          {d.connected
            ? <Badge color="teal" variant="light">{t("firefly.status.connected", { version: d.version || "?" })}</Badge>
            : <Badge color="red" variant="light">{t("firefly.status.notConnected")}</Badge>}
        </Group>
        {d.url && <Anchor href={d.url} target="_blank" rel="noopener noreferrer" size="sm">{d.url}</Anchor>}
        {!d.connected && d.detail && <Text size="sm" c="red">{d.detail}</Text>}
      </Stack>
    </Paper>
  );
}

export default function FireflyPage() {
  const { t } = useTranslation();
  const [tab, setTab] = useState<FireflyTab>("orders");
  return (
    <Stack gap="md">
      <Title order={2}>{t("nav.firefly")}</Title>
      <Tabs variant="pills" value={tab} onChange={v => setTab((v as FireflyTab) ?? "orders")}>
        <Tabs.List mb="md">
          <Tabs.Tab value="orders">{t("firefly.tabs.orders")}</Tabs.Tab>
          <Tabs.Tab value="proposals">{t("firefly.tabs.proposals")}</Tabs.Tab>
          <Tabs.Tab value="rules">{t("firefly.tabs.rules")}</Tabs.Tab>
          <Tabs.Tab value="mapping">{t("firefly.tabs.mapping")}</Tabs.Tab>
          <Tabs.Tab value="review">{t("firefly.tabs.review")}</Tabs.Tab>
          <Tabs.Tab value="automation">{t("firefly.tabs.automation")}</Tabs.Tab>
          <Tabs.Tab value="planning">{t("firefly.tabs.planning")}</Tabs.Tab>
          <Tabs.Tab value="status">{t("firefly.tabs.status")}</Tabs.Tab>
        </Tabs.List>
        <Tabs.Panel value="orders" keepMounted={false}>
          <ErrorBoundary>
            <OrdersTab onOpenProposals={() => setTab("proposals")} />
          </ErrorBoundary>
        </Tabs.Panel>
        <Tabs.Panel value="proposals" keepMounted={false}>
          <ErrorBoundary>
            <ProposalsTab onOpenRules={() => setTab("rules")} />
          </ErrorBoundary>
        </Tabs.Panel>
        <Tabs.Panel value="rules" keepMounted={false}>
          <ErrorBoundary>
            <RulesTab />
          </ErrorBoundary>
        </Tabs.Panel>
        <Tabs.Panel value="mapping" keepMounted={false}>
          <ErrorBoundary>
            <CounterpartiesTab />
          </ErrorBoundary>
        </Tabs.Panel>
        <Tabs.Panel value="review" keepMounted={false}>
          <ErrorBoundary>
            <ReviewTab />
          </ErrorBoundary>
        </Tabs.Panel>
        <Tabs.Panel value="automation" keepMounted={false}>
          <ErrorBoundary>
            <AutomationTab />
          </ErrorBoundary>
        </Tabs.Panel>
        <Tabs.Panel value="planning" keepMounted={false}>
          <ErrorBoundary>
            <PlanningTab />
          </ErrorBoundary>
        </Tabs.Panel>
        <Tabs.Panel value="status" keepMounted={false}>
          <ErrorBoundary>
            <Stack gap="md">
              <StatusPanel />
              <ImporterStatus />
            </Stack>
          </ErrorBoundary>
        </Tabs.Panel>
      </Tabs>
    </Stack>
  );
}
