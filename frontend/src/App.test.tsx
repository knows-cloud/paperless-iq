/** The contracts nav entry follows the module switch and the queue permissions. */
import { screen } from "@testing-library/react";
import i18n from "i18next";
import { beforeEach, describe, expect, it, vi } from "vitest";
import App from "./App";
import { api, type UserPermissions } from "./api";
import { renderPage } from "./test/render";

vi.mock("./api", () => ({
  api: { getMe: vi.fn(), getMyPermissions: vi.fn(), getStatus: vi.fn(), getVersion: vi.fn() },
  clearStoredToken: vi.fn(),
}));

const permissions = (override: Partial<UserPermissions>): UserPermissions => ({
  username: "reviewer", ng_admin: false, can_access: true, can_view_queue: false, can_approve: false,
  can_analyze: false, can_discover: false, can_settings: false, can_groom: false, can_firefly: false,
  ...override,
});

beforeEach(() => {
  window.location.hash = "";
  vi.mocked(api.getMe).mockResolvedValue({ user: "reviewer", auth_required: true });
  vi.mocked(api.getStatus).mockReturnValue(new Promise(() => {}));
  vi.mocked(api.getVersion).mockReturnValue(new Promise(() => {}));
});

/** The nav entries once the permissions have arrived. */
async function nav(override: Partial<UserPermissions>) {
  vi.mocked(api.getMyPermissions).mockResolvedValue(permissions({ can_access: true, ...override }));
  renderPage(<App />);
  await screen.findByRole("link", { name: i18n.t("nav.audit") });
  return screen.queryByRole("link", { name: i18n.t("nav.contracts") });
}

describe("contracts nav entry", () => {
  it.each(["can_view_queue", "can_approve"] as const)("is shown with %s and the module on", async perm => {
    expect(await nav({ [perm]: true, contracts_enabled: true })).not.toBeNull();
  });

  it("is hidden with the module off", async () => {
    expect(await nav({ can_approve: true, contracts_enabled: false })).toBeNull();
  });

  it("is hidden without a queue permission", async () => {
    expect(await nav({ contracts_enabled: true })).toBeNull();
  });
});
