/** The gap list: asked for only once opened, one table per reason. */
import { fireEvent, screen, within } from "@testing-library/react";
import i18n from "i18next";
import { describe, expect, it, vi } from "vitest";
import { api } from "../../api";
import { renderPage } from "../../test/render";
import { GapsPanel } from "./GapsPanel";

vi.mock("../../api", () => ({ api: { getContractGaps: vi.fn() } }));

describe("GapsPanel", () => {
  it("loads on the first click and lists each reason", async () => {
    vi.mocked(api.getContractGaps).mockResolvedValue({
      currency: "EUR",
      no_document: [{ name: "Sample Gym", frequency: "monthly", amount: "10.00", last: "2999-01-15" }],
      no_correspondent: [],
    });
    renderPage(<GapsPanel />);
    expect(api.getContractGaps).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: i18n.t("contracts.gaps.title") }));

    const table = await screen.findByRole("table", { name: i18n.t("contracts.gaps.noDocument") });
    within(table).getByText("Sample Gym");
    within(table).getByText(i18n.t("firefly.planning.freq.monthly"));
    within(table).getByText(new Date(2999, 0, 15).toLocaleDateString(i18n.language));
    screen.getByText(i18n.t("contracts.gaps.none"));
    expect(screen.queryByRole("table", { name: i18n.t("contracts.gaps.noCorrespondent") })).toBeNull();
  });
});
