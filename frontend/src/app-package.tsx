import { CatalogPanel, eligible, usePackageCatalog } from "./signed-catalog";
import "./library-delivery.css";
import { GPUChecks } from "./plex-gpu-checks";
import { useState } from "react";
import { Link } from "react-router-dom";
import { packageReadiness } from "./app-readiness";
import { safeAppUrl } from "./app-uptime";
import { api, ApiError } from "./api";
import { getLocale, t } from "./i18n";
import { NotificationPopup } from "./notification-popup";
import { usePageSnapshot } from "./use-service-snapshot";
import { useConfirm } from "./confirmation-dialog";

type App = "plex-gpu-transcoder" | "mediaupload" | "video-downloader";
const names = {
  "plex-gpu-transcoder": "Plex GPU Transcoder",
  mediaupload: "MediaUpload",
  "video-downloader": "Video Downloader",
};
export type PackageStatus = {
  installed?: boolean;
  running?: boolean | null;
  ready?: boolean | null;
  startedAt?: string | null;
  observedAt?: number;
  firstLogin?: boolean;
  url?: string | null;
  available: boolean;
  state: string;
  version?: string;
  message?: string;
  operationId?: string;
};
type Location = {
  id: string;
  label: string;
  ready: boolean;
  readOnly?: boolean;
  kind?: string;
};

export function PackageSetup({
  app,
  installed = false,
}: {
  app: App;
  installed?: boolean;
}) {
  const endpoint = "/app-packages/" + app;
  const catalog = usePackageCatalog();
  const offer = catalog.catalog?.apps.find((item) => item.app === app);
  const allowed = eligible(catalog.catalog, app, catalog.error);
  const state = usePageSnapshot<PackageStatus>(endpoint, 3000);
  const confirm = useConfirm();
  const [libraryLocation, setLibraryLocation] = useState("");
  const [location, setLocation] = useState("");
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<Error>();
  const [login, setLogin] = useState<{
    setupUrl?: string;
    username?: string;
    password?: string;
  }>({});
  const [compatible, setCompatible] = useState(false);
  const [operation, setOperation] = useState("");
  const inProgress = ["queued", "running"].includes(state.data?.state || "");
  const readiness = packageReadiness(
    state.data,
    !!state.error || (state.stale && !state.refreshing),
  );
  const videoInstalled = app === "video-downloader" && readiness.installed;
  const video = usePageSnapshot<{ running: number; waiting: number }>(
    "/app-packages/video-downloader/activity",
    5000,
    videoInstalled,
  );
  const activity =
    videoInstalled && !video.error && !video.stale ? video.data : undefined;
  const videoBusy = activity && (activity.running > 0 || activity.waiting > 0);
  const complete = state.data?.state === "succeeded";
  async function install() {
    if (!allowed || catalog.loading || !offer || !catalog.catalog?.digest)
      return;
    const confirmedCatalog = catalog.catalog.digest;
    if (
      !(await confirm(
        [
          t("Reviewed version {version} · catalog revision {revision}", {
            version: offer.version,
            revision: catalog.catalog.sequence ?? 0,
          }),
          t("Wait for active jobs or playback to finish before continuing."),
        ].join("\n"),
        { title: t("Install or update {name}", { name: names[app] }) },
      ))
    )
      return;
    setCompatible(false);
    setSending(true);
    setError(undefined);
    try {
      const result = await api<{ operationId: string }>(endpoint, "POST", {
        confirmedCatalog,
        location,
        ...(app === "mediaupload" && libraryLocation
          ? { libraryLocation }
          : {}),
      });
      setOperation(result.operationId);
      state.reload();
    } catch (e) {
      setError(e instanceof Error ? e : new Error("Installation failed"));
      void catalog.check();
    } finally {
      setSending(false);
    }
  }
  async function firstLogin() {
    try {
      setLogin(await api(endpoint + "/first-login", "POST"));
      state.reload();
    } catch (e) {
      setError(e instanceof Error ? e : new Error("Installation failed"));
    }
  }
  const url =
    (app === "plex-gpu-transcoder" || readiness.status === "healthy") &&
    state.data?.url &&
    state.data.url.startsWith("https://")
      ? safeAppUrl(state.data.url, "org.mediahub." + app)
      : "";
  return (
    <section className="panel stack library-setup">
      <CatalogPanel {...catalog} app={app} />
      {app !== "plex-gpu-transcoder" && (
        <>
          <p role="status">
            {readiness.installed && <>{t("Installed")} · </>}
            {t(readiness.label)}
          </p>
          {readiness.installed && readiness.status === "degraded" && (
            <p>
              {t("Check the app and its gateway on the host, then try again.")}
            </p>
          )}
          {!readiness.installed && (
            <PackageStorage app={app} value={location} onChange={setLocation} />
          )}
          {app === "mediaupload" && (
            <>
              <PackageStorage
                app={app}
                value={libraryLocation}
                onChange={setLibraryLocation}
                library
              />
              <p>
                {t(
                  "Only the new MediaUpload subfolder is writable. Existing files in the library remain read-only.",
                )}
              </p>
            </>
          )}
        </>
      )}
      {app !== "plex-gpu-transcoder" && !readiness.installed && !location && (
        <p>{t("Select a storage location for the first installation.")}</p>
      )}
      {app === "plex-gpu-transcoder" && state.data?.available && (
        <GPUChecks
          installed={installed}
          ready={setCompatible}
          disabled={sending || inProgress}
        />
      )}
      {videoInstalled && (
        <div>
          <p role="status">
            {activity
              ? videoBusy
                ? t(
                    "Wait to update. {running} running and {waiting} waiting in Video Downloader.",
                    { running: activity.running, waiting: activity.waiting },
                  )
                : t("The video queue is idle. You can update now.")
              : t(
                  "Check the queue in Video Downloader. The installer checks again before updating.",
                )}
          </p>
          {!activity && (
            <button
              type="button"
              disabled={video.refreshing}
              onClick={video.reload}
            >
              {t("Check the video queue again")}
            </button>
          )}
        </div>
      )}
      <div className="assisted-actions">
        {state.data?.available && (allowed || inProgress) && (
          <button
            type="button"
            className="primary"
            disabled={
              !allowed ||
              catalog.loading ||
              sending ||
              inProgress ||
              videoBusy ||
              !!state.error ||
              (app === "plex-gpu-transcoder" && !compatible) ||
              (app !== "plex-gpu-transcoder" &&
                !readiness.installed &&
                !location)
            }
            onClick={install}
          >
            {inProgress || sending
              ? t("Installation in progress")
              : t(
                  installed || readiness.installed
                    ? "Update app"
                    : "Install or update {name}",
                  { name: names[app] },
                )}
          </button>
        )}
        <a
          href={`https://github.com/miklas206/mediahub-app-releases/blob/main/apps/${app}${getLocale().startsWith("da") ? ".da" : ""}.md`}
          target="_blank"
          rel="noopener noreferrer"
        >
          {t("Package and installation guide")}
        </a>
      </div>
      {state.data && !state.data.available && (
        <p>{t("Update the Linux MediaHub host to enable app installation.")}</p>
      )}
      {inProgress && (
        <p role="status">
          {t("The host is checking the package and preparing the app.")}
        </p>
      )}
      {state.data?.firstLogin &&
        (app === "plex-gpu-transcoder" || url) &&
        !login.password &&
        !login.setupUrl && (
          <button type="button" onClick={firstLogin}>
            {t("Show first login details")}
          </button>
        )}
      {login.password && (
        <p>
          {t("Username")}: <strong>{login.username}</strong> · {t("Password")}:{" "}
          <code>{login.password}</code>
        </p>
      )}
      {login.setupUrl &&
      url &&
      login.setupUrl.startsWith(new URL(url).origin + "/#setup=") ? (
        <a href={login.setupUrl} target="_blank" rel="noreferrer">
          {t("Set up your login")}
        </a>
      ) : url ? (
        <a href={url} target="_blank" rel="noreferrer">
          {t("Open app")}
        </a>
      ) : null}
      {complete && (app === "plex-gpu-transcoder" || readiness.installed) && (
        <p>
          {t("Installed version: {version}", {
            version: state.data?.version || "—",
          })}
        </p>
      )}
      {complete && operation && operation === state.data?.operationId && (
        <NotificationPopup tone="success">
          {t("Installation completed")}
        </NotificationPopup>
      )}
      {(state.data?.state === "failed" || error || state.error) && (
        <NotificationPopup
          tone="danger"
          replaceKey={
            error instanceof ApiError && error.code.startsWith("catalog_")
              ? "signed-catalog"
              : undefined
          }
        >
          {t(
            error?.message ||
              state.error ||
              state.data?.message ||
              "Installation failed",
          )}
        </NotificationPopup>
      )}
    </section>
  );
}
function PackageStorage({
  app,
  value,
  onChange,
  library = false,
}: {
  library?: boolean;
  app: App;
  value: string;
  onChange: (id: string) => void;
}) {
  const { data } = usePageSnapshot<{ locations: Location[] }>(
    "/storage-control",
  );
  const locations = (data?.locations || []).filter(
    (row) =>
      row.ready &&
      (!library || row.kind === "local") &&
      ((!library && app !== "video-downloader") || !row.readOnly),
  );
  return (
    <div className="package-storage">
      <label>
        {t(
          library
            ? "Library for prepared files (optional)"
            : app === "mediaupload"
              ? "Read-only media library"
              : "Download folder",
        )}
        <select value={value} onChange={(e) => onChange(e.target.value)}>
          <option value="">
            {t(
              library
                ? "Keep current export settings"
                : "Keep existing settings, or select a folder for first installation",
            )}
          </option>
          {locations.map((row) => (
            <option key={row.id} value={row.id}>
              {row.label}
            </option>
          ))}
        </select>
      </label>
      {!locations.length && (
        <Link to="/settings?section=Storage">{t("Manage storage")}</Link>
      )}
    </div>
  );
}
