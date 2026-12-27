import { Badge, Tooltip } from "@mantine/core";
import { useTranslation } from "react-i18next";
import type { FieldNote } from "./queueConfidence";

interface Props {
  note: FieldNote | undefined;
  /** The suggestion has ratings at all; without any, the card says so once instead. */
  rated: boolean;
}

/** Marker next to a field label. The quote shows on hover, focus or tap. */
export function ConfidenceMark({ note, rated }: Props) {
  const { t } = useTranslation();
  if (!note || !rated || (note.level === "high" && !note.quote)) return null;
  const [color, label] =
    note.level === "low" ? ["orange", t("queue.confidenceLow")]
    : note.level === "medium" ? ["yellow", t("queue.confidenceMedium")]
    : note.level === "high" ? ["gray", t("queue.evidenceQuote")]
    : ["gray", t("queue.confidenceNone")];
  const badge = (
    <Badge size="xs" variant="light" color={color} ml={6} tabIndex={note.quote ? 0 : undefined}>
      {label}
    </Badge>
  );
  if (!note.quote) return badge;
  return (
    <Tooltip label={`“${note.quote}”`} multiline maw={360} withArrow events={{ hover: true, focus: true, touch: true }}>
      {badge}
    </Tooltip>
  );
}
