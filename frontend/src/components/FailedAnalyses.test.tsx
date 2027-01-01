import { fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { api, type AnalysisFailures } from "../api";
import { renderPage } from "../test/render";
import { FailedAnalyses } from "./FailedAnalyses";

vi.mock("../api", () => ({
  api: { getAnalysisFailures: vi.fn(), retryAnalysisFailures: vi.fn() },
}));

const failures: AnalysisFailures = {
  retrying: 0,
  failed_total: 1,
  failed: [{ document_id: 11, title: "Alpha", attempts: 5, error: "AnalysisError: bad reply", last_attempt_at: null }],
};

function render(data: AnalysisFailures, canAnalyze = true) {
  vi.mocked(api.getAnalysisFailures).mockResolvedValue(data);
  return renderPage(<FailedAnalyses canAnalyze={canAnalyze} paperlessUrl="https://example.com" />);
}

beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(api.retryAnalysisFailures).mockResolvedValue({ started: 1 });
});

describe("FailedAnalyses", () => {
  it("is hidden when nothing failed or waits", async () => {
    render({ retrying: 0, failed_total: 0, failed: [] });

    await waitFor(() => expect(api.getAnalysisFailures).toHaveBeenCalled());
    await new Promise(resolve => setTimeout(resolve, 0));

    expect(screen.queryByText("Failed analyses")).toBeNull();
  });

  it("shows the waiting count without any failure", async () => {
    render({ retrying: 2, failed_total: 0, failed: [] });

    expect(await screen.findByText("Documents waiting for a retry: 2")).toBeTruthy();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("links the document and retries it by its ID", async () => {
    render(failures);

    const link = await screen.findByRole("link", { name: "Alpha" });
    expect(link.getAttribute("href")).toBe("https://example.com/documents/11/details");

    fireEvent.click(screen.getByRole("button", { name: "Try again" }));

    await waitFor(() => expect(vi.mocked(api.retryAnalysisFailures).mock.calls[0]?.[0]).toEqual([11]));
    expect(await screen.findByText(/Analyses started: 1/)).toBeTruthy();
  });

  it("retries all with an empty list", async () => {
    render(failures);

    fireEvent.click(await screen.findByRole("button", { name: "Try all again" }));

    await waitFor(() => expect(vi.mocked(api.retryAnalysisFailures).mock.calls[0]?.[0]).toEqual([]));
  });

  it("has no buttons without can_analyze", async () => {
    render(failures, false);

    expect(await screen.findByText("AnalysisError: bad reply")).toBeTruthy();
    expect(screen.queryByRole("button")).toBeNull();
  });
});
