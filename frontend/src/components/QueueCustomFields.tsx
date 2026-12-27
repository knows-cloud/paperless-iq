import type { ReactNode } from "react";
import { Box, Group, Text } from "@mantine/core";
import { useTranslation } from "react-i18next";
import type { PaperlessCustomField } from "../api";
import CfNameEditor from "../CfNameEditor";

interface Props {
  values: Record<string, unknown>;
  definitions: PaperlessCustomField[];
  /** Markers shown next to the section label. */
  mark: ReactNode;
  /** Markers shown next to one field. */
  fieldMark: (name: string) => ReactNode;
  onChange: (next: Record<string, unknown>) => void;
}

/** The custom fields of one suggestion on a queue card. */
export function QueueCustomFields({ values, definitions, mark, fieldMark, onChange }: Props) {
  const { t } = useTranslation();
  const entries = Object.entries(values ?? {});
  if (entries.length === 0) return null;
  return (
    <Box>
      <Text size="xs" fw={600} c="dimmed" mb={4}>{t("analysis.customFields")} {mark}</Text>
      {entries.map(([key, val]) => {
        const cf = definitions.find(c => c.name === key);
        const displayValue =
          cf?.data_type === "select"
            ? cf.extra_data?.select_options?.find(
                (option: { id?: string; label?: string }) => String(option.id) === String(val)
              )?.label ?? val
            : val;

        return (
          <Group key={key} gap={0} wrap="nowrap">
            <Box style={{ flex: 1, minWidth: 0 }}>
              <CfNameEditor
                name={key}
                value={displayValue}
                isNew={!definitions.some(c => c.name.toLowerCase() === key.toLowerCase())}
                suggestions={definitions.map(c => c.name)}
                dataType={cf?.data_type}
                options={cf?.extra_data?.select_options}
                onRename={newName => {
                  if (!newName || newName === key) return;
                  const next = { ...values };
                  const v = next[key];
                  delete next[key];
                  next[newName] = v;
                  onChange(next);
                }}
                onChangeValue={v => onChange({ ...values, [key]: cf?.data_type === "select" ? v : v || null })}
                onRemove={() => {
                  const next = { ...values };
                  delete next[key];
                  onChange(next);
                }}
              />
            </Box>
            {fieldMark(key)}
          </Group>
        );
      })}
    </Box>
  );
}
