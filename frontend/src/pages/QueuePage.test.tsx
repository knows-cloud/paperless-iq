/**
 * Queue diff logic: collapsing identical suggestions, flagging the fields that
 * differ, and the tag set that approval sends.
 */
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { api } from "../api";
import i18n from "i18next";
import { renderPage } from "../test/render";
import QueuePage from "./QueuePage";

vi.mock("../api", () => ({
  api: {
    getQueue: vi.fn(),
    getDocumentTags: vi.fn(),
    approveItem: vi.fn(),
    getStatus: vi.fn(),
    getSettings: vi.fn(),
    getTags: vi.fn(),
    getCorrespondents: vi.fn(),
    getDocumentTypes: vi.fn(),
    getCustomFields: vi.fn(),
    getStoragePaths: vi.fn(),
    getOllamaVisionSupport: vi.fn(),
  },
}));

beforeEach(() => {
  vi.mocked(api.getStatus).mockResolvedValue({} as Awaited<ReturnType<typeof api.getStatus>>);
  vi.mocked(api.getSettings).mockResolvedValue({});
  for (const list of [api.getTags, api.getCorrespondents, api.getDocumentTypes, api.getCustomFields, api.getStoragePaths]) {
    vi.mocked(list).mockResolvedValue([]);
  }
  vi.mocked(api.getOllamaVisionSupport).mockResolvedValue({ supported: true } as Awaited<ReturnType<typeof api.getOllamaVisionSupport>>);
  vi.mocked(api.approveItem).mockResolvedValue({} as Awaited<ReturnType<typeof api.approveItem>>);
  vi.mocked(api.getDocumentTags).mockResolvedValue(["kept", "dropped"]);
});

const suggestion = (id: string, hour: number, fields: Record<string, unknown> = {}) => ({
  id,
  document_id: 7,
  title: "Sample",
  tags: ["kept", "added"],
  correspondent: null,
  document_type: null,
  storage_path: null,
  custom_fields: {},
  created_at: `2030-01-01T0${hour}:00:00Z`,
  ...fields,
});

async function loadQueue(...items: Array<Record<string, unknown>>) {
  vi.mocked(api.getQueue).mockResolvedValue({ items } as Awaited<ReturnType<typeof api.getQueue>>);
  renderPage(<QueuePage />);
  // "dropped" only comes from the document's current tags, which load last.
  await screen.findAllByText("dropped");
}

/** The open suggestion tab. */
const panel = () => within(screen.getByRole("tabpanel"));

async function approve() {
  fireEvent.click(panel().getByRole("button", { name: new RegExp(i18n.t("common.approve")) }));
  await waitFor(() => expect(api.approveItem).toHaveBeenCalledOnce());
  const [id, body] = vi.mocked(api.approveItem).mock.calls[0];
  return { id, tags: (body as { edits: { tags: string[] } }).edits.tags };
}

describe("QueuePage suggestion diff", () => {
  it("collapses identical suggestions regardless of tag order and keeps the newest", async () => {
    await loadQueue(suggestion("old", 1), suggestion("new", 2, { tags: ["added", "kept"] }));

    expect(screen.queryByRole("tab")).toBeNull();
    expect(screen.queryByTitle(i18n.t("queue.variesIn"))).toBeNull();
    expect((await approve()).id).toBe("new");
  });

  it("shows one tab per distinct suggestion and flags only the fields that differ", async () => {
    await loadQueue(suggestion("a", 1), suggestion("b", 2, { title: "Other" }), suggestion("c", 3));

    // "a" and "c" are identical: two tabs, one of them counted twice.
    const tabs = screen.getAllByRole("tab");
    expect(tabs).toHaveLength(2);
    expect(tabs[1].textContent).toContain("×2");
    const marks = panel().getAllByTitle(i18n.t("queue.variesIn"));
    expect(marks).toHaveLength(1);
    expect(marks[0].closest("label")?.textContent).toContain("Title");
  });
});

describe("QueuePage document date", () => {
  it("shows the suggested date and approves the edited one", async () => {
    await loadQueue(suggestion("s", 1, { created: "2030-01-31" }));
    const field = panel().getByLabelText(i18n.t("analysis.documentDate"), { exact: false });
    expect((field as HTMLInputElement).value).toBe("2030-01-31");
    fireEvent.change(field, { target: { value: "2030-03-01" } });
    await approve();

    const [, body] = vi.mocked(api.approveItem).mock.calls[0];
    expect((body as { edits: { created: string } }).edits.created).toBe("2030-03-01");
  });
});

describe("QueuePage tag diff", () => {
  it("approves the suggested tags, so a current tag the model left out is removed", async () => {
    await loadQueue(suggestion("s", 1));

    expect((await approve()).tags).toEqual(["kept", "added"]);
  });

  it("applies clicks on tags on top of the suggestion", async () => {
    await loadQueue(suggestion("s", 1));
    fireEvent.click(panel().getByText("dropped"));
    fireEvent.click(panel().getByText("added"));

    expect((await approve()).tags).toEqual(["kept", "dropped"]);
  });

  it("keeps current tags for a grooming suggestion that only adds", async () => {
    const evidence = {
      scanned_at: "2030-01-01T00:00:00Z",
      actions: [{ action: "add", entity_name: "added", score: 0.9 }],
    };
    await loadQueue(
      suggestion("s", 1, { tags: ["added"], analysis_mode: "grooming", evidence_json: JSON.stringify(evidence) }),
    );

    expect((await approve()).tags).toEqual(["kept", "dropped", "added"]);
  });

  it("lets a grooming suggestion that also removes drop current tags", async () => {
    const evidence = {
      scanned_at: "2030-01-01T00:00:00Z",
      actions: [
        { action: "add", entity_name: "added", score: 0.9 },
        { action: "remove", entity_name: "obsolete", score: 0.9 },
      ],
    };
    await loadQueue(suggestion("s", 1, { analysis_mode: "grooming", evidence_json: JSON.stringify(evidence) }));

    expect((await approve()).tags).toEqual(["kept", "added"]);
  });
});
