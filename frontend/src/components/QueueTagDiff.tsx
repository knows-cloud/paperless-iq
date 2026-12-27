import type { CSSProperties, ReactNode } from "react";
import { Badge, Box, Group, Text } from "@mantine/core";
import { useTranslation } from "react-i18next";
import TagInput from "../TagInput";

interface Props {
  currentTags: string[];
  suggestedTags: string[];
  /** The user's choice per tag: true keeps or adds it, false removes it. */
  overrides: Record<string, boolean>;
  /** Add-only grooming suggestions keep the current tags by default. */
  addOnly: boolean;
  allTags: string[];
  /** Markers shown next to the section label. */
  mark: ReactNode;
  onChange: (overrides: Record<string, boolean>) => void;
}

/** The tags of one suggestion on a queue card, compared with the document's current ones. */
export function QueueTagDiff({ currentTags, suggestedTags, overrides, addOnly, allTags, mark, onChange }: Props) {
  const { t } = useTranslation();
  // Unified set: current, suggested and user-added (override=true).
  const names = new Set([...currentTags, ...suggestedTags]);
  for (const [tag, include] of Object.entries(overrides)) {
    if (include) names.add(tag);
  }

  return (
    <Box>
      <Text size="xs" fw={600} c="dimmed" mb={4}>Tags {mark}</Text>
      <Group gap={4} mb={4}>
        {[...names].flatMap(tag => {
          const inCurrent = currentTags.includes(tag);
          const naturalDefault = suggestedTags.includes(tag) || (addOnly && inCurrent);
          const included = overrides[tag] ?? naturalDefault;

          // Green suggestion the user removed: hide entirely.
          if (!included && !inCurrent) return [];

          // Gray: unchanged. Teal: to be added. Struck through: to be removed.
          const color = included && !inCurrent ? "teal" : "gray";
          const extraStyle: CSSProperties = included ? {} : { textDecoration: "line-through", opacity: 0.55 };

          return [(
            <Badge
              key={tag}
              color={color}
              variant="light"
              size="sm"
              style={{ cursor: "pointer", ...extraStyle }}
              onClick={() => {
                const next = { ...overrides };
                // Toggling back to the natural default removes the override.
                if (!included === naturalDefault) delete next[tag];
                else next[tag] = !included;
                onChange(next);
              }}
            >
              {tag}
            </Badge>
          )];
        })}
      </Group>
      <TagInput
        allTags={allTags}
        placeholder={t("analysis.addTag")}
        onAdd={tag => onChange({ ...overrides, [tag]: true })}
      />
    </Box>
  );
}
