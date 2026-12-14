import { expect, it } from "vitest";
import { packageReadiness, setupPath } from "./app-readiness";
import type { AppInfo } from "./contracts";

it("limits legacy installation links to known apps and real installation IDs", () => {
  const plex = {
    id: "installed-1",
    packageId: "org.mediahub.plex",
    isMock: false,
  } as AppInfo;
  expect(setupPath("plex")).toBe("/apps/install/plex");
  expect(setupPath("org.mediahub.plex")).toBe("/apps/install/plex");
  expect(setupPath(plex.id, [plex])).toBe("/apps/install/plex");
  expect(setupPath("jellyfin")).toBe("/apps/install/jellyfin");
  expect(setupPath("seedbox")).toBe("/apps/install/seedbox");
  expect(setupPath(plex.id, [{ ...plex, isMock: true }])).toBeNull();
  expect(setupPath("unknown")).toBeNull();
});

it("keeps install, runtime and contact independent", () => {
  const data = {
    available: true,
    state: "succeeded",
    url: "https://app.example",
  };
  expect(packageReadiness(data)).toMatchObject({
    installed: true,
    status: "unknown",
  });
  expect(packageReadiness({ ...data, installed: false }).installed).toBe(false);
  expect(
    packageReadiness({ ...data, running: false, ready: true }).status,
  ).toBe("stopped");
  expect(
    packageReadiness({ ...data, running: true, ready: false }).status,
  ).toBe("degraded");
  const ready = { ...data, running: true, ready: true };
  expect(packageReadiness(ready).label).toBe("Ready");
  expect(packageReadiness(ready, true).status).toBe("unknown");
  expect(packageReadiness({ ...ready, state: "running" }).label).toBe(
    "Installation in progress",
  );
  expect(
    packageReadiness({ ...ready, state: "failed", installed: true }).status,
  ).toBe("healthy");
});
