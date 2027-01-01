import { NumberInput } from "@mantine/core";
import { useTranslation } from "react-i18next";
import { InfoLabel } from "../../components/InfoLabel";
import DiscoveryFields from "./DiscoveryFields";

/** The query-time knobs of the similarity search. */
export default function SearchQueryFields({ s }: { s: Record<string, unknown> }) {
  const { t } = useTranslation();
  return (
    <>
    <div style={{ display: "flex", gap: "1rem", flexWrap: "wrap" }}>
      <NumberInput
        label={<InfoLabel label={t("aiProvider.search.overfetch.label")} tip={t("aiProvider.search.overfetch.tip")} />}
        name="search_overfetch_multiplier"
        min={1} max={20}
        defaultValue={Number(s.search_overfetch_multiplier ?? 5)}
        style={{ flex: 1, minWidth: "150px" }}
      />
      <NumberInput
        label={<InfoLabel label={t("aiProvider.search.minScore.label")} tip={t("aiProvider.search.minScore.tip")} />}
        name="search_min_score"
        min={0} max={1} step={0.05}
        decimalScale={2}
        defaultValue={Number(s.search_min_score ?? 0)}
        style={{ flex: 1, minWidth: "150px" }}
      />
      <NumberInput
        label={<InfoLabel label={t("aiProvider.search.discoveryTopN.label")} tip={t("aiProvider.search.discoveryTopN.tip")} />}
        name="discovery_top_n"
        min={1} max={50}
        defaultValue={Number(s.discovery_top_n ?? 8)}
        style={{ flex: 1, minWidth: "150px" }}
      />
      <NumberInput
        label={<InfoLabel label={t("aiProvider.search.discoveryContextTokens.label")} tip={t("aiProvider.search.discoveryContextTokens.tip")} />}
        name="discovery_context_tokens"
        min={1000} max={100000} step={1000}
        defaultValue={Number(s.discovery_context_tokens ?? 8000)}
        style={{ flex: 1, minWidth: "150px" }}
      />
    </div>
    <DiscoveryFields s={s} />
    </>
  );
}
