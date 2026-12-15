import { describe, expect, it, vi } from "vitest";
import type { api } from "./api";
import {
  causeLines,
  classifyApp,
  createHealthStore,
  settingsLink,
} from "./health-checks";
import { results } from "./health-report";
import { reviewEligible } from "./maintenance-review";

function app(name: string, state: string, running?: boolean) {
  return {
    id: name,
    packageId: "org.mediahub." + name,
    name,
    state: "active",
    running,
    health: {
      status: state as "healthy",
      checks: [
        { name: "Docker", message: "Host offline.", status: "degraded" },
        { name: "Agent", message: "Host offline", status: "degraded" },
      ],
      lastChecked: "2026-12-10T10:00:00Z",
      summary: "offline",
    },
  };
}

describe("Healthcheck", () => {
  it("distinguishes confirmed stopped state from missing contact and folds repeated causes", () => {
    expect(classifyApp(app("x", "unknown", false))).toBe("stopped");
    expect(classifyApp(app("x", "unknown"))).toBe("unavailable");
    expect(classifyApp({ ...app("x", "unknown", false), failed: true })).toBe(
      "unavailable",
    );
    expect(causeLines(app("x", "degraded"))).toEqual(["Host offline."]);
    expect(
      settingsLink({
        ...app("fjordhub", "unknown"),
        detailPath: "https://other.invalid",
      }),
    ).toBe("/settings?section=Integrations");
  });
  it("keeps other results on one failed or recovered check and never starts cleanup", async () => {
    const read = vi.fn(async (path: string) => {
      if (path === "/apps")
        return [app("media one", "unknown", false), app("plex", "degraded")];
      if (path === "/storage/locations")
        return [
          { id: "scratch", name: "Media", exists: true, readable: false },
        ];
      if (path === "/runtime") return { connected: true };
      if (path === "/health") return { status: "healthy", version: "0.1.0" };
      if (path === "/apps?only=media%20one") throw new Error("offline");
      return [];
    });
    const session = createHealthStore(read as typeof api);
    await session.run("all");
    const original = session.getSnapshot();
    const first = original.apps![0];
    expect(read).toHaveBeenCalledTimes(4);
    read.mockClear();
    await Promise.all([
      session.run({ type: "apps", item: first }),
      session.run("all"),
    ]);
    expect(read.mock.calls).toEqual([["/apps?only=media%20one"]]);
    const next = session.getSnapshot();
    expect(next.apps![1]).toBe(original.apps![1]);
    expect(next.storage).toBe(original.storage);
    const items = results(next, false);
    expect(items.find((row) => row.title === first.name)?.kind).toBe(
      "unavailable",
    );
    expect(items.find((row) => row.title === "Media")?.link).toBe(
      "/settings?section=Storage",
    );
  });
  it("keeps the responding applications when another adapter fails", async () => {
    const read = vi.fn(async (path: string) => {
      if (path === "/apps?include_health=false")
        return [app("a", "unknown"), app("b", "unknown")];
      if (path === "/apps?only=a") return [app("a", "degraded")];
      throw new Error("no reply");
    });
    const session = createHealthStore(read as typeof api);
    await session.run("all");
    const seen = session.getSnapshot();
    expect(seen.apps!.map(classifyApp)).toEqual(["degraded", "unavailable"]);
    expect(seen.errors.core).toBe(true);
    expect(seen.errors.storage).toBe(true);
    expect(seen.ready).toBe(true);
  });
  it("excludes every image with a protection from the explicit cleanup count", () => {
    const record = {
      component: "vpn-relay",
      id: "id",
      tags: ["a"],
      sourceFingerprint: "a",
      references: ["stopped:abc"],
    };
    expect(
      reviewEligible({
        checkedAt: 1,
        revision: "a",
        images: [record, { ...record, references: [] }],
        packageCount: 3,
        stagingCount: 1,
        cacheBytes: 1,
        hasHelperLedger: true,
      }),
    ).toBe(5);
  });
});
