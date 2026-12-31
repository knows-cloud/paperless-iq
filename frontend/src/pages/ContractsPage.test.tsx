/** Contract review: what accepting sends, the tag notice, conflicts, read-only, backfill. */
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import i18n from "i18next";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { api, ApiError, type ContractProposal, type ContractProposedField } from "../api";
import { renderPage } from "../test/render";
import ContractsPage from "./ContractsPage";

vi.mock("../api", async original => ({
  ApiError: (await original<typeof import("../api")>()).ApiError,
  api: {
    getStatus: vi.fn(),
    getContractBackfill: vi.fn(),
    startContractBackfill: vi.fn(),
    cancelContractBackfill: vi.fn(),
    getContractProposals: vi.fn(),
    acceptContractProposal: vi.fn(),
    rejectContractProposal: vi.fn(),
  },
}));

const field = (override: Partial<ContractProposedField>): ContractProposedField => ({
  state: "value", value: null, quote: "", source_document_id: 2, reason: null, stated: null, ...override,
});

const proposal = (override: Partial<ContractProposal> = {}): ContractProposal => ({
  id: 1,
  document_id: 2,
  correspondent_name: "Example Insurance",
  document_titles: { 2: "Sample policy", 3: "Sample letter" },
  fields: {
    Vertragsende: field({ value: "2999-12-31", quote: "ends on 31.12.2999" }),
    Kündigungsfrist: field({ state: "uncertain", reason: "not_proven", source_document_id: 3 }),
    Vertragsnummer: field({ value: "X-1" }),
    Vertragsstatus: field({ state: "owned", source_document_id: null }),
  },
  current: { Vertragsende: "2998-01-31", Vertragsstatus: "aktiv" },
  flags: [],
  status: "pending",
  error: null,
  decided_at: null,
  decided_by: null,
  ...override,
});

const page = (...items: ContractProposal[]) => ({ items, total: items.length, page: 1, page_size: 20 });

beforeEach(() => {
  vi.mocked(api.getStatus).mockResolvedValue(
    { paperless_url: "http://paperless.example.com/" } as Awaited<ReturnType<typeof api.getStatus>>,
  );
  vi.mocked(api.getContractBackfill).mockResolvedValue(
    { state: "idle", total: 0, done: 0, failed: 0, pending: 4, without_term: 0 },
  );
  vi.mocked(api.getContractProposals).mockResolvedValue(page(proposal()));
  vi.mocked(api.acceptContractProposal).mockResolvedValue({});
  vi.mocked(api.rejectContractProposal).mockResolvedValue({});
});

async function open(canApprove = true) {
  renderPage(<ContractsPage enabled canApprove={canApprove} />);
  return within(await screen.findByRole("region", { name: "Example Insurance X-1" }));
}

const tagNotice = () => screen.queryByText(i18n.t("contracts.review.addsTag", { tag: "Fristen prüfen" }));
const acceptButton = () => screen.getByRole("button", { name: i18n.t("contracts.review.accept") });

async function accept(times = 1) {
  await waitFor(() => expect(acceptButton()).toHaveProperty("disabled", false));
  fireEvent.click(acceptButton());
  await waitFor(() => expect(api.acceptContractProposal).toHaveBeenCalledTimes(times));
  return vi.mocked(api.acceptContractProposal).mock.calls[times - 1];
}

const endDate = () => screen.getByLabelText("Vertragsende");
const type = (input: HTMLElement, value: string) => fireEvent.change(input, { target: { value } });

async function choose(label: string, option: string) {
  const input = screen.getByRole("combobox", { name: label });
  input.focus();
  fireEvent.click(input);
  // By id and text: jsdom lays nothing out, so a dropdown can count as hidden and lose its role names.
  const list = document.getElementById(input.getAttribute("aria-controls")!)!;
  fireEvent.click(await within(list).findByText(option));
}

describe("ContractsPage accept", () => {
  it("sends no edits when nothing was changed, also after changing a value back", async () => {
    const card = await open();
    type(endDate(), "2999-01-01");
    type(endDate(), "2999-12-31");
    fireEvent.click(card.getByRole("button", { name: /Change: Vertragsstatus/ }));

    expect(await accept()).toEqual([1, {}]);
  });

  it("sends only the changed fields, an emptied one as null", async () => {
    const card = await open();
    type(endDate(), "");
    screen.getByText(i18n.t("contracts.review.emptied"));
    fireEvent.click(card.getByRole("button", { name: /Change: Vertragsstatus/ }));
    await choose("Vertragsstatus", "inaktiv");

    expect(await accept()).toEqual([1, { Vertragsende: null, Vertragsstatus: "inaktiv" }]);
  });

  it("says the review tag is added while an uncertain field is empty", async () => {
    await open();
    expect(tagNotice()).not.toBeNull();

    await choose("Kündigungsfrist", "3 Monate");

    expect(tagNotice()).toBeNull();
    expect(await accept()).toEqual([1, { Kündigungsfrist: "3 Monate" }]);
  });

  it("links the target and another source document to Paperless", async () => {
    const card = await open();
    const href = (name: string) => card.getByRole("link", { name }).getAttribute("href");
    await waitFor(() => expect(href("Sample policy")).toBe("http://paperless.example.com/documents/2/details"));
    expect(href("Sample letter")).toBe("http://paperless.example.com/documents/3/details");
  });
});

describe("ContractsPage refusals", () => {
  const conflict = new ApiError("Changed by hand", 409, {
    code: "changed_by_hand", fields: ["Vertragsende"],
  });

  it("names the field changed in Paperless, reloads and then keeps the current value", async () => {
    await open();
    vi.mocked(api.acceptContractProposal).mockRejectedValueOnce(conflict);
    vi.mocked(api.getContractProposals).mockResolvedValue(
      page(proposal({ current: { Vertragsende: "2997-06-30", Vertragsstatus: "aktiv" } })),
    );
    await accept();

    await screen.findByText(i18n.t("contracts.review.conflict", { fields: "Vertragsende" }));
    await waitFor(() => expect(endDate()).toHaveProperty("value", "2997-06-30"));
    expect((await accept(2))[1]).toEqual({ Vertragsende: "2997-06-30" });
  });

  it("never empties a hand-set value that its input cannot show", async () => {
    vi.mocked(api.acceptContractProposal).mockRejectedValueOnce(
      new ApiError("Changed by hand", 409, { code: "changed_by_hand", fields: ["Verlängerung"] }),
    );
    vi.mocked(api.getContractProposals).mockResolvedValue(page(proposal({
      fields: { Verlängerung: field({ value: "12 Monate" }), Vertragsnummer: field({ value: "X-1" }) },
      current: { Verlängerung: "3 Jahre" },
    })));
    await open();
    await accept();

    await screen.findByText(i18n.t("contracts.review.cannotKeep"));
    expect((await accept(2))[1]).toEqual({});
  });

  it("shows another refusal on the card", async () => {
    await open();
    vi.mocked(api.acceptContractProposal).mockRejectedValueOnce(
      new ApiError("The document no longer exists.", 409, "The document no longer exists."),
    );
    await accept();

    await screen.findByText("The document no longer exists.");
  });

  it("points to the failed list when a failed write moved the proposal there", async () => {
    await open();
    vi.mocked(api.acceptContractProposal).mockRejectedValueOnce(new ApiError("Write failed.", 502, "Write failed."));
    vi.mocked(api.getContractProposals).mockResolvedValue(page());
    await accept();

    fireEvent.click(await screen.findByRole("button", { name: i18n.t("contracts.page.showFailed") }));
    await waitFor(() => expect(api.getContractProposals).toHaveBeenLastCalledWith("failed", 1));
  });
});

describe("ContractsPage access", () => {
  it("is read-only without the approve permission", async () => {
    await open(false);

    expect(screen.queryByRole("button", { name: i18n.t("contracts.review.accept") })).toBeNull();
    expect(screen.queryByRole("button", { name: i18n.t("common.reject") })).toBeNull();
    expect(screen.queryByRole("button", { name: i18n.t("contracts.backfill.start") })).toBeNull();
    expect(screen.queryByRole("button", { name: /Change:/ })).toBeNull();
    expect(screen.queryByLabelText("Vertragsende")).toBeNull();
  });

  it("only hints at the settings while the module is off", () => {
    renderPage(<ContractsPage enabled={false} canApprove />);

    screen.getByRole("link", { name: i18n.t("contracts.page.toSettings") });
    expect(api.getContractProposals).not.toHaveBeenCalled();
    expect(api.getContractBackfill).not.toHaveBeenCalled();
  });

  it("rejects without sending values", async () => {
    await open();
    await waitFor(() => expect(acceptButton()).toHaveProperty("disabled", false));
    fireEvent.click(screen.getByRole("button", { name: i18n.t("common.reject") }));

    await waitFor(() => expect(api.rejectContractProposal).toHaveBeenCalledWith(1));
    expect(api.acceptContractProposal).not.toHaveBeenCalled();
  });

  it("starts the backfill only after the confirmation with the number of calls", async () => {
    vi.mocked(api.startContractBackfill).mockResolvedValue(
      { state: "running", total: 4, done: 0, failed: 0, pending: 4, without_term: 0 },
    );
    await open();
    fireEvent.click(await screen.findByRole("button", { name: i18n.t("contracts.backfill.start") }));
    expect(api.startContractBackfill).not.toHaveBeenCalled();

    const dialog = within(await screen.findByRole("dialog"));
    dialog.getByText(i18n.t("contracts.backfill.confirm", { count: 4 }));
    fireEvent.click(dialog.getByRole("button", { name: i18n.t("contracts.backfill.confirmBtn") }));

    await waitFor(() => expect(api.startContractBackfill).toHaveBeenCalledOnce());
  });
});
