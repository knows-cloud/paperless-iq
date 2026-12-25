/**
 * Settings save merge (D-13): server baseline, then the form's
 * fields, then React state. (Fields of tabs visited earlier stay in the form.)
 */
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { api } from "../api";
import i18n from "i18next";
import "../i18n";
import { renderPage } from "../test/render";
import SettingsPage from "./SettingsPage";

vi.mock("../api", () => ({
  api: {
    getSettings: vi.fn(),
    updateSettings: vi.fn(),
    getTags: vi.fn(),
    getCustomFields: vi.fn(),
  },
}));

const SERVER = {
  llm_provider: "ollama",
  paperless_public_url: "https://public.example.com",
  paperless_iq_internal_url: "https://internal.example.com",
  auto_apply: true,
  automation_enabled: true,
  batch_size: 10,
  schedule_cron: "0 3 * * *",
  a_setting_without_any_input: "keep me",
  llm_credentials: "__REDACTED__",
  webhook_secret: "__REDACTED__",
};

beforeEach(() => {
  vi.mocked(api.getSettings).mockResolvedValue({ ...SERVER });
  vi.mocked(api.updateSettings).mockResolvedValue({});
  vi.mocked(api.getTags).mockResolvedValue([]);
  vi.mocked(api.getCustomFields).mockResolvedValue([]);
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

    expect(sent).toMatchObject({
      a_setting_without_any_input: "keep me",
      auto_apply: true,
      automation_enabled: true,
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

  it("keeps an edit after switching to another tab", async () => {
    await loadPage();
    fireEvent.change(screen.getByDisplayValue(SERVER.paperless_public_url), {
      target: { value: "https://changed.example.com" },
    });
    openTab("automation");
    const sent = await save();

    expect(sent.paperless_public_url).toBe("https://changed.example.com");
  });

  it("lets React state win over a diverging form field", async () => {
    await loadPage();
    // Written past React on purpose, so form and state disagree.
    input("paperless_iq_internal_url").value = "https://stale.example.com";
    const sent = await save();

    expect(sent.paperless_iq_internal_url).toBe("https://internal.example.com");
  });
});
