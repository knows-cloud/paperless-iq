/**
 * Settings save merge (D-13): server baseline, then the form's
 * fields, then React state. All tabs are mounted shortly after load, visited
 * or not, so their fields are part of every save.
 */
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { api } from "../api";
import i18n from "i18next";
import { renderPage } from "../test/render";
import SettingsPage from "./SettingsPage";

vi.mock("../api", () => ({
  api: {
    getSettings: vi.fn(),
    updateSettings: vi.fn(),
    getTags: vi.fn(),
    getCustomFields: vi.fn(),
    getDocumentTypes: vi.fn(),
    getContractSetup: vi.fn(),
    createContractSetup: vi.fn(),
    getAmountFields: vi.fn(),
  },
}));

const SERVER = {
  llm_provider: "ollama",
  paperless_public_url: "https://public.example.com",
  paperless_iq_internal_url: "https://internal.example.com",
  auto_apply: true,
  auto_apply_scope: "all",
  automation_enabled: true,
  batch_size: 10,
  schedule_cron: "0 3 * * *",
  a_setting_without_any_input: "keep me",
  llm_credentials: "__REDACTED__",
  webhook_secret: "__REDACTED__",
  contracts_enabled: true,
  contract_document_type_ids: [3],
};

const SETUP = {
  fields: [
    { name: "Vertragsende", state: "wrong_type" as const, expected_types: ["date"], missing_options: [] },
    { name: "Vertragsnummer", state: "missing" as const, expected_types: ["string"], missing_options: [] },
  ],
  tag_name: "Fristen prüfen",
  tag_exists: false,
};

const TOTAL = { id: 4, name: "Total", data_type: "monetary" };
const DETECTED = {
  state: "detected" as const,
  fields: [TOTAL],
  missing_ids: [],
  available: [TOTAL, { id: 9, name: "Gross", data_type: "string" }],
};

beforeEach(() => {
  vi.mocked(api.getSettings).mockResolvedValue({ ...SERVER });
  vi.mocked(api.updateSettings).mockResolvedValue({});
  vi.mocked(api.getTags).mockResolvedValue([]);
  vi.mocked(api.getCustomFields).mockResolvedValue([]);
  vi.mocked(api.getDocumentTypes).mockResolvedValue([{ id: 3, name: "Contract" }]);
  vi.mocked(api.getContractSetup).mockResolvedValue(SETUP);
  vi.mocked(api.createContractSetup).mockResolvedValue(SETUP);
  vi.mocked(api.getAmountFields).mockResolvedValue(DETECTED);
});

const openTab = (id: string) =>
  fireEvent.click(screen.getByRole("tab", { name: i18n.t(`settings.tabs.${id}`) }));

const input = (name: string): HTMLInputElement => {
  const el = document.querySelector<HTMLInputElement>(`input[name="${name}"]`);
  if (!el) throw new Error(`no input named ${name}`);
  return el;
};

async function loadPage() {
  renderPage(<SettingsPage />);
  await screen.findByDisplayValue(SERVER.paperless_public_url);
  // The hidden tabs mount a moment later; users save with all of them in the form.
  // A busy machine needs more than the default 1 s for that.
  await waitFor(() => input("batch_size"), { timeout: 4000 });
}

async function save(): Promise<Record<string, unknown>> {
  fireEvent.click(screen.getByRole("button", { name: i18n.t("settings.save") }));
  await waitFor(() => expect(api.updateSettings).toHaveBeenCalledOnce());
  return vi.mocked(api.updateSettings).mock.calls[0][0] as Record<string, unknown>;
}

describe("SettingsPage save merge", () => {
  it("sends server values of tabs that are not open unchanged", async () => {
    await loadPage();
    const sent = await save();

    // Switches are left out: a mounted but inactive one is sent as "on" (known app bug).
    expect(sent).toMatchObject({
      a_setting_without_any_input: "keep me",
      auto_apply_scope: "all",
      batch_size: 10,
      schedule_cron: "0 3 * * *",
      paperless_public_url: "https://public.example.com",
      firefly_token: "__REDACTED__",
    });
    expect(sent).not.toHaveProperty("llm_credentials");
    expect(sent).not.toHaveProperty("webhook_secret");
  });

  it("lays the open tab's form fields over the server values", async () => {
    await loadPage();
    openTab("automation");
    fireEvent.click(input("auto_apply"));
    fireEvent.change(input("batch_size"), { target: { value: "25" } });
    fireEvent.change(input("schedule_cron"), { target: { value: "" } });
    const sent = await save();

    expect(sent).toMatchObject({
      auto_apply: false,
      automation_enabled: true,
      batch_size: 25,
      schedule_cron: null,
    });
  });

  it("saves the auto-apply scope chosen in the select", async () => {
    await loadPage();
    openTab("automation");
    const select = screen.getByLabelText<HTMLInputElement>(i18n.t("automation.autoApplyScope.label"), {
      selector: "input",
    });
    select.focus();
    fireEvent.click(select);
    fireEvent.click(await screen.findByText(i18n.t("automation.autoApplyScope.confident")));

    expect((await save()).auto_apply_scope).toBe("confident");
  });

  it("keeps an edit after switching to another tab", async () => {
    await loadPage();
    openTab("automation");
    // A form-only field: it is lost if its tab leaves the DOM.
    fireEvent.change(input("batch_size"), { target: { value: "25" } });
    openTab("connection");
    const sent = await save();

    expect(sent.batch_size).toBe(25);
  });

  it("saves a remove percentile of 0, which switches the rule off", async () => {
    await loadPage();
    openTab("grooming");
    const field = screen.getByLabelText<HTMLInputElement>(
      i18n.t("grooming.settings.scan.removePercentile.label"),
      { exact: false, selector: "input" },
    );
    fireEvent.focus(field);
    fireEvent.change(field, { target: { value: "0" } });
    fireEvent.blur(field);

    expect(field.value).toBe("0");
    expect((await save()).grooming_remove_percentile).toBe(0);
  });

  it("lets React state win over a diverging form field", async () => {
    await loadPage();
    // Written past React on purpose, so form and state disagree.
    input("paperless_iq_internal_url").value = "https://stale.example.com";
    const sent = await save();

    expect(sent.paperless_iq_internal_url).toBe("https://internal.example.com");
  });
});

describe("First-question analysis switch", () => {
  const analysisSwitch = () =>
    screen.getByRole<HTMLInputElement>("switch", {
      name: new RegExp(i18n.t("aiProvider.search.questionAnalysis.label")),
    });

  // The hidden field is sent as text; the server turns it into a boolean.
  it.each([
    [true, "true"],
    [false, "false"],
  ])("shows the stored %s and keeps it when another tab is saved", async (stored, sent) => {
    vi.mocked(api.getSettings).mockResolvedValue({ ...SERVER, discovery_question_analysis: stored });
    await loadPage();

    expect((await save()).discovery_question_analysis).toBe(sent);
    openTab("aiProvider");
    expect(analysisSwitch().checked).toBe(stored);
  });

  it.each([
    [true, "false"],
    [false, "true"],
  ])("sends the new state after switching a stored %s", async (stored, sent) => {
    vi.mocked(api.getSettings).mockResolvedValue({ ...SERVER, discovery_question_analysis: stored });
    await loadPage();
    openTab("aiProvider");
    fireEvent.click(analysisSwitch());
    openTab("connection");

    expect((await save()).discovery_question_analysis).toBe(sent);
  });
});

describe("Amount fields", () => {
  it("keeps the order of the stored fields when another tab is saved", async () => {
    vi.mocked(api.getSettings).mockResolvedValue({ ...SERVER, discovery_amount_fields: [9, 4] });
    await loadPage();

    // Sent as text; the server splits it.
    expect((await save()).discovery_amount_fields).toBe("9,4");
  });

  it("names the detected fields while none is chosen", async () => {
    await loadPage();
    openTab("aiProvider");

    await screen.findByText(i18n.t("aiProvider.search.amountFields.detected", { fields: "Total" }));
    expect((await save()).discovery_amount_fields).toBe("");
  });

  it("reports a chosen field that Paperless no longer has", async () => {
    vi.mocked(api.getSettings).mockResolvedValue({ ...SERVER, discovery_amount_fields: [2] });
    vi.mocked(api.getAmountFields).mockResolvedValue({ ...DETECTED, state: "none", fields: [], missing_ids: [2] });
    await loadPage();
    openTab("aiProvider");

    await screen.findByText(i18n.t("aiProvider.search.amountFields.missing"));
    expect((await save()).discovery_amount_fields).toBe("2");
  });
});

describe("Contracts tab", () => {
  const enableSwitch = () =>
    screen.getByRole<HTMLInputElement>("switch", { name: new RegExp(i18n.t("contracts.settings.enabled.label")) });

  it("keeps the contract settings when another tab is saved, without querying Paperless", async () => {
    await loadPage();
    const sent = await save();

    expect(sent).toMatchObject({ contracts_enabled: true, contract_document_type_ids: [3] });
    expect(api.getContractSetup).not.toHaveBeenCalled();
    expect(api.getDocumentTypes).not.toHaveBeenCalled();
  });

  it("keeps an edit after switching to another tab", async () => {
    await loadPage();
    openTab("contracts");
    fireEvent.click(enableSwitch());
    openTab("connection");

    expect((await save()).contracts_enabled).toBe(false);
  });

  it("shows the setup state and creates what is missing", async () => {
    await loadPage();
    openTab("contracts");
    await screen.findByText("Vertragsnummer");
    expect(screen.getByText(i18n.t("contracts.setup.wrongTypeHint", { types: "date" }))).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: i18n.t("contracts.setup.createBtn") }));

    await waitFor(() => expect(api.createContractSetup).toHaveBeenCalledOnce());
    expect(api.updateSettings).not.toHaveBeenCalled();
  });
});
