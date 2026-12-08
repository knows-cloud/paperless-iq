import { TextInput, PasswordInput, Switch, Button, Paper, Text, Stack, Group, Badge, Divider, Alert, SegmentedControl, NumberInput, MultiSelect } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { api, type FireflyTestResult } from "../../api";
import { InfoLabel } from "../../components/InfoLabel";
import { FireflyDataExchange } from "../firefly/DataExchange";

export interface FireflyFormState {
  enabled: boolean;
  url: string;
  token: string; // only a newly typed token; empty = keep the stored one
  timezone: string;
  tagPrefix: string;
  orderRegex: string;
  rematchCron: string;
  automationCron: string;
  automationDays: number;
  rerunMode: string;
  rerunGroups: string[];
  autoMerge: boolean;
  llmFallback: boolean;
  counterpartyGroup: string;
  statusUrl: string;
  statusSource: string;
  statusPrefix: string;
}

interface Props {
  value: FireflyFormState;
  onChange: (patch: Partial<FireflyFormState>) => void;
  tokenStored: boolean;
  testResult: FireflyTestResult | null;
  testing: boolean;
  onTest: () => void;
}

export function FireflyTab({ value, onChange, tokenStored, testResult, testing, onTest }: Props) {
  const { t } = useTranslation();
  const groupsQ = useQuery({ queryKey: ["ff-rule-groups"], queryFn: api.getFireflyRuleGroups, enabled: value.enabled, retry: false });
  const ruleGroups = groupsQ.data ?? [];
  return (
    <Stack gap="md">
      <Paper withBorder p="md" radius="md">
        <Text fw={600} mb="xs">{t("firefly.settings.title")}</Text>
        <Text size="sm" c="dimmed" mb="md">{t("firefly.settings.description")}</Text>
        <Stack gap="md">
          <Switch
            label={<InfoLabel label={t("firefly.settings.enabled.label")} tip={t("firefly.settings.enabled.tip")} />}
            checked={value.enabled}
            onChange={e => onChange({ enabled: e.currentTarget.checked })}
          />
          <TextInput
            label={t("firefly.settings.url.label")}
            description={t("firefly.settings.url.description")}
            type="url"
            value={value.url}
            onChange={e => onChange({ url: e.target.value })}
            placeholder="http://firefly:8080"
          />
          <PasswordInput
            label={
              <span>
                {t("firefly.settings.token.label")}{" "}
                {tokenStored && (
                  <Badge size="xs" color="teal" variant="light" ml={6}>{t("common.credential.stored")}</Badge>
                )}
              </span>
            }
            description={t("firefly.settings.token.description")}
            value={value.token}
            onChange={e => onChange({ token: e.target.value })}
            placeholder={tokenStored ? t("common.credential.keepExisting") : ""}
            autoComplete="off"
          />
          <Alert color="yellow" variant="light">{t("firefly.settings.token.writeWarning")}</Alert>
          <Group align="center" gap="md">
            <Button variant="default" onClick={onTest} loading={testing}>
              {t("connection.testBtn")}
            </Button>
            {testResult && (
              <Text size="sm" c={testResult.status === "ok" ? "teal" : "red"}>
                {testResult.status === "ok"
                  ? t("firefly.settings.testOk", { version: testResult.version || "?" })
                  : `✗ ${testResult.detail ?? t("connection.unknownError")}`}
              </Text>
            )}
          </Group>

          <Divider label={t("firefly.settings.matching.divider")} labelPosition="left" />

          <TextInput
            label={<InfoLabel label={t("firefly.settings.timezone.label")} tip={t("firefly.settings.timezone.tip")} />}
            value={value.timezone}
            onChange={e => onChange({ timezone: e.target.value })}
            placeholder="Europe/Berlin"
          />
          <TextInput
            label={<InfoLabel label={t("firefly.settings.orderRegex.label")} tip={t("firefly.settings.orderRegex.tip")} />}
            value={value.orderRegex}
            onChange={e => onChange({ orderRegex: e.target.value })}
            styles={{ input: { fontFamily: "monospace" } }}
          />
          <TextInput
            label={<InfoLabel label={t("firefly.settings.tagPrefix.label")} tip={t("firefly.settings.tagPrefix.tip")} />}
            value={value.tagPrefix}
            onChange={e => onChange({ tagPrefix: e.target.value })}
            placeholder="piq"
          />
          <TextInput
            label={<InfoLabel label={t("firefly.settings.rematchCron.label")} tip={t("firefly.settings.rematchCron.tip")} />}
            value={value.rematchCron}
            onChange={e => onChange({ rematchCron: e.target.value })}
            placeholder="0 6 * * *"
          />
          <Switch
            label={t("firefly.settings.llmFallback.label")}
            description={t("firefly.settings.llmFallback.tip")}
            checked={value.llmFallback}
            onChange={e => onChange({ llmFallback: e.currentTarget.checked })}
          />

          <Divider label={t("firefly.settings.counterparties.divider")} labelPosition="left" />

          <Divider label={t("firefly.settings.automation.divider")} labelPosition="left" />
          <TextInput
            label={<InfoLabel label={t("firefly.settings.automationCron.label")} tip={t("firefly.settings.automationCron.tip")} />}
            value={value.automationCron}
            onChange={e => onChange({ automationCron: e.target.value })}
            placeholder="30 7 * * *"
          />
          <NumberInput
            label={<InfoLabel label={t("firefly.settings.automationDays.label")} tip={t("firefly.settings.automationDays.tip")} />}
            min={1} max={400} value={value.automationDays}
            onChange={v => onChange({ automationDays: Number(v) || 14 })}
          />
          <div>
            <InfoLabel label={t("firefly.settings.rerunGroups.label")} tip={t("firefly.settings.rerunGroups.tip")} />
            <SegmentedControl size="xs" mt={4} value={value.rerunMode} onChange={v => onChange({ rerunMode: v })} data={[
              { value: "auto", label: t("firefly.settings.rerunMode.auto") },
              { value: "selected", label: t("firefly.settings.rerunMode.selected") },
              { value: "off", label: t("firefly.settings.rerunMode.off") },
            ]} />
            <Text size="xs" c="dimmed" mt={4}>{t(`firefly.settings.rerunMode.${value.rerunMode}Hint`)}</Text>
          </div>
          {value.rerunMode === "selected" && (
            <MultiSelect
              data={[...new Set([...ruleGroups, ...value.rerunGroups])]} value={value.rerunGroups} searchable clearable
              onChange={v => onChange({ rerunGroups: v })}
              nothingFoundMessage={value.enabled ? undefined : t("firefly.settings.rerunGroups.enableFirst")}
            />
          )}
          <Switch
            label={t("firefly.settings.autoMerge.label")}
            description={t("firefly.settings.autoMerge.tip")}
            checked={value.autoMerge}
            onChange={e => onChange({ autoMerge: e.currentTarget.checked })}
          />

          <TextInput
            label={<InfoLabel label={t("firefly.settings.counterpartyGroup.label")} tip={t("firefly.settings.counterpartyGroup.tip")} />}
            value={value.counterpartyGroup}
            onChange={e => onChange({ counterpartyGroup: e.target.value })}
            placeholder="PIQ – counterparty categories"
          />
          <Stack gap={4}>
            <Text size="sm" fw={500}>{t("firefly.settings.statusSource.label")}</Text>
            <SegmentedControl size="xs" value={value.statusSource} onChange={v => onChange({ statusSource: v })} data={[
              { value: "prometheus", label: "Prometheus" },
              { value: "json", label: t("firefly.settings.statusSource.json") },
            ]} />
          </Stack>
          <TextInput
            label={<InfoLabel label={t("firefly.settings.statusUrl.label")} tip={t(value.statusSource === "prometheus" ? "firefly.settings.statusUrl.tipPrometheus" : "firefly.settings.statusUrl.tip")} />}
            type="url"
            value={value.statusUrl}
            onChange={e => onChange({ statusUrl: e.target.value })}
            placeholder={value.statusSource === "prometheus" ? "http://prometheus:9090" : "https://firefly.example/status/importer.json"}
          />
          {value.statusSource === "prometheus" && (
            <TextInput
              label={<InfoLabel label={t("firefly.settings.statusPrefix.label")} tip={t("firefly.settings.statusPrefix.tip")} />}
              value={value.statusPrefix}
              onChange={e => onChange({ statusPrefix: e.target.value })}
              placeholder="firefly_import_"
              styles={{ input: { fontFamily: "monospace" } }}
            />
          )}
        </Stack>
      </Paper>
      {value.enabled && (
        <Paper withBorder p="md" radius="md">
          <Text fw={600} mb="xs">{t("firefly.exchange.title")}</Text>
          <FireflyDataExchange />
        </Paper>
      )}
    </Stack>
  );
}
