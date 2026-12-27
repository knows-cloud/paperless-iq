import { useState } from "react";
import { Alert, Button, Group, Switch, Text } from "@mantine/core";
import { useTranslation } from "react-i18next";

interface Props<T> {
  /** Approved by default. */
  safe: T[];
  /** Approved only after the user opts in. */
  rest: T[];
  running: boolean;
  onApprove: (items: T[]) => void;
}

/** Bulk approve with a confirmation step; the opt-in starts off every time (D-54). */
export function QueueBulkApprove<T>({ safe, rest, running, onApprove }: Props<T>) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const [includeRest, setIncludeRest] = useState(false);
  const chosen = includeRest ? [...safe, ...rest] : safe;

  if (!open) {
    return (
      <Group>
        <Button size="sm" variant="light" loading={running} onClick={() => { setIncludeRest(false); setOpen(true); }}>
          {t("queue.bulkApprove")}
        </Button>
      </Group>
    );
  }
  return (
    <Alert color="blue" variant="light">
      <Text size="sm" mb="xs">{t("queue.bulkDetail", { count: String(safe.length) })}</Text>
      {rest.length > 0 && (
        <Switch
          size="sm"
          mb="xs"
          checked={includeRest}
          onChange={e => setIncludeRest(e.currentTarget.checked)}
          label={t("queue.bulkIncludeRest", { count: String(rest.length) })}
        />
      )}
      <Group gap="xs">
        <Button size="xs" disabled={chosen.length === 0} onClick={() => { setOpen(false); onApprove(chosen); }}>
          {t("queue.bulkConfirm", { count: String(chosen.length) })}
        </Button>
        <Button size="xs" variant="default" onClick={() => setOpen(false)}>{t("common.cancel")}</Button>
      </Group>
    </Alert>
  );
}
