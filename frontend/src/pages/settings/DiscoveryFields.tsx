import { useState } from "react";
import { Switch } from "@mantine/core";
import { useTranslation } from "react-i18next";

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
    </>
  );
}
