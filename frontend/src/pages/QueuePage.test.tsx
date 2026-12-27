/**
 * Queue logic: collapsing identical suggestions, flagging the fields that differ,
 * the tag set that approval sends, confidence markers, filter and bulk approve.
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

/** A suggestion whose every value is rated; `levels` overrides single ratings. */
const rated = (id: string, documentId: number, levels: Record<string, string> = {}, fields: Record<string, unknown> = {}) =>
  suggestion(id, 1, {
    document_id: documentId,
    title: `Sample ${id}`,
    confidence_json: JSON.stringify({ title: "high", tags: "high", ...levels }),
    ...fields,
  });

const click = (name: string) => fireEvent.click(screen.getByRole("button", { name }));
const approvedIds = () => vi.mocked(api.approveItem).mock.calls.map(([id]) => id);

async function bulkApprove(count: number, { includeRest = 0 } = {}) {
  click(i18n.t("queue.bulkApprove"));
  if (includeRest > 0) {
    fireEvent.click(screen.getByLabelText(i18n.t("queue.bulkIncludeRest", { count: String(includeRest) })));
  }
  click(i18n.t("queue.bulkConfirm", { count: String(count) }));
  await waitFor(() => expect(api.approveItem).toHaveBeenCalledTimes(count));
}

describe("QueuePage bulk approve", () => {
  const cards = () => [
    rated("sure", 1),
    rated("unsure", 2, { title: "medium" }),
    rated("unrated", 3, {}, { correspondent: "Example Sender" }),
    rated("content", 4, {}, { extracted_content: "Example text" }),
    rated("wipes", 5, {}, { tags: [] }),
    suggestion("old", 1, { document_id: 6, title: "Sample old" }),
  ];

  it("approves only the suggestions rated high in every field", async () => {
    await loadQueue(...cards());
    await bulkApprove(1);

    expect(approvedIds()).toEqual(["sure"]);
  });

  it("approves the others only after opting in, and forgets the opt-in", async () => {
    await loadQueue(...cards());
    click(i18n.t("queue.bulkApprove"));
    const optIn = () => screen.getByLabelText(i18n.t("queue.bulkIncludeRest", { count: "5" }));
    fireEvent.click(optIn());
    click(i18n.t("common.cancel"));
    click(i18n.t("queue.bulkApprove"));
    expect((optIn() as HTMLInputElement).checked).toBe(false);
    click(i18n.t("common.cancel"));

    await bulkApprove(6, { includeRest: 5 });
    expect(approvedIds()).toEqual(["sure", "unsure", "unrated", "content", "wipes", "old"]);
  });

  // Paperless drops the custom fields a PATCH leaves out, and an empty one is cleared.
  it("leaves every suggestion with custom fields to the opt-in", async () => {
    await loadQueue(
      rated("sure", 1),
      rated("filled", 2, { "cf:Reference": "high" }, { custom_fields: { Reference: "A1" } }),
      rated("empty", 3, {}, { custom_fields: { Reference: null } }),
    );
    await bulkApprove(1);

    expect(approvedIds()).toEqual(["sure"]);
  });

  it("locks the cards while a run is going, so no edit is lost", async () => {
    let finish = () => {};
    vi.mocked(api.approveItem).mockReturnValueOnce(
      new Promise(resolve => { finish = () => resolve({} as Awaited<ReturnType<typeof api.approveItem>>); }),
    );
    await loadQueue(rated("a", 1), rated("b", 2));
    const title = screen.getByDisplayValue("Sample b");
    click(i18n.t("queue.bulkApprove"));
    click(i18n.t("queue.bulkConfirm", { count: "2" }));

    await waitFor(() => expect(title.matches(":disabled")).toBe(true));
    const second = within(screen.getAllByRole("tabpanel")[1]);
    fireEvent.click(second.getByText("added"));
    expect(second.queryByText("added")).not.toBeNull();

    finish();
    await waitFor(() => expect(title.matches(":disabled")).toBe(false));
  });

  it("leaves a card the user edited to the opt-in", async () => {
    await loadQueue(rated("sure", 1), rated("edited", 2));
    fireEvent.change(screen.getByDisplayValue("Sample edited"), { target: { value: "Changed" } });
    await bulkApprove(1);

    expect(approvedIds()).toEqual(["sure"]);
  });

  it("leaves a card with clicked tags to the opt-in and drops their mark", async () => {
    await loadQueue(rated("s", 1, { tags: "low" }));
    fireEvent.click(panel().getByText("added"));

    expect(screen.queryByText(i18n.t("queue.confidenceLow"))).toBeNull();
    click(i18n.t("queue.bulkApprove"));
    expect(screen.queryByLabelText(i18n.t("queue.bulkIncludeRest", { count: "1" }))).not.toBeNull();
    expect((screen.getByRole("button", { name: i18n.t("queue.bulkConfirm", { count: "0" }) }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("sends the open tab of a card, not the newest one", async () => {
    await loadQueue(rated("first", 1), rated("second", 1, {}, { created_at: "2030-01-01T05:00:00Z" }));
    fireEvent.click(screen.getAllByRole("tab")[0]);
    await bulkApprove(1);

    expect(approvedIds()).toEqual(["first"]);
  });

  it("keeps going after a failed approval and reports it", async () => {
    vi.mocked(api.approveItem).mockRejectedValueOnce(new Error("example failure"));
    await loadQueue(rated("a", 1), rated("b", 2));
    await bulkApprove(2);

    expect(approvedIds()).toEqual(["a", "b"]);
    expect((await screen.findByText(/example failure/)).textContent).toContain(
      i18n.t("queue.bulkFailed", { count: "1" }),
    );
  });
});

describe("QueuePage uncertain filter", () => {
  const toggle = () => fireEvent.click(screen.getByLabelText(i18n.t("queue.uncertainOnly")));

  it("shows only documents with a suggestion that is not rated high, and limits bulk approve to them", async () => {
    await loadQueue(rated("sure", 1), rated("unsure", 2, { tags: "low" }));
    toggle();

    expect(screen.queryByDisplayValue("Sample sure")).toBeNull();
    expect(screen.queryByDisplayValue("Sample unsure")).not.toBeNull();
    await bulkApprove(1, { includeRest: 1 });
    expect(approvedIds()).toEqual(["unsure"]);
  });

  it("says so when nothing on the page is uncertain", async () => {
    await loadQueue(rated("sure", 1));
    toggle();

    expect(screen.queryByText(i18n.t("queue.noUncertain"))).not.toBeNull();
  });
});

describe("QueuePage confidence markers", () => {
  const low = () => screen.queryByText(i18n.t("queue.confidenceLow"));

  it("marks a low field, shows its quote and drops the mark once the value is changed", async () => {
    await loadQueue(rated("s", 1, { title: "low" }, { evidence_json: JSON.stringify({ title: "Example heading" }) }));
    fireEvent.focus(low()!);
    expect(await screen.findByText("“Example heading”")).toBeTruthy();

    fireEvent.change(screen.getByDisplayValue("Sample s"), { target: { value: "Changed" } });
    expect(low()).toBeNull();
  });

  it("marks a custom field and a value without rating", async () => {
    await loadQueue(rated("s", 1, { "cf:Reference": "low" }, {
      correspondent: "Example Sender",
      custom_fields: { Reference: "A1" },
    }));

    expect(low()).not.toBeNull();
    expect(screen.queryByText(i18n.t("queue.confidenceNone"))).not.toBeNull();
  });

  it("says once that a suggestion without any rating was not assessed", async () => {
    await loadQueue(suggestion("s", 1));

    expect(screen.queryByText(i18n.t("queue.notAssessed"))).not.toBeNull();
    expect(screen.queryByText(i18n.t("queue.confidenceNone"))).toBeNull();
  });
});

describe("QueuePage current tags", () => {
  it("loads them for a new page that has as many items as the last one", async () => {
    await loadQueue(rated("a", 1));
    vi.mocked(api.getQueue).mockResolvedValue({ items: [rated("b", 2)] } as Awaited<ReturnType<typeof api.getQueue>>);
    await approve();

    await waitFor(() => expect(api.getDocumentTags).toHaveBeenCalledWith(2));
  });
});
