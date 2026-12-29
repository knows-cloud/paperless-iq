import { fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { api } from "../api";
import { renderPage } from "../test/render";
import { AnswerFeedback, type Turn } from "./AnswerFeedback";
import type { Source } from "./MarkdownText";

vi.mock("../api", () => ({ api: { getDocuments: vi.fn(), addDiscoveryFeedback: vi.fn() } }));

const source = (document_id: number, cited: boolean): Source => ({
  document_id, cited, title: `Doc ${document_id}`, score: 1, deeplink_url: "", passages: [],
});

const turns: Turn[] = [
  { role: "user", content: "first" },
  { role: "assistant", content: "answer one" },
  { role: "user", content: "failed" },
  { role: "assistant", content: "", error: "boom" },
  { role: "user", content: "nothing" },
  { role: "assistant", content: null },
  { role: "user", content: "follow-up" },
  { role: "assistant", content: "answer [1]", sources: [source(5, true), source(6, false)] },
];

const history = [{ role: "user", content: "first" }, { role: "assistant", content: "answer one" }];

describe("AnswerFeedback", () => {
  beforeEach(() => {
    vi.mocked(api.addDiscoveryFeedback).mockReset().mockResolvedValue({ saved: true });
  });

  it("saves the cited documents and the answered turns on thumbs up", async () => {
    renderPage(<AnswerFeedback turns={turns} />);
    fireEvent.click(screen.getByRole("button", { name: "Helpful answer" }));

    expect(await screen.findByText("Saved as a test case")).toBeDefined();
    expect(api.addDiscoveryFeedback).toHaveBeenCalledWith("follow-up", [5], history);
  });

  it("saves the picked document on thumbs down, and nothing before that", async () => {
    renderPage(<AnswerFeedback turns={turns} />);
    fireEvent.click(screen.getByRole("button", { name: "Not helpful" }));
    const save = screen.getByRole("button", { name: "Save" });
    expect(save.hasAttribute("disabled")).toBe(true);

    fireEvent.click(screen.getByPlaceholderText("Search by words in the document"));
    fireEvent.click(await screen.findByText("Doc 6 (#6)"));
    fireEvent.click(save);

    await waitFor(() => expect(api.addDiscoveryFeedback).toHaveBeenCalledWith("follow-up", [6], history));
  });

  it("finds a document outside the sources and keeps it picked", async () => {
    vi.mocked(api.getDocuments).mockResolvedValue({
      items: [{ id: 42, title: "Other", correspondent: null, document_type: null, tags: [], created: "", added: "" }],
      total: 1, page: 1, page_size: 10,
    });
    renderPage(<AnswerFeedback turns={turns} />);
    fireEvent.click(screen.getByRole("button", { name: "Not helpful" }));
    const input = screen.getByPlaceholderText("Search by words in the document");
    input.focus(); // Mantine ignores changes of an unfocused input as autofill
    fireEvent.click(input);
    fireEvent.change(input, { target: { value: "other" } });
    fireEvent.click(await screen.findByText("Other (#42)"));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(api.addDiscoveryFeedback).toHaveBeenCalledWith("follow-up", [42], history));
    expect(api.getDocuments).toHaveBeenCalledWith({ query: "other", page_size: "10" });
  });

  it("offers no thumbs up for an answer without citations", () => {
    renderPage(<AnswerFeedback turns={[{ role: "user", content: "q" }, { role: "assistant", content: null }]} />);
    expect(screen.queryByRole("button", { name: "Helpful answer" })).toBeNull();
    expect(screen.getByRole("button", { name: "Not helpful" })).toBeDefined();
  });
});
