import { describe, expect, it } from "vitest";
import { buildHubEntries, themedAppUrl } from "./hub-home";
import type { AppInfo } from "./contracts";
import type { CatalogApp } from "./phase2-types";
import type { Integration } from "./integrations";

it("passes only the selected theme to independent MediaHub apps without losing their URL", () => {
  const url = new URL(
    themedAppUrl(
      "https://seed.example/app?view=rss#feeds",
      "org.mediahub.seedbox",
      "edge-signal",
    ),
  );
  expect(url.origin).toBe("https://seed.example");
  expect(url.pathname).toBe("/app");
  expect(url.searchParams.get("view")).toBe("rss");
  expect(url.searchParams.get("mediahub_theme")).toBe("edge-signal");
  expect(url.hash).toBe("#feeds");
  expect(
    themedAppUrl("https://plex.example/", "org.mediahub.plex", "soft-orbit"),
  ).toBe("https://plex.example/");
  expect(
    themedAppUrl("javascript:alert(1)", "org.mediahub.seedbox", "soft-orbit"),
  ).toBe("javascript:alert(1)");
});

const catalog = [
  "seedbox",
  "plex",
  "jellyfin",
  "cloudflared",
  "fjordhub",
  "windows-share",
].map((id) => ({
  id: `org.mediahub.${id}`,
  availability: "available",
})) as CatalogApp[];
const seedbox: AppInfo = {
  id: "seedbox-real",
  packageId: "org.mediahub.seedbox",
  name: "Seedbox",
  version: "1",
  state: "running",
  isMock: false,
  detailPath: "/apps/seedbox-real",
  health: {
    status: "healthy",
    summary: "VPN connected",
    lastChecked: "",
    checks: [],
  },
};
const integration: Integration = {
  id: "fjordhub-one",
  name: "FjordHub",
  enabled: true,
  baseUrl: "http://fjordhub.example",
  allowHttp: true,
  tokenConfigured: true,
  snapshot: {
    status: "online",
    apps: [{ id: "fjordflix", name: "FjordFlix", running_count: 1 }],
  },
  lastSuccessfulSync: null,
  nextSync: 0,
};
const input = {
  catalog,
  apps: [] as AppInfo[],
  integrations: [] as Integration[],
  deployment: null,
};

it("recognizes managed MediaSeed as the installed Seedbox without an external address", () => {
  const managed = {
    ...seedbox,
    id: "managed-seed",
    packageId: "org.mediahub.mediaseed",
    name: "MediaSeed",
    removable: true,
  };
  const entry = buildHubEntries({ ...input, apps: [managed] }).find(
    (row) => row.id === "org.mediahub.seedbox",
  );
  expect(entry).toMatchObject({
    name: "MediaSeed",
    configured: true,
    path: managed.detailPath,
    settingsPath: "/app-settings/org.mediahub.mediaseed",
    removableApp: managed,
  });
  expect(entry?.statusLabel).not.toBe("Not set up");
});

describe("primary MediaHub app hub", () => {
  it("opens a saved external address and keeps app settings accessible", () => {
    const entries = buildHubEntries({
      ...input,
      apps: [{ ...seedbox, externalUrl: "https://seed.example.com" }],
    });
    expect(
      entries.find((entry) => entry.id === seedbox.packageId),
    ).toMatchObject({
      path: "https://seed.example.com/",
      external: true,
      settingsPath: "/app-settings/org.mediahub.seedbox",
    });
  });
  it("adds the separate MediaVPN app without claiming tunnel health", () => {
    const entries = buildHubEntries({
      ...input,
      mediavpn: {
        configured: true,
        available: true,
        url: "http://192.168.1.111:18802",
      },
    });
    expect(
      entries.find((entry) => entry.id === "org.mediahub.mediavpn"),
    ).toMatchObject({
      name: "MediaVPN",
      path: "http://192.168.1.111:18802/",
      external: true,
      configured: true,
      statusLabel: "App available",
    });
    expect(
      buildHubEntries({
        ...input,
        mediavpn: {
          configured: true,
          available: true,
          url: "http://192.168.1.111:18802",
        },
        mediavpnError: "Offline",
      }).find((entry) => entry.name === "MediaVPN")?.status,
    ).toBe("unknown");
    expect(
      buildHubEntries({
        ...input,
        mediavpn: {
          configured: true,
          available: true,
          url: "javascript:alert(1)",
        },
      }).find((entry) => entry.name === "MediaVPN"),
    ).toMatchObject({ configured: false, path: "/store/mediavpn" });
  });
  it("opens the separate MediaSeed instead of the old Seedbox wizard", () => {
    const entries = buildHubEntries({
      ...input,
      mediaseed: {
        configured: true,
        available: true,
        url: "http://192.168.1.111:18800",
      },
    });
    expect(
      entries.find((entry) => entry.id === "org.mediahub.seedbox"),
    ).toMatchObject({
      name: "MediaSeed",
      path: "http://192.168.1.111:18800/",
      configured: true,
      external: true,
      action: "Open app",
      statusLabel: "App available",
    });
  });
  it("keeps the configured app link without inventing healthy status on failed refresh", () => {
    const entries = buildHubEntries({
      ...input,
      mediaseed: {
        configured: true,
        available: true,
        url: "http://192.168.1.111:18800",
      },
      mediaseedError: "Offline",
    });
    expect(
      entries.find((entry) => entry.id === "org.mediahub.seedbox"),
    ).toMatchObject({
      external: true,
      status: "unknown",
      statusLabel: "Status unavailable",
      action: "Open app",
    });
    expect(
      buildHubEntries({
        ...input,
        mediaseed: {
          configured: true,
          available: false,
          url: "javascript:alert(1)",
        },
      }).find((entry) => entry.id === "org.mediahub.seedbox")?.external,
    ).toBeUndefined();
  });
  it("exposes the supported MediaHub apps with real setup paths before installation", () => {
    const entries = buildHubEntries(input);
    expect(entries).toHaveLength(5);
    expect(entries.find((entry) => entry.name === "MediaVPN")).toMatchObject({
      configured: false,
      path: "/store/mediavpn",
      action: "Set up",
    });
    expect(
      entries.every(
        (entry) => !entry.configured && entry.statusLabel === "Not set up",
      ),
    ).toBe(true);
    expect(entries.find((entry) => entry.name === "MediaSeed")?.path).toBe(
      "/store/mediaseed",
    );
    expect(entries.find((entry) => entry.name === "Jellyfin")?.path).toBe(
      "/apps/install/jellyfin",
    );
    expect(
      entries.find((entry) => entry.name === "Cloudflare"),
    ).toBeUndefined();
  });
  it("uses live registry paths and health and does not treat mock apps as installed", () => {
    const entries = buildHubEntries({
      ...input,
      apps: [
        seedbox,
        {
          ...seedbox,
          id: "plex-mock",
          packageId: "org.mediahub.plex",
          isMock: true,
        },
      ],
    });
    expect(entries[0]).toMatchObject({
      name: "MediaSeed",
      configured: true,
      path: "/apps/seedbox-real",
      status: "healthy",
    });
    expect(entries.find((entry) => entry.name === "Plex")?.configured).toBe(
      false,
    );
  });
  it("keeps FjordHub as one peer app and its child apps inside FjordHub", () => {
    const entries = buildHubEntries({ ...input, integrations: [integration] });
    expect(entries).toHaveLength(5);
    expect(entries.find((entry) => entry.name === "FjordHub")).toMatchObject({
      configured: true,
      path: "/integrations/fjordhub-one",
      status: "healthy",
      statusLabel: "Connected",
    });
    expect(entries.some((entry) => entry.name === "FjordFlix")).toBe(false);
    expect(
      buildHubEntries({
        ...input,
        integrations: [{ ...integration, enabled: false }],
      }).find((entry) => entry.name === "FjordHub")?.configured,
    ).toBe(false);
  });
  it("does not turn failed or stale refreshes into healthy or uninstalled claims", () => {
    const entries = buildHubEntries({
      ...input,
      apps: [seedbox],
      appsError: "Offline",
      integrations: [integration],
    });
    expect(entries.find((entry) => entry.name === "MediaSeed")).toMatchObject({
      configured: true,
      status: "unknown",
      statusLabel: "Status unavailable",
      path: "/apps/seedbox-real",
    });
    expect(entries.find((entry) => entry.name === "Plex")).toMatchObject({
      statusLabel: "Status unavailable",
      action: "View setup",
    });
    expect(
      buildHubEntries({
        ...input,
        integrations: [
          { ...integration, snapshot: { status: "online", stale: true } },
        ],
      }).find((entry) => entry.name === "FjordHub")?.status,
    ).toBe("unknown");
  });
  it("respects deployment removal and does not publish retired catalog apps", () => {
    const entries = buildHubEntries({
      ...input,
      catalog: [
        ...catalog,
        {
          id: "org.mediahub.radarr",
          availability: "development",
        } as CatalogApp,
      ],
      deployment: { state: "succeeded", uninstall: { state: "removed" } },
    });
    expect(entries).toHaveLength(5);
    expect(entries.find((entry) => entry.name === "FjordHub")?.configured).toBe(
      false,
    );
    expect(
      buildHubEntries({ ...input, deployment: { state: "succeeded" } }).find(
        (entry) => entry.name === "FjordHub",
      ),
    ).toMatchObject({
      configured: true,
      action: "Complete setup",
      statusLabel: "Complete setup",
    });
  });
});

describe("home card removal capability", () => {
  it("offers removal only for an actual supported installation", () => {
    const statuses = {
      mediaseed: {
        configured: true,
        available: true,
        url: "https://seed.example",
      },
      mediavpn: {
        configured: true,
        available: true,
        url: "https://vpn.example",
      },
    };
    const managed = ["mediaseed", "mediavpn"].map((id) => ({
      ...seedbox,
      id: `managed-${id}`,
      name: id,
      packageId: `org.mediahub.${id}`,
      removable: true,
    }));
    const entries = buildHubEntries({ ...input, ...statuses, apps: managed });
    expect(
      entries
        .filter((entry) => entry.removableApp)
        .map((entry) => entry.removableApp?.id)
        .sort(),
    ).toEqual(["managed-mediaseed", "managed-mediavpn"]);
    expect(
      buildHubEntries({ ...input, ...statuses }).every(
        (entry) => !entry.removableApp,
      ),
    ).toBe(true);
    expect(
      buildHubEntries({
        ...input,
        ...statuses,
        apps: managed.map((app) => ({ ...app, isMock: true })),
      }).every((entry) => !entry.removableApp),
    ).toBe(true);
    expect(
      buildHubEntries({
        ...input,
        apps: [{ ...seedbox, removable: true }],
      }).find((entry) => entry.id === seedbox.packageId)?.removableApp?.id,
    ).toBe(seedbox.id);
  });
});

it("passes the explicit Light choice only to a first-party app", () => {
  const url = new URL(
    themedAppUrl(
      "https://example.test/open?a=1",
      "org.mediahub.mediaseed",
      "midnight-glass",
      "light",
    ),
  );
  expect(url.searchParams.get("mediahub_mode")).toBe("light");
  expect(url.searchParams.get("a")).toBe("1");
});

it("opens the installed Plex server and uses its own installation settings path", () => {
  const entries = buildHubEntries({
    catalog,
    apps: [
      {
        ...seedbox,
        id: "plex-installation-unique",
        packageId: "org.mediahub.plex",
        detailPath: "/apps/plex-installation-unique",
        externalUrl: "https://plex.example.com",
      },
    ],
    integrations: [],
    deployment: null,
  });
  expect(entries.find((entry) => entry.name === "Plex")).toMatchObject({
    path: "https://plex.example.com/web/index.html",
    settingsPath: "/apps/plex-installation-unique",
  });
});

it("includes other installed catalog apps with status settings and both addresses", () => {
  const app = {
    ...seedbox,
    id: "radarr-runtime",
    packageId: "org.mediahub.radarr",
    localUrl: "http://192.168.1.20:7878",
    externalUrl: "https://radarr.example.com",
    startedAt: "2026-10-15T00:00:00Z",
    running: true,
  };
  const entries = buildHubEntries({
    ...input,
    catalog: [
      ...catalog,
      {
        id: app.packageId,
        name: "Radarr",
        description: "Movies",
        category: "Media",
        availability: "available",
      } as CatalogApp,
    ],
    apps: [app],
  });
  expect(entries.find((entry) => entry.id === app.packageId)).toMatchObject({
    name: "Radarr",
    settingsPath: "/app-settings/org.mediahub.radarr",
    localUrl: app.localUrl,
    externalUrl: app.externalUrl,
    startedAt: app.startedAt,
    running: true,
  });
});

it("shows a recently observed stopped app as not running instead of critical", () => {
  const app = {
    ...seedbox,
    running: false,
    observedAt: Date.now() / 1000,
    health: { ...seedbox.health, status: "unhealthy" as const },
    controls: { actions: ["start", "stop"], logs: true, updateCheck: true },
  };
  expect(
    buildHubEntries({ ...input, apps: [app] }).find(
      (row) => row.id === seedbox.packageId,
    ),
  ).toMatchObject({
    status: "stopped",
    statusLabel: "Not running",
    canStart: true,
  });
  expect(
    buildHubEntries({ ...input, apps: [{ ...app, running: true }] }).find(
      (row) => row.id === seedbox.packageId,
    )?.statusLabel,
  ).not.toBe("Not running");
  expect(
    buildHubEntries({ ...input, apps: [{ ...app, observedAt: 1 }] }).find(
      (row) => row.id === seedbox.packageId,
    )?.statusLabel,
  ).not.toBe("Not running");
});

describe("installed app address fallback", () => {
  it.each(["plex", "jellyfin", "mediaseed", "mediavpn"])(
    "opens %s directly on its local IP without a domain or separate status",
    (id) => {
      const app = {
        ...seedbox,
        packageId: `org.mediahub.${id}`,
        localUrl: "http://192.168.1.20:8096",
        externalUrl: undefined,
      };
      const entry = buildHubEntries({ ...input, apps: [app] }).find(
        (row) =>
          row.id ===
          (id === "mediaseed" ? "org.mediahub.seedbox" : app.packageId),
      );
      expect(entry).toMatchObject({
        configured: true,
        external: true,
        action: "Open app",
        path: app.localUrl + (id === "plex" ? "/web/index.html" : "/"),
      });
    },
  );

  it.each([
    undefined,
    "",
    "javascript:alert(1)",
    "https://user:password@example.com",
  ])(
    "falls back to the local IP when the external address is %s",
    (externalUrl) => {
      const app = {
        ...seedbox,
        packageId: "org.mediahub.jellyfin",
        localUrl: "http://192.168.1.20:8096/",
        externalUrl,
      };
      expect(
        buildHubEntries({ ...input, apps: [app] }).find(
          (row) => row.id === app.packageId,
        ),
      ).toMatchObject({ path: app.localUrl, external: true });
    },
  );

  it("prefers the configured domain and preserves Plex's existing web path", () => {
    const app = {
      ...seedbox,
      packageId: "org.mediahub.plex",
      localUrl: "http://192.168.1.20:32400",
      externalUrl: "https://plex.example/web/index.html?view=home",
    };
    expect(
      buildHubEntries({ ...input, apps: [app] }).find(
        (row) => row.id === app.packageId,
      ),
    ).toMatchObject({ path: app.externalUrl, external: true });
  });

  it("keeps setup available when neither address is valid", () => {
    const app = {
      ...seedbox,
      localUrl: "javascript:alert(1)",
      externalUrl: "invalid",
    };
    expect(
      buildHubEntries({ ...input, apps: [app] }).find(
        (row) => row.id === app.packageId,
      ),
    ).toMatchObject({ path: app.detailPath, external: undefined });
  });
});

it("shows the registered GPU extension only under its installed Plex parent", () => {
  const id = "org.mediahub.plex-gpu-transcoder";
  const gpu = { ...seedbox, id: "gpu-real", packageId: id };
  const plex = { ...seedbox, id: "plex-real", packageId: "org.mediahub.plex" };
  for (const apps of [[], [gpu], [plex], [plex, gpu]]) {
    const entries = buildHubEntries({ ...input, apps });
    expect(entries.some((entry) => entry.id === id)).toBe(false);
    expect(entries.find((entry) => entry.id === plex.packageId)?.extensionPath)
      .toBe(apps.includes(gpu) && apps.includes(plex) ? "/apps/gpu-real" : undefined);
  }
});

it("reports stopped Jellyfin even if its old health still says healthy", () => {
  const jellyfin = {
    ...seedbox,
    id: "installed-jellyfin",
    packageId: "org.mediahub.jellyfin",
    name: "Jellyfin",
    detailPath: "/apps/installed-jellyfin",
    localUrl: "https://jellyfin.example",
    running: false,
    observedAt: Date.now() / 1000,
  };
  const entry = (app: AppInfo) => buildHubEntries({ ...input, apps: [app] })
    .find((item) => item.id === jellyfin.packageId);
  expect(entry(jellyfin)).toMatchObject({
    statusLabel: "Stopped", path: jellyfin.detailPath, external: false, running: false,
  });
  expect(entry({ ...jellyfin, observedAt: 1 })).toMatchObject({
    status: "unknown", running: null,
  });
});

it("separates MediaSeed web availability, torrent reads and VPN readiness", () => {
  const seed = (clientAvailable: boolean | null, downloadsEnabled = true) =>
    buildHubEntries({
      ...input,
      mediaseed: { url: "https://seed.example", configured: true, available: true, clientAvailable, downloadsEnabled },
    }).find((entry) => entry.id === "org.mediahub.seedbox");
  expect(seed(false)).toMatchObject({ status: "degraded", running: true, statusLabel: "qBittorrent unavailable" });
  expect(seed(false)?.statusDetail).toContain("VPN");
  expect(seed(true, false)?.statusLabel).toBe("Downloads blocked");
  expect(seed(null)?.status).toBe("unknown");
  expect(seed(true)?.statusLabel).toBe("Ready");
});
