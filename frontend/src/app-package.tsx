import "./library-delivery.css";
import { useState } from "react";
import { Link } from "react-router-dom";
import { packageReadiness } from "./app-readiness";
import { safeAppUrl } from "./app-uptime";
import { api } from "./api";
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
  const state = usePageSnapshot<PackageStatus>(endpoint, 3000);
  const confirm = useConfirm();
  const [libraryLocation, setLibraryLocation] = useState("");
  const [location, setLocation] = useState("");
  const [sending, setSending] = useState(false);
  const [error, setError] = useState("");
  const [login, setLogin] = useState<{
    setupUrl?: string;
    username?: string;
    password?: string;
  }>({});
  const [operation, setOperation] = useState("");
  const inProgress = ["queued", "running"].includes(state.data?.state || "");
  const readiness = packageReadiness(state.data, !!state.error || (state.stale && !state.refreshing));
  const complete = state.data?.state === "succeeded";
  async function install() {
    if (
      !(await confirm(
        t("Wait for active jobs or playback to finish before continuing."),
        { title: t("Install or update {name}", { name: names[app] }) },
      ))
    )
      return;
    setSending(true);
    setError("");
    try {
      const result = await api<{ operationId: string }>(endpoint, "POST", {
        location,
        ...(app === "mediaupload" && libraryLocation ? { libraryLocation } : {}),
      });
      setOperation(result.operationId);
      state.reload();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setSending(false);
    }
  }
  async function firstLogin() {
    try {
      setLogin(await api(endpoint + "/first-login", "POST"));
      state.reload();
    } catch (e) {
      setError((e as Error).message);
    }
  }
  const url =
    (app === "plex-gpu-transcoder" || readiness.status === "healthy") && state.data?.url && state.data.url.startsWith("https://")
      ? safeAppUrl(state.data.url, "org.mediahub." + app)
      : "";
  return (
    <section className="panel stack library-setup">
      {app !== "plex-gpu-transcoder" && (
        <>
          <p role="status">{readiness.installed && <>{t("Installed")} · </>}{t(readiness.label)}</p>
          {readiness.installed && readiness.status === "degraded" && <p>{t("Check the app and its gateway on the host, then try again.")}</p>}
          {!readiness.installed && <PackageStorage app={app} value={location} onChange={setLocation} />}
          {app === "mediaupload" && (
            <>
              <PackageStorage app={app} value={libraryLocation} onChange={setLibraryLocation} library />
              <p>{t("Only the new MediaUpload subfolder is writable. Existing files in the library remain read-only.")}</p>
            </>
          )}
        </>
      )}
      {app !== "plex-gpu-transcoder" && !readiness.installed && !location && (
        <p>{t("Select a storage location for the first installation.")}</p>
      )}
      <div className="assisted-actions">
        {state.data?.available && (
          <button
            type="button"
            className="primary"
            disabled={sending || inProgress || !!state.error ||
              (app !== "plex-gpu-transcoder" && !readiness.installed && !location)}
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
      {state.data?.firstLogin && (app === "plex-gpu-transcoder" || url) && !login.password && !login.setupUrl && (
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
      {login.setupUrl && url && login.setupUrl.startsWith(new URL(url).origin + "/#setup=") ? (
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
        <NotificationPopup tone="danger">
          {t(
            error ||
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
    (row) => row.ready && (!library || row.kind === "local") && ((!library && app !== "video-downloader") || !row.readOnly),
  );
  return (
    <div>
      <label>
        {t(
          library ? "Library for prepared files (optional)" : app === "mediaupload" ? "Read-only media library" : "Download folder",
        )}
        <select value={value} onChange={(e) => onChange(e.target.value)}>
          <option value="">
            {t(
              library ? "Keep current export settings" : "Keep existing settings, or select a folder for first installation",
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
