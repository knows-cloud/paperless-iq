import { TextInput, PasswordInput, Switch, Button, Paper, Text, Stack, Group, Badge, Divider, Alert } from "@mantine/core";
import { useTranslation } from "react-i18next";
import { type FireflyTestResult } from "../../api";
import { InfoLabel } from "../../components/InfoLabel";

export interface FireflyFormState {
  enabled: boolean;
  url: string;
  token: string; // only a newly typed token; empty = keep the stored one
  timezone: string;
  tagPrefix: string;
  orderRegex: string;
  rematchCron: string;
  llmFallback: boolean;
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
        </Stack>
      </Paper>
    </Stack>
  );
}
