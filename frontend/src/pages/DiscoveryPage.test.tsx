import { fireEvent, screen } from "@testing-library/react";
import i18n from "i18next";
import { describe, expect, it, vi } from "vitest";
import { api } from "../api";
import { renderPage } from "../test/render";
import DiscoveryPage from "./DiscoveryPage";

vi.mock("../api", () => ({ api: { getStatus: vi.fn(() => new Promise(() => {})), discover: vi.fn() } }));

describe("DiscoveryPage", () => {
  it("shows the translated text when nothing was found", async () => {
    vi.mocked(api.discover).mockResolvedValue({
      answer: "",
      no_results: true,
      sources: [],
      question: "q",
      session_id: null,
    });
    renderPage(<DiscoveryPage />);

    const input = screen.getByRole("textbox");
    fireEvent.change(input, { target: { value: "q" } });
    fireEvent.keyDown(input, { key: "Enter" });

    expect(await screen.findByText("No relevant documents found for your question.")).toBeDefined();

    await i18n.changeLanguage("de");
    expect(await screen.findByText("Keine relevanten Dokumente für Ihre Frage gefunden.")).toBeDefined();
    await i18n.changeLanguage("en");
  });
});
