import { TextInput } from "@mantine/core";
import { useTranslation } from "react-i18next";

interface Props {
  provider: string;
  llmModel: string;
  setLlmModel: (model: string) => void;
  utilityModel: string;
}

/** The chat model and the optional model for short helper calls. */
export default function LlmModelFields({ provider, llmModel, setLlmModel, utilityModel }: Props) {
  const { t } = useTranslation();
  return (
    <>
      <TextInput
        label={t("aiProvider.model.label")}
        name="llm_model"
        value={llmModel}
        onChange={e => {
          setLlmModel(e.target.value);
          localStorage.setItem(`piq_llm_model_${provider}`, e.target.value);
        }}
        placeholder={
          provider === "ollama"  ? t("aiProvider.model.placeholderOllama") :
          provider === "bedrock" ? t("aiProvider.model.placeholderBedrock") :
                                   t("aiProvider.model.placeholderOther")
        }
      />
      <TextInput
        label={t("aiProvider.utilityModel.label")}
        name="utility_model"
        defaultValue={utilityModel}
        description={t("aiProvider.utilityModel.description")}
      />
    </>
  );
}
