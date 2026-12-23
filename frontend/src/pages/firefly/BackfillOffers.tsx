import { useState } from "react";
import { Button, Stack, Text } from "@mantine/core";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { api, type FireflyBackfillOffer } from "../../api";

/** After a merge: offer the target's category rule for the moved bookings that have none. */
export function BackfillOffers({ offers, onError }: { offers: FireflyBackfillOffer[]; onError: (m: string) => void }) {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const [done, setDone] = useState<Record<string, number>>({});
  const apply = useMutation({
    mutationFn: (o: FireflyBackfillOffer) => api.backfillFireflyCounterparty(o.account_id, o.category, o.journal_ids),
    onSuccess: (r, o) => {
      // Keep the button while something failed, so it can be retried.
      if (!r.failed.length) setDone(d => ({ ...d, [o.journal_ids.join()]: r.categorised }));
      qc.invalidateQueries({ queryKey: ["ff-uncategorised"] });
      if (r.failed.length) onError(t("firefly.backfill.failed", { n: r.failed.length, error: r.failed[0].error }));
    },
    onError: (e: Error) => onError(e.message),
  });
  return (
    <Stack gap={4} mt={4} align="flex-start">
      {offers.map(o => {
        const key = o.journal_ids.join();
        const values = { name: o.name, category: o.category, n: o.journal_ids.length };
        return key in done
          ? <Text key={key} size="xs">{t("firefly.backfill.done", { name: o.name, n: done[key] })}</Text>
          : (
            <Button key={key} size="compact-xs" variant="light" disabled={apply.isPending}
              onClick={() => { if (window.confirm(t("firefly.backfill.confirm", values))) apply.mutate(o); }}>
              {t("firefly.backfill.offer", values)}
            </Button>
          );
      })}
    </Stack>
  );
}
