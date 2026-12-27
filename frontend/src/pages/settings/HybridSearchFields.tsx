import { Checkbox, Select } from "@mantine/core";
import { useTranslation } from "react-i18next";
import { InfoLabel } from "../../components/InfoLabel";
import { SPARSE_LANGUAGES } from "./constants";

/** Qdrant hybrid search: the toggle and the language of its keyword (BM25) half. */
export default function HybridSearchFields({ s }: { s: Record<string, unknown> }) {
  const { t, i18n } = useTranslation();
  const names = new Intl.DisplayNames([i18n.language], { type: "language" });
  return (
    <>
      <Checkbox
        label={<InfoLabel label={t("aiProvider.search.qdrantHybrid.label")} tip={t("aiProvider.search.qdrantHybrid.tip")} />}
        name="qdrant_hybrid_search"
        defaultChecked={Boolean(s.qdrant_hybrid_search)}
      />
      <Select
        label={<InfoLabel label={t("aiProvider.search.qdrantSparseLanguage.label")} tip={t("aiProvider.search.qdrantSparseLanguage.tip")} />}
        name="qdrant_sparse_language"
        description={t("aiProvider.search.reindexHint")}
        defaultValue={String(s.qdrant_sparse_language ?? "auto")}
        allowDeselect={false}
        data={[
          { value: "auto", label: t("aiProvider.search.qdrantSparseLanguage.auto") },
          ...SPARSE_LANGUAGES.map(l => ({ value: l.value, label: names.of(l.code) ?? l.value })),
        ]}
      />
    </>
  );
}
