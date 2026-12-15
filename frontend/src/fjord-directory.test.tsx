import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { FjordDirectory, childState, hubRevision } from "./fjord-directory";
import { fjordGuide } from "./fjord-guides";
import {
  fjordHubApps,
  installedFjordHubApps,
  type Integration,
} from "./integrations";
const info = (id: string, installed = true) => ({
  id,
  name: id,
  installed,
  port: 8123,
  icon_path: null,
  permissions: { updates: false, app_data: false },
});
const fixture = (): Integration => ({
  id: "fjord",
  name: "Hub North",
  baseUrl: "https://192.0.2.1:8888",
  allowHttp: false,
  enabled: true,
  tokenConfigured: true,
  lastSuccessfulSync: null,
  nextSync: 0,
  snapshot: {
    status: "online",
    capabilities: ["docker.resources.read"],
    apps: [
      {
        id: "fjorddrop",
        name: "FjordDrop",
        container_count: 2,
        running_count: 0,
      },
      {
        id: "fjordseed",
        name: "FjordSeed",
        container_count: 1,
        running_count: 1,
      },
    ],
    app_info: {
      fjordhub: info("fjordhub"),
      fjordseed: info("fjordseed"),
      fjordbudget: info("fjordbudget", false),
    },
  },
});
function render(row: Integration) {
  return renderToStaticMarkup(
    <FjordDirectory
      row={row}
      apps={fjordHubApps(row)}
      installed={installedFjordHubApps(row)}
    />,
  );
}
describe("FjordHub directory", () => {
  it("distinguishes an installed group without app-info, a catalog entry and the parent", () => {
    const row = fixture();
    const html = render(row);
    expect(html.match(/data-fjord-app=/g)).toHaveLength(3);
    expect(html).toContain('data-fjord-app="fjorddrop"');
    expect(html).toContain('data-fjord-app="fjordbudget"');
    expect(html).not.toContain('data-fjord-app="fjordhub"');
    expect(html).not.toContain('data-fjord-app="fjordflix"');
    expect(installedFjordHubApps(row).map((app) => app.id)).toEqual([
      "fjorddrop",
      "fjordseed",
      "fjordhub",
    ]);
  });
  it("does not revive a removed app or its previous port from stale metadata", () => {
    const row = fixture();
    row.snapshot.app_info_stale = true;
    row.snapshot.app_info = {
      fjordseed: info("fjordseed", false),
      fjordvpn: info("fjordvpn"),
    };
    const apps = installedFjordHubApps(row);
    expect(apps.map((item) => item.id)).toEqual(["fjorddrop", "fjordseed"]);
    expect(render(row)).not.toContain("fjordvpn");
    expect(render(row)).not.toContain(":8123");
  });
  it("retains a dated read-only snapshot during outage and omits invalid IDs", () => {
    const row = fixture();
    row.snapshot.stale = true;
    row.snapshot.status = "timeout";
    row.lastSuccessfulSync = "2026-01-02T12:23:00Z";
    row.snapshot.apps?.push({ id: "../test", name: "Invalid" });
    const html = render(row);
    expect(html).toContain("2026");
    expect(html).not.toContain("Invalid");
    expect(html).toContain('rel="noopener noreferrer"');
  });
  it("does not infer running status when there are no measurements", () => {
    expect(childState({ container_count: 1, running_count: 0 }, true)).toBe(
      "stopped",
    );
    expect(childState({ container_count: 2, running_count: 1 }, true)).toBe(
      "running",
    );
    expect(childState({ container_count: 0, running_count: 0 }, true)).toBe(
      "unknown",
    );
    expect(childState({ running_count: 1 }, false)).toBe("catalog");
    expect(childState({ container_count: 2, running_count: 3 }, true)).toBe(
      "unknown",
    );
    expect(childState({}, true)).toBe("unknown");
  });
  it("uses the supplied version or current checkout, with a guide only for a recognized app", () => {
    expect(
      hubRevision({ status: "online", version: "0.1.2", revision: "abc1234" }),
    ).toBe("0.1.2");
    expect(hubRevision({ status: "online", revision: "abc1234" })).toContain(
      "abc1234",
    );
    for (const id of [
      "fjordseed",
      "fjordvpn",
      "fjorddrop",
      "fjordflix",
      "fjordcasino",
      "fjord3d",
      "fjordbudget",
      "fjordlens",
      "fjordmail",
      "fjordparcel",
      "orbitmap",
      "urban-explorer",
    ]) {
      expect(fjordGuide(id)?.every(Boolean)).toBe(true);
    }
    expect(fjordGuide("unidentified")).toBeFalsy();
  });
});
import { requireUpdateView } from "./fjordhub-updates";
it("treats a malformed update response as a failed check, preserving the app page", () => {
  const value = { app_info: {}, app_info_stale: true, updates: {} };
  expect(requireUpdateView(value)).toBe(value);
  for (const candidate of [
    undefined,
    [],
    { ...value, updates: null },
    { ...value, app_info: { missing: null } },
  ])
    expect(() =>
      requireUpdateView(candidate as unknown as typeof value),
    ).toThrow();
});
