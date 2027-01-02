import { useState } from "react";
import { MultiSelect, Switch, Text } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { api } from "../../api";

/** Discovery behaviour that sits with the search tuning fields. */
export default function DiscoveryFields({ s }: { s: Record<string, unknown> }) {
  const { t } = useTranslation();
  const [questionAnalysis, setQuestionAnalysis] = useState(s.discovery_question_analysis !== false);
  return (
    <>
      <Switch
        label={t("aiProvider.search.questionAnalysis.label")}
        description={t("aiProvider.search.questionAnalysis.description")}
        checked={questionAnalysis}
        onChange={e => setQuestionAnalysis(e.currentTarget.checked)}
      />
      {/* An unticked box is missing from the form data, and D-13 would keep the old value. */}
      <input type="hidden" name="discovery_question_analysis" value={String(questionAnalysis)} />
      <AmountFieldsSelect saved={((s.discovery_amount_fields ?? []) as number[]).map(String)} />
    </>
  );
}

/** Which custom fields hold amounts (D-77). The form gets the IDs as one comma-separated string. */
function AmountFieldsSelect({ saved }: { saved: string[] }) {
  const { t } = useTranslation();
  const [chosen, setChosen] = useState(saved);
  // Keyed by the stored setting, so that a save reads the state again.
  const { data, isError } = useQuery({ queryKey: ["amount-fields", saved], queryFn: api.getAmountFields, retry: false });

  const missing = (data?.missing_ids ?? []).map(String).filter(id => chosen.includes(id));
  const options = [
    ...(data?.available ?? []).map(f => ({ value: String(f.id), label: `${f.name} (${f.data_type})` })),
    ...missing.map(id => ({ value: id, label: t("aiProvider.search.amountFields.deleted", { id }) })),
  ];

  const status = () => {
    if (isError) return t("aiProvider.search.amountFields.error");
    if (!data) return null;
    if (chosen.length > 0) return missing.length > 0 ? t("aiProvider.search.amountFields.missing") : null;
    // The server only detects while nothing is stored.
    if (saved.length > 0) return t("aiProvider.search.amountFields.saveToDetect");
    if (data.state === "ambiguous") return t("aiProvider.search.amountFields.ambiguous");
    if (data.state !== "detected") return t("aiProvider.search.amountFields.none");
    return t("aiProvider.search.amountFields.detected", { fields: data.fields.map(f => f.name).join(", ") });
  };
  const line = status();

  return (
    <div>
      <MultiSelect
        label={t("aiProvider.search.amountFields.label")}
        description={t("aiProvider.search.amountFields.description")}
        name="discovery_amount_fields"
        data={options}
        value={chosen}
        onChange={setChosen}
        withPillsReorder
        searchable
        clearable
      />
      {line && <Text size="xs" c="dimmed" mt={4}>{line}</Text>}
    </div>
  );
}
