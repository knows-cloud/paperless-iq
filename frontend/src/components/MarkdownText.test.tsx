import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { MarkdownText, type Source } from "./MarkdownText";

const source = (document_id: number, title: string): Source => ({
  document_id,
  title,
  score: 0.5,
  deeplink_url: `https://example.com/documents/${document_id}`,
  cited: true,
  passages: [],
});

describe("MarkdownText citations", () => {
  it("turns [N] into a button that reports N and names the N-th source", () => {
    const onCiteClick = vi.fn();
    render(
      <MarkdownText
        text="First [1], then [2]."
        sources={[source(11, "Alpha"), source(22, "")]}
        onCiteClick={onCiteClick}
      />,
    );

    const [first, second] = screen.getAllByRole("button");
    expect(first.getAttribute("title")).toBe("Alpha (ID 11)");
    expect(second.getAttribute("title")).toBe("Document #22 (ID 22)");

    fireEvent.click(second);
    expect(onCiteClick).toHaveBeenCalledExactlyOnceWith(2);
  });

  it("shows the passage label on the badge and reports the document number", () => {
    const onCiteClick = vi.fn();
    render(<MarkdownText text="See [1b]." sources={[source(11, "Alpha")]} onCiteClick={onCiteClick} />);

    const badge = screen.getByRole("button", { name: "1b" });
    expect(badge.getAttribute("title")).toBe("Alpha (ID 11)");
    fireEvent.click(badge);
    expect(onCiteClick).toHaveBeenCalledExactlyOnceWith(1);
  });

  it("leaves a year in brackets as text", () => {
    const { container } = render(<MarkdownText text="In [2024] it rained." />);

    expect(screen.queryByRole("button")).toBeNull();
    expect(container.textContent).toBe("In [2024] it rained.");
  });

  it("keeps a citation without a matching source clickable under a generic label", () => {
    render(<MarkdownText text="See [3]" sources={[source(11, "Alpha")]} />);

    expect(screen.getByRole("button", { name: "3" }).getAttribute("title")).toBe("Source 3");
  });

  it("renders citations inside lists, quotes and headings", () => {
    const { container } = render(<MarkdownText text={"## Head [1]\n- item [2]\n> quote [3]"} />);

    expect(container.querySelector("p button")?.textContent).toBe("1");
    expect(container.querySelector("ul li button")?.textContent).toBe("2");
    expect(container.querySelector("blockquote button")?.textContent).toBe("3");
  });

  it("leaves brackets without a number as text", () => {
    const { container } = render(<MarkdownText text="an [aside] here" />);

    expect(screen.queryByRole("button")).toBeNull();
    expect(container.textContent).toBe("an [aside] here");
  });
});

describe("MarkdownText blocks", () => {
  it("renders inline emphasis and code", () => {
    const { container } = render(<MarkdownText text="**bold** *italic* `code`" />);

    expect(container.querySelector("strong")?.textContent).toBe("bold");
    expect(container.querySelector("em")?.textContent).toBe("italic");
    expect(container.querySelector("code")?.textContent).toBe("code");
  });

  it("groups consecutive lines into one list or quote, also at the end of the text", () => {
    const { container } = render(<MarkdownText text={"> a\n> b\n\n1. one\n2. two"} />);

    expect(container.querySelectorAll("ol")).toHaveLength(1);
    expect(container.querySelectorAll("ol li")).toHaveLength(2);
    expect(container.querySelectorAll("blockquote")).toHaveLength(1);
    expect(container.querySelector("blockquote br")).not.toBeNull();
  });

  it("does not turn HTML in the answer into elements", () => {
    const { container } = render(<MarkdownText text={'<img src="x" onerror="alert(1)">'} />);

    expect(container.querySelector("img")).toBeNull();
  });
});
