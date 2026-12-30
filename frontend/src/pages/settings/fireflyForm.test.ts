import { describe, expect, it } from "vitest";
import { applyFireflyForm, fireflyFormFromSettings, INITIAL_FIREFLY_FORM } from "./fireflyForm";

const SERVER = {
  firefly_enabled: true,
  firefly_url: "https://firefly.example.com",
  firefly_token: "__REDACTED__",
  firefly_timezone: "UTC",
  firefly_tag_prefix: "test",
  firefly_order_regex: "A-[0-9]+",
  firefly_rematch_cron: "0 1 * * *",
  firefly_automation_cron: null,
  firefly_automation_days: 7,
  firefly_rerun_mode: "manual",
  firefly_rerun_groups: ["group"],
  firefly_auto_merge: true,
  firefly_llm_fallback: true,
  firefly_counterparty_group: "categories",
  firefly_status_url: "https://status.example.com",
  firefly_status_source: "prometheus",
  firefly_status_metric_prefix: "import_",
};

describe("Firefly settings mapping", () => {
  it("round-trips settings and keeps the stored token when the field is empty", () => {
    const stored = { ...SERVER, firefly_token_stored: true, other: 1 };
    expect(applyFireflyForm(stored, fireflyFormFromSettings(stored))).toEqual({ ...SERVER, other: 1 });
  });

  it("sends a newly typed token", () => {
    const form = { ...fireflyFormFromSettings(SERVER), token: " new-token " };
    expect(applyFireflyForm({}, form).firefly_token).toBe("new-token");
  });

  it("starts from the defaults used for unset settings", () => {
    expect(fireflyFormFromSettings({})).toEqual(INITIAL_FIREFLY_FORM);
  });
});
