import { clientHelp, packageReadiness } from "./app-readiness";
import type { PackageStatus } from "./app-package";
import { usePageSnapshot } from "./use-service-snapshot";
import { StopAppButton } from "./app-controls";
import { useHomeNavigation, type HomeView } from "./home-navigation";
import { useCallback, useEffect } from "react";
import { Link } from "react-router-dom";
import { Search, Settings2 } from "lucide-react";
import { AppUninstall } from "./app-uninstall";
import type { AppInfo, InstalledAppInfo } from "./contracts";
import type { CatalogApp } from "./phase2-types";
import type { Integration } from "./integrations";
import {
  isFjordHubInstalled,
  type FjordHubInstallation,
} from "./fjordhub-status";
import { externalLabel, HubAppCard } from "./hub-frame";
import { appStatusLabel } from "./seedbox-status";
import { t } from "./i18n";
import "./hub-home.css";
import { AppAddressLinks, AppUptime, safeAppUrl } from "./app-uptime";
import { useAppearance, type ThemeStyle, type Appearance } from "./appearance";

export function themedAppUrl(
  path: string,
  packageId: string,
  style: ThemeStyle,
  mode?: Appearance["mode"],
) {
  if (
    ![
      "org.mediahub.seedbox",
      "org.mediahub.mediaseed",
      "org.mediahub.mediavpn",
    ].includes(packageId)
  )
    return path;
  try {
    const url = new URL(path);
    if (!["http:", "https:"].includes(url.protocol)) return path;
    url.searchParams.set("mediahub_theme", style);
    if (mode === "light") url.searchParams.set("mediahub_mode", "light");
    else url.searchParams.delete("mediahub_mode");
    return url.href;
  } catch {
    return path;
  }
}

const hubApps = {
  "org.mediahub.seedbox": {
    name: "MediaSeed",
    description: "Torrents, VPN and automatic feeds.",
    setup: "/store/mediaseed",
    category: "Downloads",
  },
  "org.mediahub.plex": {
    name: "Plex",
    description: "Your media library and streaming server.",
    setup: "/apps/install/plex",
    category: "Media",
  },
  "org.mediahub.jellyfin": {
    name: "Jellyfin",
    description: "Movies, series and music on your own server.",
    setup: "/apps/install/jellyfin",
    category: "Media",
  },
  "org.mediahub.fjordhub": {
    name: "FjordHub",
    description: "Connect FjordHub and manage its own apps from here.",
    setup: "/store/fjordhub",
    category: "Apps",
  },
  "org.mediahub.windows-share": {
    name: "Windows access",
    description: "Open your shared media folders in Windows Explorer.",
    setup: "/store/windows-share",
    category: "Storage",
  },
} as const;

export type HubEntry = {
  id: string;
  name: string;
  description: string;
  category: string;
  path: string;
  configured: boolean;
  status: string;
  statusLabel: string;
  statusDetail?: string;
  action: string;
  external?: boolean;
  settingsPath?: string;
  removableApp?: InstalledAppInfo;
  extensionPath?: string;
  runtimeAppId?: string;
  canStop?: boolean;
  canStart?: boolean;
  localUrl?: string | null;
  externalUrl?: string | null;
  startedAt?: string | null;
  running?: boolean | null;
  observedAt?: number;
};

export type MediaSeedStatus = {
  configured: boolean;
  available: boolean;
  url: string | null;
  preview?: boolean;
  clientAvailable?: boolean | null;
  downloadsEnabled?: boolean;
  openUrl?: string | null;
};

/** A catalog entry is a setup option until the live registry confirms it. */
export function buildHubEntries({
  catalog,
  apps,
  appsError = "",
  integrations,
  integrationsError = "",
  deployment,
  deploymentError = "",
  mediaseed,
  mediaseedError = "",
  mediavpn,
  mediavpnError = "",
}: {
  catalog: CatalogApp[];
  apps: AppInfo[] | undefined;
  appsError?: string;
  integrations: Integration[];
  integrationsError?: string;
  deployment: FjordHubInstallation | null | undefined;
  deploymentError?: string;
  mediaseed?: MediaSeedStatus;
  mediaseedError?: string;
  mediavpn?: MediaSeedStatus;
  mediavpnError?: string;
}): HubEntry[] {
  const entries: HubEntry[] = catalog
    .filter(
      (entry) =>
        entry.availability === "available" &&
        ![
          "org.mediahub.windows-share",
          "org.mediahub.cloudflared",
          "org.mediahub.mediavpn",
          "org.mediahub.mediaseed",
          "org.mediahub.plex-gpu-transcoder",
        ].includes(entry.id),
    )
    .map((entry) => {
      const definition = hubApps[entry.id as keyof typeof hubApps] || {
        name: entry.name,
        description: entry.description,
        category: entry.category || "Apps",
        setup: "/apps/install/" + entry.id.replace("org.mediahub.", ""),
      };
      if (
        entry.id === "org.mediahub.seedbox" &&
        mediaseed?.configured &&
        mediaseed.url &&
        URL.canParse(mediaseed.url)
      ) {
        const address = new URL(mediaseed.url);
        if (
          ["http:", "https:"].includes(address.protocol) &&
          !address.username &&
          !address.password
        ) {
          const webOnline = mediaseed.available && !mediaseedError;
          const client = mediaseed.clientAvailable;
          const blocked = mediaseed.downloadsEnabled === false;
          return {
            id: entry.id,
            name: "MediaSeed",
            description: "Independent MediaSeed app",
            category: definition.category,
            path: mediaseed.openUrl || address.href,
            configured: true,
            external: true,
            status: !webOnline || client == null ? "unknown" : client && !blocked ? "healthy" : "degraded",
            statusLabel: mediaseedError ? "Status unavailable"
              : !webOnline ? "Check connection"
              : client === false ? "qBittorrent unavailable"
              : client == null ? "App available"
              : blocked ? "Downloads blocked" : "Ready",
            statusDetail: !webOnline ? undefined
              : client === false ? clientHelp
              : client == null ? "qBittorrent status could not be verified."
              : blocked ? "qBittorrent is responding. Check the VPN in MediaSeed before downloading."
              : "MediaSeed and qBittorrent are responding.",
            action: "Open app",
            settingsPath: "/app-settings/org.mediahub.mediaseed",
            removableApp: apps?.find(
              (app) =>
                app.packageId === "org.mediahub.mediaseed" &&
                !app.isMock &&
                app.removable,
            ),
          };
        }
      }
      const installed = apps?.find(
        (app) =>
          (app.packageId === entry.id ||
            (entry.id === "org.mediahub.seedbox" &&
              app.packageId === "org.mediahub.mediaseed")) &&
          !app.isMock,
      );
      const appAddress =
        safeAppUrl(installed?.externalUrl, installed?.packageId) ||
        safeAppUrl(installed?.localUrl, installed?.packageId);
      const fjordHub = entry.id === "org.mediahub.fjordhub";
      const integration = fjordHub
        ? integrations.find((item) => item.enabled)
        : undefined;
      const deployed = fjordHub && isFjordHubInstalled(deployment);
      const configured = !!installed || !!integration || deployed;
      const statusUnavailable =
        !!appsError ||
        !apps ||
        (fjordHub &&
          (!!integrationsError ||
            (!integration && (!!deploymentError || deployment === undefined))));
      const status = statusUnavailable
        ? "unknown"
        : installed
          ? (installed.health?.status || "unknown")
          : integration
            ? integration.snapshot.stale
              ? "unknown"
              : integration.snapshot.status === "online"
                ? "healthy"
                : [
                      "degraded",
                      "unhealthy",
                      "offline",
                      "authentication_failed",
                    ].includes(integration.snapshot.status)
                  ? "degraded"
                  : "unknown"
            : "unknown";
      return {
        id: entry.id,
        name: definition.name,
        description: definition.description,
        category: definition.category,
        configured,
        removableApp: installed?.removable ? installed : undefined,
        settingsPath: installed
          ? installed.packageId === "org.mediahub.plex"
            ? installed.detailPath || `/apps/${installed.id}`
            : `/app-settings/${installed.packageId}`
          : undefined,
        external: appAddress ? true : undefined,
        path:
          appAddress ||
          installed?.detailPath ||
          (integration
            ? `/integrations/${encodeURIComponent(integration.id)}`
            : definition.setup),
        status,
        statusLabel: statusUnavailable
          ? "Status unavailable"
          : !configured
            ? "Not set up"
            : installed
              ? appStatusLabel(status)
              : integration
                ? status === "healthy"
                  ? "Connected"
                  : "Check connection"
                : "Complete setup",
        statusDetail: statusUnavailable ? undefined : installed?.health?.summary,
        action:
          appAddress || installed?.detailPath || integration
            ? "Open app"
            : deployed
              ? "Complete setup"
              : statusUnavailable
                ? "View setup"
                : "Set up",
      };
    });
  if (mediavpn?.configured && mediavpn.url && URL.canParse(mediavpn.url)) {
    const address = new URL(mediavpn.url);
    if (
      ["http:", "https:"].includes(address.protocol) &&
      !address.username &&
      !address.password
    ) {
      entries.push({
        id: "org.mediahub.mediavpn",
        name: "MediaVPN",
        description: "WireGuard connections",
        category: "Network",
        path: mediavpn.openUrl || address.href,
        settingsPath: "/app-settings/org.mediahub.mediavpn",
        removableApp: apps?.find(
          (app) =>
            app.packageId === "org.mediahub.mediavpn" &&
            !app.isMock &&
            app.removable,
        ),
        configured: true,
        external: true,
        status: mediavpn.available && !mediavpnError ? "healthy" : "unknown",
        statusLabel: mediavpnError
          ? "Status unavailable"
          : mediavpn.available
            ? "App available"
            : "Check connection",
        action: "Open app",
      });
    }
  }
  if (!entries.some((entry) => entry.id === "org.mediahub.mediavpn")) {
    const installed = apps?.find(
      (app) => app.packageId === "org.mediahub.mediavpn" && !app.isMock,
    );
    const appAddress =
      safeAppUrl(installed?.externalUrl, installed?.packageId) ||
      safeAppUrl(installed?.localUrl, installed?.packageId);
    entries.push({
      id: "org.mediahub.mediavpn",
      name: "MediaVPN",
      description: "WireGuard connections",
      category: "Network",
      path: appAddress || installed?.detailPath || "/store/mediavpn",
      configured: !!installed,
      external: appAddress ? true : undefined,
      removableApp: installed?.removable ? installed : undefined,
      status:
        appsError || mediavpnError
          ? "unknown"
          : installed?.health?.status || "unknown",
      statusLabel:
        appsError || mediavpnError
          ? "Status unavailable"
          : installed
            ? appStatusLabel((installed.health?.status || "unknown"))
            : "Not set up",
      action: installed ? "Open app" : "Set up",
    });
  }
  const gpu = apps?.find((app) => !app.isMock && app.packageId === "org.mediahub.plex-gpu-transcoder");
  return entries
    .map((entry) => {
      const app = apps?.find(
        (row) =>
          !row.isMock &&
          (row.packageId === entry.id ||
            (entry.id === "org.mediahub.seedbox" &&
              row.packageId === "org.mediahub.mediaseed")),
      );
      const separate =
        entry.id === "org.mediahub.seedbox"
          ? mediaseed
          : entry.id === "org.mediahub.mediavpn"
            ? mediavpn
            : undefined;
      const integration =
        entry.id === "org.mediahub.fjordhub"
          ? integrations.find((row) => row.enabled)
          : undefined;
      const age = app?.observedAt == null ? 0 : Date.now() / 1000 - app.observedAt;
      const fresh = !appsError && age >= -5 && age <= 30;
      const webRunning = separate?.available && !(entry.id === "org.mediahub.seedbox" ? mediaseedError : mediavpnError);
      const stopped = fresh && app?.running === false;
      return {
        ...entry,
        settingsPath:
          entry.settingsPath ||
          (entry.configured
            ? `/app-settings/${app?.packageId || entry.id}`
            : undefined),
        localUrl: stopped ? undefined : app?.localUrl || separate?.url || integration?.baseUrl,
        externalUrl: stopped ? undefined : app?.externalUrl,
        extensionPath: app?.packageId === "org.mediahub.plex" && gpu ? `/apps/${encodeURIComponent(gpu.id)}` : undefined,
        runtimeAppId: app?.id,
        canStop: app?.controls?.actions.includes("stop"),
        canStart: app?.controls?.actions.includes("start"),
        ...(stopped
          ? {
              status: "stopped",
              statusLabel: entry.id === "org.mediahub.jellyfin" ? "Stopped" : "Not running",
              statusDetail: "Start the app to use it.",
              ...(app?.detailPath ? {path: app.detailPath, external: false, action: "Manage app"} : {}),
            }
          : !fresh && app && !separate?.configured
            ? { status: "unknown", statusLabel: "Status unavailable", statusDetail: undefined }
            : {}),
        running: fresh ? app?.running ?? (webRunning ? true : undefined) : null,
        startedAt: app?.startedAt,
        observedAt: app?.observedAt,
      };
    });
}

export function HubHome({
  administrator = false,
  homeView,
  apps,
  appsError,
  integrations,
  integrationsError,
}: {
  administrator?: boolean;
  homeView?: HomeView;
  apps: AppInfo[] | undefined;
  appsError: string;
  integrations: Integration[];
  integrationsError: string;
}) {
  const appearance = useAppearance();
  const onAppRemoved = useCallback(() => {
    window.dispatchEvent(new Event("apps-changed"));
  }, []);
  // This single local read never waits for Docker, a package probe or FjordHub.
  const overview = usePageSnapshot<CatalogApp[] | { catalog: CatalogApp[]; apps: AppInfo[] }>("/catalog?include_apps=true");
  const listing = Array.isArray(overview.data) ? {catalog: overview.data, apps: undefined} : overview.data;
  const catalog = { ...overview, data: listing?.catalog };
  const reloadMetadata = overview.reload;
  const registeredApps = apps ?? listing?.apps;
  const probe = !!overview.data || !!overview.error;
  const deployment = usePageSnapshot<FjordHubInstallation | null>(
    "/fjordhub/deployment", 30000, probe,
  );
  const mediaseed = usePageSnapshot<MediaSeedStatus>("/mediaseed/status", 30000, probe);
  const mediavpn = usePageSnapshot<MediaSeedStatus>("/mediavpn/status", 30000, probe);
  const mediaUpload = usePageSnapshot<PackageStatus>("/app-packages/mediaupload", 15000, probe && administrator);
  const videoDownloader = usePageSnapshot<PackageStatus>("/app-packages/video-downloader", 15000, probe && administrator);
  const reloadDeployment = deployment.reload;
  const reloadMediaSeed = mediaseed.reload;
  const reloadMediaVPN = mediavpn.reload;
  const reloadUpload = mediaUpload.reload;
  const reloadDownloader = videoDownloader.reload;
  const { root, query, setQuery, filter, setFilter } =
    useHomeNavigation(homeView, !!catalog.data);
  useEffect(() => {
    const refresh = () => {
      reloadMetadata();
      reloadDeployment();
      reloadMediaSeed();
      reloadMediaVPN();
      if (administrator) {
        reloadUpload();
        reloadDownloader();
      }
    };
    window.addEventListener("apps-changed", refresh);
    window.addEventListener("integrations-changed", refresh);
    return () => {
      window.removeEventListener("apps-changed", refresh);
      window.removeEventListener("integrations-changed", refresh);
    };
  }, [administrator, reloadMetadata, reloadDeployment, reloadMediaSeed, reloadMediaVPN, reloadUpload, reloadDownloader]);
  const entries = buildHubEntries({
    catalog: catalog.data || [],
    apps: registeredApps,
    appsError,
    integrations,
    integrationsError,
    deployment: deployment.data,
    deploymentError: deployment.error,
    mediaseed: mediaseed.data,
    mediaseedError: mediaseed.error || (mediaseed.stale && !mediaseed.refreshing ? "stale" : ""),
    mediavpn: mediavpn.data,
    mediavpnError: mediavpn.error,
  });
  const cards: HubEntry[] = [
    ...entries,
    ...(administrator ? ([
      ["mediaupload", "MediaUpload", "Prepare media and upload attachments from a read-only library.", "Media", mediaUpload],
      ["video-downloader", "Video Downloader", "Download videos to a folder on your server.", "Downloads", videoDownloader],
    ] as const).map(([id, name, description, category, snapshot]) => {
      const url = safeAppUrl(snapshot.data?.url);
      const availability = packageReadiness(snapshot.data, !!snapshot.error || (snapshot.stale && !snapshot.refreshing));
      const configured = availability.installed;
      return {
        id: "org.mediahub." + id,
        name,
        description,
        category,
        path: "/store/" + id,
        configured,
        localUrl: availability.status === "healthy" ? url : undefined,
        running: snapshot.error || (snapshot.stale && !snapshot.refreshing) ? null : snapshot.data?.running,
        startedAt: snapshot.data?.startedAt,
        observedAt: snapshot.data?.observedAt,
        status: availability.status,
        statusLabel: availability.label,
        action: configured ? "Manage app" : "View package",
      };
    }) : []),
    {
      id: "healthcheck",
      name: "Healthcheck",
      description: "Health checks, diagnostics and safe maintenance.",
      category: "MediaHub",
      path: "/maintenance",
      configured: true,
      status: "builtin",
      statusLabel: "Built in",
      action: "Open healthcheck",
    },
  ];
  const isRunning = (entry: HubEntry) => entry.configured &&
    (entry.running === true || (entry.running == null && entry.status === "healthy"));
  const listed = cards.sort((left, right) => left.name.localeCompare(right.name, "en") || left.id.localeCompare(right.id));
  const visible = listed.filter(
    (entry) =>
      (filter === "all" ||
        (filter === "running"
          ? isRunning(entry)
          : filter === "setup"
            ? !entry.configured
            : entry.category === filter)) &&
      [entry.name, t(entry.name), t(entry.description), t(entry.category)]
        .join(" ")
        .toLocaleLowerCase()
        .includes(query.trim().toLocaleLowerCase()),
  );
  const error =
    catalog.error || appsError || integrationsError || deployment.error;
  return (
    <div className="hub-home" ref={root}>
      <header className="reference-page-title">
        <h1>{t("Apps & Services")}</h1>
        <p>
          {catalog.updatedAt && (catalog.refreshing || catalog.stale)
            ? <span role="status">{t("Updated at {time}", { time: new Date(catalog.updatedAt).toLocaleTimeString() })} · {t(catalog.refreshing ? "Refreshing…" : "Temporarily unavailable")}</span>
            : t("Install, configure and manage your media stack.")}
        </p>
        <Link to="/settings?section=Updates">{t("Updates")}</Link>
      </header>
      <section className="hub-app-section" aria-label={t("Apps & Services")}>
        <label className="hub-search">
          <Search size={17} />
          <span className="sr-only">{t("Find an app")}</span>
          <input
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder={t("Search apps...")}
            type="search"
          />
        </label>
        <div className="hub-filters" role="group" aria-label={t("Filter apps")}>
          {[
            ["all", "All apps"],
            ["running", "Running"],
            ["setup", "Available to set up"],
            ["Media", "Media"],
            ["Downloads", "Downloads"],
            ["Network", "Network"],
          ].map(([key, label]) => (
            <button
              key={key}
              type="button"
              className={filter === key ? "selected" : ""}
              aria-pressed={filter === key}
              onClick={() => setFilter(key)}
            >
              {t(label)}
              <span>
                {
                  listed.filter(
                    (entry) =>
                      key === "all" ||
                      (key === "running"
                        ? isRunning(entry)
                        : key === "setup"
                          ? !entry.configured
                          : entry.category === key),
                  ).length
                }
              </span>
            </button>
          ))}
        </div>
        {error && (
          <div className="notice warning" role="alert">
            <span>
              {t(
                "Some app information could not be refreshed. Status may be unavailable.",
              )}
            </span>
            <button
              type="button"
              onClick={() => {
                catalog.reload();
                deployment.reload();
                mediaseed.reload();
                mediavpn.reload();
                mediaUpload.reload();
                videoDownloader.reload();
                window.dispatchEvent(new Event("apps-changed"));
                window.dispatchEvent(new Event("integrations-changed"));
              }}
            >
              {t("Retry")}
            </button>
          </div>
        )}
        {!catalog.data && !catalog.error ? (
          <div
            className="hub-app-grid"
            aria-busy="true"
            aria-label={t("Loading apps…")}
          >
            {[0, 1, 2, 3, 4, 5].map((id) => (
              <div className="hub-app-skeleton" key={id}>
                <span />
                <span />
                <span />
              </div>
            ))}
          </div>
        ) : (
          <div className="hub-app-grid reference-app-grid">
            {visible.map((entry) => (
              <HubAppCard
                entry={entry}
                key={entry.id}
                hasDetails={entry.configured && !!(entry.localUrl || entry.externalUrl || entry.removableApp)}
              >
                {entry.id === "org.mediahub.seedbox" && entry.statusDetail && mediaseed.data?.configured && (
                  <p className="hub-client-detail">{t(entry.statusDetail)}</p>
                )}
                {entry.configured && entry.id !== "healthcheck" && (
                  <div className="hub-card-runtime">
                    {(entry.localUrl || entry.externalUrl) && <AppAddressLinks
                      localUrl={entry.localUrl}
                      externalUrl={entry.externalUrl}
                      packageId={entry.id}
                    />}
                    <AppUptime
                      startedAt={entry.startedAt}
                      running={entry.running}
                      observedAt={entry.observedAt}
                    />
                  </div>
                )}
                <div className="hub-card-footer">
                  {entry.external ? (
                    <a
                      className="hub-card-action"
                      href={themedAppUrl(
                        entry.path,
                        entry.id,
                        appearance?.style || "midnight-glass",
                        appearance?.mode,
                      )}
                      target="_blank"
                      rel="noopener noreferrer"
                      aria-label={externalLabel(entry.id, entry.name) || `${t(entry.action)} · ${t(entry.name)}`}
                    >
                      {externalLabel(entry.id, entry.name) ? <>{t("Open {app}", {app: entry.name})} <span aria-hidden="true">↗</span></> : t(entry.action)}
                    </a>
                  ) : (
                    <Link
                      className="hub-card-action"
                      to={entry.path}
                      aria-label={`${t(entry.action)} · ${t(entry.name)}`}
                    >
                      {t(entry.action)}
                    </Link>
                  )}
                  {(entry.running === false ? entry.canStart : entry.running === true && entry.canStop) &&
                    entry.runtimeAppId && (
                      <StopAppButton
                        appId={entry.runtimeAppId}
                        name={entry.name}
                        packageId={
                          entry.id === "org.mediahub.seedbox"
                            ? "org.mediahub.mediaseed"
                            : entry.id
                        }
                        running={entry.running}
                        onChanged={onAppRemoved}
                      />
                    )}
                  {entry.settingsPath && (
                    <Link
                      className="hub-card-settings"
                      to={entry.settingsPath}
                      title={`${t("Settings")}: ${entry.name}`}
                      aria-label={`${t("Settings")}: ${entry.name}`}
                    >
                      <Settings2 size={16} />
                    </Link>
                  )}
                </div>
                {administrator && entry.id === "org.mediahub.plex" && entry.runtimeAppId && (
                  <Link className="hub-card-extension" to="/store/kometa">
                    Kometa · Samlinger og plakater
                  </Link>
                )}
                {entry.extensionPath && (
                  <Link className="hub-card-extension" to={entry.extensionPath}>
                    {t("Plex extension: GPU Transcoder")}
                  </Link>
                )}
                {entry.removableApp && (
                  <AppUninstall
                    app={entry.removableApp}
                    onRemoved={onAppRemoved}
                    buttonClassName="hub-card-uninstall"
                    showIcon
                  />
                )}
              </HubAppCard>
            ))}
          </div>
        )}
        {!!catalog.data && !visible.length && (
          <div className="hub-empty">
            <Search size={24} />
            <h3>{t("No matching apps")}</h3>
            <p>{t("Try another search or show all apps.")}</p>
            <button
              type="button"
              onClick={() => {
                setQuery("");
                setFilter("all");
              }}
            >
              {t("Show all apps")}
            </button>
          </div>
        )}
      </section>
    </div>
  );
}
