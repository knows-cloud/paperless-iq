/** Mapping between the server settings and the Firefly III tab's form state. */
import type { FireflyFormState } from "./FireflyTab";

export const INITIAL_FIREFLY_FORM: FireflyFormState = {
  enabled: false, url: "", token: "", timezone: "Europe/Berlin",
  tagPrefix: "piq", orderRegex: "", rematchCron: "", automationCron: "", automationDays: 14, rerunMode: "auto", rerunGroups: [], autoMerge: false, llmFallback: false,
  counterpartyGroup: "PIQ – counterparty categories", statusUrl: "", statusSource: "json", statusPrefix: "firefly_import_",
};

export function fireflyFormFromSettings(s: Record<string, unknown>): FireflyFormState {
  return {
    enabled:     Boolean(s.firefly_enabled),
    url:         String(s.firefly_url ?? ""),
    token:       "",
    timezone:    String(s.firefly_timezone ?? "Europe/Berlin"),
    tagPrefix:   String(s.firefly_tag_prefix ?? "piq"),
    orderRegex:  String(s.firefly_order_regex ?? ""),
    rematchCron: String(s.firefly_rematch_cron ?? ""),
    automationCron: String(s.firefly_automation_cron ?? ""),
    automationDays: Number(s.firefly_automation_days ?? 14),
    rerunMode: String(s.firefly_rerun_mode ?? "auto"),
    rerunGroups: Array.isArray(s.firefly_rerun_groups) ? (s.firefly_rerun_groups as string[]) : [],
    autoMerge: Boolean(s.firefly_auto_merge),
    llmFallback: Boolean(s.firefly_llm_fallback),
    counterpartyGroup: String(s.firefly_counterparty_group ?? "PIQ – counterparty categories"),
    statusUrl: String(s.firefly_status_url ?? ""),
    statusSource: String(s.firefly_status_source ?? "json"),
    statusPrefix: String(s.firefly_status_metric_prefix ?? "firefly_import_"),
  };
}

/**
 * Returns `values` with the Firefly settings taken from the form. An empty token
 * field sends the redacted placeholder so the stored token survives (same rule as
 * API keys).
 */
export function applyFireflyForm(
  values: Record<string, unknown>,
  firefly: FireflyFormState,
): Record<string, unknown> {
  const result: Record<string, unknown> = {
    ...values,
    firefly_enabled: firefly.enabled,
    firefly_url: firefly.url.trim(),
    firefly_token: firefly.token.trim() || "__REDACTED__",
    firefly_timezone: firefly.timezone.trim(),
    firefly_tag_prefix: firefly.tagPrefix.trim(),
    firefly_order_regex: firefly.orderRegex,
    firefly_rematch_cron: firefly.rematchCron.trim() || null,
    firefly_automation_cron: firefly.automationCron.trim() || null,
    firefly_automation_days: firefly.automationDays,
    firefly_rerun_mode: firefly.rerunMode,
    firefly_rerun_groups: firefly.rerunGroups,
    firefly_auto_merge: firefly.autoMerge,
    firefly_llm_fallback: firefly.llmFallback,
    firefly_counterparty_group: firefly.counterpartyGroup.trim() || "PIQ – counterparty categories",
    firefly_status_url: firefly.statusUrl.trim(),
    firefly_status_source: firefly.statusSource,
    firefly_status_metric_prefix: firefly.statusPrefix.trim() || "firefly_import_",
  };
  delete result.firefly_token_stored;
  return result;
}
