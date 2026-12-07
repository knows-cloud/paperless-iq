import { useState } from "react";
import { Title, Stack, Tabs, Paper, Text, Group, Badge, Loader, Alert, Anchor } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { api } from "../api";
import { OrdersTab } from "./firefly/OrdersTab";
import { ProposalsTab } from "./firefly/ProposalsTab";
import { RulesTab } from "./firefly/RulesTab";

type FireflyTab = "orders" | "proposals" | "rules" | "mapping" | "review" | "status";

function ComingSoon({ title, body }: { title: string; body: string }) {
  return (
    <Paper withBorder p="md" radius="md">
      <Text fw={600} mb="xs">{title}</Text>
      <Text size="sm" c="dimmed">{body}</Text>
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
          <Tabs.Tab value="status">{t("firefly.tabs.status")}</Tabs.Tab>
        </Tabs.List>
        <Tabs.Panel value="orders" keepMounted={false}>
          <OrdersTab onOpenProposals={() => setTab("proposals")} />
        </Tabs.Panel>
        <Tabs.Panel value="proposals" keepMounted={false}>
          <ProposalsTab onOpenRules={() => setTab("rules")} />
        </Tabs.Panel>
        <Tabs.Panel value="rules" keepMounted={false}>
          <RulesTab />
        </Tabs.Panel>
        <Tabs.Panel value="mapping" keepMounted={false}>
          <ComingSoon title={t("firefly.tabs.mapping")} body={t("firefly.mapping.placeholder")} />
        </Tabs.Panel>
        <Tabs.Panel value="review" keepMounted={false}>
          <ComingSoon title={t("firefly.tabs.review")} body={t("firefly.review.placeholder")} />
        </Tabs.Panel>
        <Tabs.Panel value="status" keepMounted={false}>
          <StatusPanel />
        </Tabs.Panel>
      </Tabs>
    </Stack>
  );
}
