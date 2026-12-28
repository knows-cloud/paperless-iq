import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { renderPage } from "../test/render";
import type { Source } from "./MarkdownText";
import { SourceCard } from "./SourceCard";

const source = (cited: [boolean, boolean]): Source => ({
  document_id: 11,
  title: "Alpha",
  score: 0.5,
  deeplink_url: "https://example.com/documents/11",
  cited: cited.includes(true),
  passages: [
    { label: "a", text: "first passage", cited: cited[0] },
    { label: "b", text: "second passage", cited: cited[1] },
  ],
});

describe("SourceCard", () => {
  it("shows exactly the cited passages", () => {
    renderPage(<SourceCard src={source([false, true])} index={2} highlighted={false} />);

    expect(screen.queryByText("first passage")).toBeNull();
    expect(screen.getByText("second passage")).toBeTruthy();
    expect(screen.getByText("[3b]")).toBeTruthy();
    expect(screen.queryByText("not cited")).toBeNull();
  });

  it("marks a document the answer does not cite and shows its best passage", () => {
    renderPage(<SourceCard src={source([false, false])} index={0} highlighted={false} />);

    expect(screen.getByText("not cited")).toBeTruthy();
    expect(screen.getByText("first passage")).toBeTruthy();
    expect(screen.queryByText("second passage")).toBeNull();
  });
});
