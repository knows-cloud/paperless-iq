import { Alert, Badge, Button, Group, Loader, MultiSelect, Paper, Stack, Switch, Text } from "@mantine/core";
import { useTranslation } from "react-i18next";
import type { ContractFieldSetup } from "../../api";
import { InfoLabel } from "../../components/InfoLabel";
import type { ContractsSetup } from "./useContractsSetup";

export interface ContractsFormState {
  enabled: boolean;
  documentTypeIds: number[];
}

interface Props {
  value: ContractsFormState;
  onChange: (value: ContractsFormState) => void;
  setup: ContractsSetup;
}

const STATE_COLORS: Record<ContractFieldSetup["state"], string> = {
  ok: "teal",
  missing: "yellow",
  wrong_type: "red",
  missing_options: "red",
};

export function ContractsTab({ value, onChange, setup }: Props) {
  const { t } = useTranslation();
  const { documentTypes, status } = setup;
  const options = documentTypes.map(type => ({ value: String(type.id), label: type.name }));
  // Keep a selected type visible if Paperless no longer lists it.
  for (const id of value.documentTypeIds) {
    if (!documentTypes.some(type => type.id === id)) options.push({ value: String(id), label: `#${id}` });
  }
  const somethingMissing = status && (!status.tag_exists || status.fields.some(f => f.state === "missing"));

  return (
    <Stack gap="md">
      <Paper withBorder p="md" radius="md">
        <Text fw={600} mb="xs">{t("contracts.settings.title")}</Text>
        <Text size="sm" c="dimmed" mb="md">{t("contracts.settings.description")}</Text>
        <Stack gap="md">
          <Switch
            label={<InfoLabel label={t("contracts.settings.enabled.label")} tip={t("contracts.settings.enabled.tip")} />}
            checked={value.enabled}
            onChange={e => onChange({ ...value, enabled: e.currentTarget.checked })}
          />
          <MultiSelect
            label={t("contracts.settings.documentTypes.label")}
            description={t("contracts.settings.documentTypes.description")}
            data={options}
            value={value.documentTypeIds.map(String)}
            onChange={ids => onChange({ ...value, documentTypeIds: ids.map(Number) })}
            error={setup.documentTypesFailed ? t("contracts.settings.documentTypes.loadFailed") : undefined}
            searchable
            clearable
          />
        </Stack>
      </Paper>

      <Paper withBorder p="md" radius="md">
        <Text fw={600} mb="xs">{t("contracts.setup.title")}</Text>
        <Text size="sm" c="dimmed" mb="md">{t("contracts.setup.description")}</Text>
        <Stack gap="xs">
          {setup.error && <Alert color="red" variant="light">{setup.error}</Alert>}
          {!status && !setup.error && <Loader size="sm" />}
          {status?.fields.map(field => (
            <div key={field.name}>
              <Group gap="sm">
                <Text size="sm">{field.name}</Text>
                <Badge variant="light" color={STATE_COLORS[field.state]}>{t(`contracts.setup.state.${field.state}`)}</Badge>
              </Group>
              {field.state === "wrong_type" && (
                <Text size="xs" c="dimmed">
                  {t("contracts.setup.wrongTypeHint", { types: field.expected_types.join(" / ") })}
                </Text>
              )}
              {field.state === "missing_options" && (
                <Text size="xs" c="dimmed">
                  {t("contracts.setup.missingOptionsHint", { options: field.missing_options.join(", ") })}
                </Text>
              )}
            </div>
          ))}
          {status && (
            <Group gap="sm">
              <Text size="sm">{t("contracts.setup.tag", { name: status.tag_name })}</Text>
              <Badge variant="light" color={status.tag_exists ? "teal" : "yellow"}>
                {t(`contracts.setup.state.${status.tag_exists ? "ok" : "missing"}`)}
              </Badge>
            </Group>
          )}
          {status && (
            <Group>
              <Button variant="default" disabled={!somethingMissing} loading={setup.creating} onClick={setup.create}>
                {t("contracts.setup.createBtn")}
              </Button>
            </Group>
          )}
        </Stack>
      </Paper>
    </Stack>
  );
}
