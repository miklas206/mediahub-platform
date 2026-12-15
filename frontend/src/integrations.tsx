import { FjordDirectory, FjordViews, hubRevision } from "./fjord-directory";
import { getLocale, translateText, t } from "./i18n";
import { NotificationPopup } from "./notification-popup";

import { LayoutGroup } from "./page-layout";
import {
  createContext,
  useContext,
  useCallback,
  useEffect,
  useRef,
  useState,
  type FormEvent,
  type ReactNode,
} from "react";
import { Link, useLocation, useParams } from "react-router-dom";
import { AppLaunchSettings } from "./fjordhub-launch-settings";
import { api } from "./api";
import { bytes } from "./format";
import { ErrorBox, Panel } from "./phase2";
import "./integrations.css";
import { FjordHubTokenGuide, fjordHubLink } from "./fjordhub-token-guide";
import { ServiceIcon } from "./service-icon";
import { ArrowUpRight } from "lucide-react";
import { FjordFlix, type FjordFlixData } from "./fjordflix";
import { fjordHubAppLink } from "./fjordhub-app-link";
import {
  FjordHubUpdates,
  FjordHubIcon,
  type AppInfo,
  type UpdateStatus,
} from "./fjordhub-updates";

type Row = Record<string, string | number>;
type Snapshot = {
  status: string;
  version?: string;
  revision?: string;
  retry_after?: number;
  checked_at?: number;
  api_version?: string;
  capabilities?: string[];
  failed_endpoint?: string;
  stale?: boolean;
  apps?: Row[];
  storage?: Row[];
  metrics?: Record<string, number>;
  events?: Row[];
  warnings?: string[];
  fjordflix?: FjordFlixData | null;
  app_info?: Record<string, AppInfo> | null;
  app_info_stale?: boolean;
  updates?: Record<string, UpdateStatus> | null;
};
export type Integration = {
  id: string;
  name: string;
  baseUrl: string;
  allowHttp: boolean;
  tokenConfigured: boolean;
  enabled: boolean;
  managedByEnvironment?: boolean;
  appLaunchOverrides?: Record<string, string>;
  snapshot: Snapshot;
  lastSuccessfulSync: string | null;
  nextSync: number;
};
const statusLabels: Record<string, string> = {
  detected: "Installed · Access Token required",
  pending_setup: "Installed · Complete administrator setup in FjordHub",
  online: "Connected",
  degraded: "Degraded",
  offline: "FjordHub offline",
  timeout: "Connection timed out",
  authentication_failed: "Authentication failed",
  missing_scope: "Insufficient scope / permission",
  lan_access_denied: "Access denied — FjordHub requires a local LAN connection",
  api_incompatible: "Unsupported API version or endpoint",
  invalid_response: "Invalid API response",
  rate_limited: "Rate limited — respecting Retry-After",
  not_checked: "Not checked yet",
  disconnected: "Disconnected",
  credentials_unavailable: "Stored Access Token unavailable",
  unhealthy: "FjordHub reports unhealthy",
};
const label = (s: string) => t(statusLabels[s] || s);

type IntegrationState = {
  items: Integration[];
  error: string;
  loading: boolean;
  reload: () => Promise<void>;
};
const IntegrationContext = createContext<IntegrationState | null>(null);

export function IntegrationProvider({
  value,
  children,
}: {
  value: IntegrationState;
  children: ReactNode;
}) {
  const [views] = useState(() => new Map());
  return <IntegrationContext value={value}><FjordViews value={views}>{children}</FjordViews></IntegrationContext>;
}

export function useIntegrations(): IntegrationState {
  const shared = useContext(IntegrationContext);
  const sharedReload = shared?.reload;
  const ownsRequests = shared === null;
  const request = useRef<AbortController | null>(null);
  const [items, setItems] = useState<Integration[]>([]),
    [error, setError] = useState(""),
    [loading, setLoading] = useState(true);
  const reload = useCallback(async () => {
    if (sharedReload) return sharedReload();
    if (request.current && !request.current.signal.aborted) return;
    const controller = new AbortController();
    request.current = controller;
    try {
      const items = await api<Integration[]>(
        "/integrations",
        "GET",
        undefined,
        controller.signal,
      );
      if (!controller.signal.aborted) {
        setItems(items);
        setError("");
      }
    } catch (e) {
      if (!controller.signal.aborted) {
        setError((e as Error).message);
        setItems((previous) =>
          previous.map((row) => ({
            ...row,
            snapshot: {
              ...row.snapshot,
              stale: true,
              fjordflix: row.snapshot.fjordflix?.ok
                ? {
                    ...row.snapshot.fjordflix,
                    stale: true,
                    error: "MediaHub connection interrupted.",
                  }
                : row.snapshot.fjordflix,
            },
          })),
        );
      }
    } finally {
      if (!controller.signal.aborted) setLoading(false);
      if (request.current === controller) request.current = null;
    }
  }, [sharedReload]);
  useEffect(() => {
    if (!ownsRequests) return;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      if (!document.hidden) await reload();
      if (!stopped) timer = setTimeout(() => void poll(), 10000);
    };
    void poll();
    const refresh = () => {
      if (!document.hidden) void reload();
    };
    window.addEventListener("integrations-changed", refresh);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      stopped = true;
      clearTimeout(timer);
      window.removeEventListener("integrations-changed", refresh);
      document.removeEventListener("visibilitychange", refresh);
      request.current?.abort();
    };
  }, [reload, ownsRequests]);
  return shared ?? { items, error, loading, reload };
}

export function fjordHubApps(row: Integration): Row[] {
  const apps = new Map(
    (row.snapshot.apps || []).map((app) => [String(app.id), app]),
  );
  for (const info of Object.values(row.snapshot.app_info || {})) {
    if(row.snapshot.app_info_stale && row.snapshot.capabilities?.includes("docker.resources.read") && !apps.has(info.id)) continue;
    apps.set(info.id, {
      ...apps.get(info.id),
      id: info.id,
      name: info.name,
      ...(!row.snapshot.app_info_stale && info.installed && info.port ? { port: info.port } : {}),
    });
  }
  return [...apps.values()];
}

export function installedFjordHubApps(row: Integration) {
  if (!row.enabled || !row.tokenConfigured) return [];
  return fjordHubApps(row).filter(
    (app) =>
      /^[a-zA-Z0-9_-]{1,100}$/.test(String(app.id)) &&
      (row.snapshot.app_info_stale && row.snapshot.capabilities?.includes("docker.resources.read")
        ? Number(app.container_count) > 0
        : (row.snapshot.app_info?.[String(app.id)]?.installed ??
          (row.snapshot.capabilities?.includes("docker.resources.read") &&
            Number(app.container_count) > 0))),
  );
}

export function IntegrationAppCard({
  row,
  title,
}: {
  row: Integration;
  title: string;
}) {
  const href = fjordHubLink(row.baseUrl);
  if (!row.enabled || !href) return null;
  return (
    <section className="panel app-detail" aria-label={title}>
      <div className="panel-heading">
        <div className="app-icon">
          <FjordHubIcon row={row} appId="fjordhub" />
        </div>
        <span
          className={`badge ${!row.snapshot.stale && row.snapshot.status === "online" ? "healthy" : row.snapshot.status === "degraded" ? "degraded" : "unknown"}`}
        >
          {label(row.snapshot.status)}
        </span>
      </div>
      <h2>{row.name}</h2>
      <p className="muted">
        {row.tokenConfigured
          ? t("Installed · Read-only integration")
          : t("Installed · Access Token required")}
      </p>
      <Link
        className="text-link"
        to={`/integrations/${encodeURIComponent(row.id)}`}
      >
        {t("FjordHub overview")}
      </Link>
      <a
        className="text-link"
        href={href}
        target="_blank"
        rel="noopener noreferrer"
      >
        {t("Open ")}
        {row.name} →
      </a>
      <div className="stack">
        {installedFjordHubApps(row).filter(app=>app.id!=="fjordhub").map((app) => (
          <a
            key={String(app.id)}
            className="text-link"
            href={
              fjordHubAppLink(
                row.baseUrl,
                app,
                row.appLaunchOverrides,
                row.allowHttp,
              )?.href
            }
            target="_blank"
            rel="noopener noreferrer"
          >
            {String(app.name)}
            {fjordHubAppLink(
              row.baseUrl,
              app,
              row.appLaunchOverrides,
              row.allowHttp,
            )?.management &&
              " · Manage in FjordHub (app address unavailable)"}{" "}
            · {Number(app.running_count)}/{Number(app.container_count)}{" "}
            {t("running")}
          </a>
        ))}
      </div>
      <FjordFlix integration={row.id} data={row.snapshot.fjordflix} />
    </section>
  );
}

export function IntegrationAppLinks({ items }: { items: Integration[] }) {
  const location = useLocation();
  return (
    <>
      {items
        .filter((row) => row.enabled)
        .map((row) => {
          const href = fjordHubLink(row.baseUrl);
          if (!href) return null;
          const healthy =
            row.snapshot.status === "online" && !row.snapshot.stale;
          return (
            <div key={row.id} className="fjordhub-app-navigation">
              <Link
                to={`/integrations/${encodeURIComponent(row.id)}`}
                title={t("FjordHub overview")}
              >
                <FjordHubIcon row={row} appId="fjordhub" size={18} />
                <span
                  className={`app-shortcut-dot ${healthy ? "healthy" : "unknown"}`}
                />
                <span>{row.name}</span>
              </Link>
              {location.pathname === `/integrations/${encodeURIComponent(row.id)}` && <div className="app-subnav">
                {installedFjordHubApps(row).filter(app=>app.id!=="fjordhub").map((app) => (
                  <a
                    key={String(app.id)}
                    href={
                      fjordHubAppLink(
                        row.baseUrl,
                        app,
                        row.appLaunchOverrides,
                        row.allowHttp,
                      )?.href
                    }
                    target="_blank"
                    rel="noopener noreferrer"
                    title={
                      fjordHubAppLink(
                        row.baseUrl,
                        app,
                        row.appLaunchOverrides,
                        row.allowHttp,
                      )?.management
                        ? t("Manage in FjordHub (app address unavailable)")
                        : t("Open app")
                    }
                  >
                    <FjordHubIcon row={row} appId={String(app.id)} size={16} />
                    <span>{String(app.name)}</span>
                    <ArrowUpRight size={12} aria-hidden="true" />
                    <span
                      className={`app-shortcut-dot ${!row.snapshot.stale && Number(app.running_count) > 0 ? "healthy" : "unknown"}`}
                    />
                  </a>
                ))}
              </div>}
            </div>
          );
        })}
    </>
  );
}

export function IntegrationsCard() {
  const { items, error, loading } = useIntegrations();
  return (
    <Panel title={t("External integrations")}>
      <ErrorBox error={error} />
      {loading ? (
        <p role="status">{t("Loading integrations…")}</p>
      ) : !items.length ? (
        <p>
          {t(
            "No external integrations configured. MediaHub works independently.",
          )}
        </p>
      ) : (
        items.map((row) => (
          <div className="app-row" key={row.id}>
            <div className="app-row-name">
              <strong>{row.name}</strong>
              <small>
                {label(row.snapshot.status)} ·{" "}
                {(row.snapshot.apps || []).length}{" "}
                {row.snapshot.capabilities?.includes("docker.resources.read")
                  ? t("app groups")
                  : t("catalog entries")}
              </small>
            </div>
            <Link to={`/integrations/${encodeURIComponent(row.id)}`}>
              {t("View")}
            </Link>
          </div>
        ))
      )}
      <Link className="text-link" to="/integrations">
        {t("Manage FjordHub integration →")}
      </Link>
    </Panel>
  );
}

export function IntegrationsPage({
  onUrlChange,
  showTokenGuide = true,
  integrationId,
  administrator = false,
  username,
}: {
  onUrlChange?: (url: string) => void;
  showTokenGuide?: boolean;
  integrationId?: string;
  administrator?: boolean;
  username?: string;
} = {}) {
  const { items, error, loading, reload } = useIntegrations();
  const [name, setName] = useState("FjordHub"),
    [baseUrl, setUrl] = useState(""),
    [token, setToken] = useState(""),
    [allowHttp, setHttp] = useState(false);
  const [busy, setBusy] = useState(false),
    [failure, setFailure] = useState(""),
    [test, setTest] = useState<Snapshot | null>(null),
    [notice, setNotice] = useState("");
  const [removing, setRemoving] = useState<Integration | null>(null);
  const [removedIds, setRemovedIds] = useState<string[]>([]);
  const removalDialog = useRef<HTMLDialogElement>(null);
  const visibleItems = items.filter(
    (row) =>
      !removedIds.includes(row.id) &&
      (!integrationId || row.id === integrationId),
  );
  useEffect(() => {
    const dialog = removalDialog.current;
    if (removing && dialog && !dialog.open) dialog.showModal();
    if (!removing && dialog?.open) dialog.close();
  }, [removing]);
  async function removeIntegration() {
    if (!removing || busy) return;
    setBusy(true);
    setFailure("");
    setNotice("");
    try {
      await api(`/integrations/${encodeURIComponent(removing.id)}`, "DELETE");
      setRemovedIds((previous) => [...previous, removing.id]);
      setRemoving(null);
      setNotice(
        "Integration permanently removed from MediaHub. FjordHub and its apps are unchanged.",
      );
      await reload();
      window.dispatchEvent(new Event("integrations-changed"));
    } catch (e) {
      setFailure((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  useEffect(() => {
    onUrlChange?.(baseUrl);
  }, [baseUrl, onUrlChange]);
  useEffect(() => {
    if (!administrator || integrationId) return;
    void api<{ baseUrl: string | null }>("/integrations/fjordhub/defaults")
      .then((value) => {
        if (value.baseUrl) setUrl((current) => current || value.baseUrl!);
      })
      .catch(() => {});
  }, [administrator, integrationId]);
  async function submit(event: FormEvent) {
    event.preventDefault();
    await act("save");
  }
  async function act(action: "save" | "test") {
    setBusy(true);
    setFailure("");
    setNotice("");
    try {
      const body = { name, baseUrl, accessToken: token, allowHttp };
      if (action === "test")
        setTest(
          await api<Snapshot>("/integrations/fjordhub/test", "POST", body),
        );
      else {
        const confirmed=await api<Integration>("/integrations/fjordhub/connect", "POST", body);
        setToken("");
        setTest(null);
        setNotice(t("Connected to {hub} · {version}. The key is stored privately.",{hub: confirmed.name,version:hubRevision(confirmed.snapshot)}));
        await reload();
        window.dispatchEvent(new Event("integrations-changed"));
      }
    } catch (e) {
      setFailure((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  async function detect(target = { name, baseUrl, allowHttp }) {
    setBusy(true);
    setFailure("");
    try {
      await api("/integrations/fjordhub/detect", "POST", target);
      if (target.baseUrl !== baseUrl) setToken("");
      setTest(null);
      setUrl(target.baseUrl);
      setName(target.name);
      setHttp(target.allowHttp);
      setNotice(
        "FjordHub detected. Add an Access Token to show its installed apps.",
      );
      await reload();
      window.dispatchEvent(new Event("integrations-changed"));
    } catch (e) {
      setFailure((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  async function manage(id: string, action: "refresh" | "disconnect" | "reconnect") {
    setBusy(true);
    setFailure("");
    setNotice("");
    try {
      const updated=await api<Integration>(`/integrations/${id}/${action}`, "POST", {});
      if(action==="reconnect"){
        if(updated.snapshot.stale || !["online","degraded"].includes(updated.snapshot.status)){
          setFailure(t("Contact is still unavailable. Check the address and the next retry below."));
        }else{
          setNotice(t("Contact restored with {hub} · {version}",{hub:updated.name,version:hubRevision(updated.snapshot)}));
        }
      }
      await reload();
      window.dispatchEvent(new Event("integrations-changed"));
    } catch (e) {
      setFailure((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  return (
    <LayoutGroup
      id="integrations-IntegrationsPage-1"
      className="stack integrations-page"
    >
      <div>
        <p className="muted">
          {t(
            "Read-only external services. Separate from managed hosts and apps.",
          )}
        </p>
      </div>
      <ErrorBox error={error} />
      {(failure || notice) && (
        <NotificationPopup tone={failure ? "danger" : "success"} replaceKey={`fjordhub-connection-${integrationId || "settings"}`}>
          {translateText(failure || notice)}
        </NotificationPopup>
      )}
      {integrationId && (
        <header className="fjordhub-home-heading">
          {visibleItems[0] ? (
            <FjordHubIcon row={visibleItems[0]} appId="fjordhub" size={48} />
          ) : (
            <ServiceIcon packageId="fjordhub" size={48} />
          )}
          <div>
            <h1>{visibleItems[0]?.name || "FjordHub"}</h1>
            <p className="muted">{t("Overview · Apps · Docker resources")}</p>
          </div>
          <Link className="text-link" to="/integrations">
            {t("All integrations")}
          </Link>
        </header>
      )}
      {!integrationId && administrator && (
        <Panel title={t("Connect FjordHub")}>
          <form onSubmit={submit} className="stack">
            <label>
              {t("Display name")}
              <input
                required
                maxLength={80}
                value={name}
                onChange={(e) => setName(e.target.value)}
              />
            </label>
            <label>
              {t("FjordHub URL")}
              <input
                required
                type="url"
                value={baseUrl}
                placeholder={t("http://your-fjordhub-lan-ip:port")}
                onChange={(e) => {
                  setUrl(e.target.value);
                  setTest(null);
                }}
              />
            </label>
            <p className="muted">
              {t(
                "Enter FjordHub’s normal local URL, without an API path. MediaHub adds the supported read-only route automatically. Current FjordHub versions expose Docker resource usage; older versions may expose only a catalog. Public Cloudflare access cannot be used for this LAN-only endpoint.",
              )}
            </p>
            {showTokenGuide && <FjordHubTokenGuide baseUrl={baseUrl} />}
            <label>
              {t("Access Token")}
              <input
                required
                type="password"
                autoComplete="new-password"
                minLength={16}
                maxLength={8192}
                value={token}
                onChange={(e) => {
                  setToken(e.target.value);
                  setTest(null);
                }}
              />
            </label>
            <label className="integration-consent">
              <input
                type="checkbox"
                checked={allowHttp}
                onChange={(e) => setHttp(e.target.checked)}
              />{" "}
              {t("Allow HTTP to this LAN-only FjordHub API")}
            </label>
            {allowHttp && (
              <p role="note">
                {t(
                  "The Access Token is not encrypted between Core and an HTTP API. Prefer verified HTTPS. Browser submission to MediaHub still requires HTTPS.",
                )}
              </p>
            )}
            <div className="button-row">
              <button
                type="button"
                disabled={busy || !baseUrl}
                onClick={() => void detect()}
              >
                {t("Detect existing FjordHub")}
              </button>
              <button
                type="button"
                disabled={busy || token.length < 16 || !baseUrl}
                onClick={() => void act("test")}
              >
                {t("Test Connection")}
              </button>
              <button type="submit" disabled={busy || token.length < 16}>
                {busy ? t("Working…") : t("Save and connect FjordHub")}
              </button>
            </div>
            {test && (
              <div role="status">
                <strong>{label(test.status)}</strong>
                {["online", "degraded"].includes(test.status) && (
                  <p>
                    {t(
                      "Connection test succeeded. Save and connect to show FjordHub and its apps under Apps.",
                    )}
                  </p>
                )}
                <p>
                  {t("FjordHub ")}
                  {hubRevision(test)}
                  {t(" · API")} {test.api_version || t("not verified")}
                </p>
                {test.status === "online" && (
                  <p>
                    {test.apps?.length ?? 0}
                    {t(" entries found · Capabilities:")}{" "}
                    {test.capabilities?.join(", ")}
                    {t(" · Read-only integration")}
                  </p>
                )}
                {test.failed_endpoint && (
                  <p>
                    {t("Endpoint requiring attention: ")}
                    {test.failed_endpoint}
                  </p>
                )}
              </div>
            )}
          </form>
        </Panel>
      )}
      {(integrationId || !administrator) && !loading && !visibleItems.length && (
        <p role="status">{t("Integration not found")}</p>
      )}
      {loading && <p role="status">{t("Loading configured integrations…")}</p>}
      {!integrationId && administrator && !loading && !visibleItems.length && (
        <Panel title={t("No integrations yet")}>
          <p>
            {t(
              "Add FjordHub above. It is optional and cannot affect Core health.",
            )}
          </p>
        </Panel>
      )}
      <dialog
        ref={removalDialog}
        className="integration-removal-dialog"
        aria-labelledby="integration-removal-title"
        aria-describedby="integration-removal-description"
        onCancel={(event) => {
          if (busy) event.preventDefault();
          else setRemoving(null);
        }}
        onClose={() => setRemoving(null)}
      >
        <div className="stack">
          <h2 id="integration-removal-title">
            {t("Permanently remove integration?")}
          </h2>
          <p>
            <strong>{removing?.name}</strong>
            <br />
            {removing?.baseUrl}
          </p>
          <p id="integration-removal-description">
            {t(
              "Only this MediaHub integration, its stored token and cached resources, appdata and gallery are removed. FjordHub, its apps and remote files are not uninstalled or changed. You can connect it again manually later.",
            )}
          </p>
          <div className="button-row">
            <button
              type="button"
              autoFocus
              disabled={busy}
              onClick={() => setRemoving(null)}
            >
              {t("Cancel")}
            </button>
            <button
              type="button"
              className="danger"
              disabled={busy}
              onClick={() => void removeIntegration()}
            >
              {busy ? t("Working…") : t("Permanently remove integration")}
            </button>
          </div>
        </div>
      </dialog>
      {visibleItems.map((row) => (
        <Panel key={row.id} title={row.name}>
          <div className="stack integration-details">
            <div>
              <strong>{label(row.snapshot.status)}</strong>
              <p className="muted">{row.baseUrl}</p>
              <div className="button-row">
                {!integrationId && (
                  <Link to={`/integrations/${encodeURIComponent(row.id)}`}>
                    {t("FjordHub overview")}
                  </Link>
                )}
                {fjordHubLink(row.baseUrl) && (
                  <a
                    className="text-link"
                    href={fjordHubLink(row.baseUrl)!}
                    target="_blank"
                    rel="noopener noreferrer"
                  >
                    {t("Open {app} in a new tab", { app: "FjordHub" })} <ArrowUpRight size={14} />
                  </a>
                )}
              </div>
            </div>
            {row.snapshot.stale && (
              <p role="status">
                {t(
                  "Showing the last successful snapshot; these values are not live.",
                )}
              </p>
            )}
            {(row.snapshot.stale || ["offline","timeout","rate_limited","authentication_failed","lan_access_denied","credentials_unavailable","invalid_response"].includes(row.snapshot.status)) && row.enabled && (
              <div className="fjord-recovery">
                <p>{!administrator ? t("Ask the administrator to check the FjordHub connection.") : ["authentication_failed","lan_access_denied","credentials_unavailable"].includes(row.snapshot.status)?
                  t("Check the access token and LAN permission on FjordHub. Confirm a replacement before changing the saved connection."):
                  t("Check that FjordHub is running at the address above. You can reconnect with the saved key without reinstalling its apps.")}</p>
                {row.nextSync>0&&row.tokenConfigured&&<p>{t("Next automatic check · {time}",{time:new Date(row.nextSync*1000).toLocaleString(getLocale())})}</p>}
                {administrator&&integrationId&&["authentication_failed","lan_access_denied","credentials_unavailable"].includes(row.snapshot.status)&&<Link className="text-link" to="/integrations">{t("Review connection settings")}</Link>}
              </div>
            )}
            {row.snapshot.failed_endpoint && (
              <p>
                {t("Endpoint requiring attention: ")}
                {row.snapshot.failed_endpoint}
              </p>
            )}
            <dl>
              <dt>{t("Access Token")}</dt>
              <dd>
                {row.tokenConfigured ? t("Configured") : t("Not configured")}
              </dd>
              <dt>{t("Last successful sync")}</dt>
              <dd>
                {row.lastSuccessfulSync
                  ? new Date(row.lastSuccessfulSync).toLocaleString(getLocale())
                  : t("Not yet verified")}
              </dd>
              <dt>{t("Version")}</dt>
              <dd>{hubRevision(row.snapshot)}</dd>
              <dt>{t("API version")}</dt>
              <dd>{row.snapshot.api_version || t("Unverified")}</dd>
            </dl>
            {administrator && (<>
            <div className="button-row">
              {!row.enabled && (
                <button
                  disabled={busy}
                  onClick={() =>
                    void detect({
                      name: row.name,
                      baseUrl: row.baseUrl,
                      allowHttp: row.allowHttp,
                    })
                  }
                >
                  {t("Find and reconnect FjordHub")}
                </button>
              )}
              {["timeout","offline","invalid_response"].includes(row.snapshot.status)&&!row.snapshot.retry_after&&row.enabled&&row.tokenConfigured ? (
                <button type="button" className="primary" disabled={busy} onClick={()=>void manage(row.id,"reconnect")}>
                  {busy?t("Working…"):t("Reconnect using the saved key")}
                </button>
              ):(
                <button
                  disabled={busy || !row.enabled || !row.tokenConfigured}
                  onClick={() => void manage(row.id, "refresh")}
                >
                  {t("Refresh")}
                </button>
              )}
              <button
                disabled={busy || !row.enabled}
                onClick={() => void manage(row.id, "disconnect")}
              >
                {t("Disconnect")}
              </button>
              <button
                type="button"
                className="danger"
                disabled={busy || row.enabled || row.managedByEnvironment}
                onClick={() => {
                  setFailure("");
                  setRemoving(row);
                }}
              >
                {t("Permanently remove integration")}
              </button>
            </div>
            <small className="muted">
              {row.managedByEnvironment
                ? t(
                    "Configured by the server environment. Remove FJORDHUB_BASE_URL and FJORDHUB_ACCESS_TOKEN (including MEDIAHUB_ aliases) and restart MediaHub before removing this entry.",
                  )
                : row.enabled
                  ? t(
                      "Disconnect first to permanently remove this entry from MediaHub. FjordHub and its apps will not be changed.",
                    )
                  : t(
                      "Disconnect keeps this entry. Permanent removal only clears its local MediaHub data.",
                    )}
            </small>
            </>)}
            <small className="muted">
              {row.enabled &&
              row.snapshot.capabilities?.includes("docker.resources.read")
                ? row.snapshot.stale
                  ? t(
                      "Connection interrupted. Showing the last measurements while retrying automatically.",
                    )
                  : t("Live resource updates approximately every 10 seconds.")
                : t("Status updates automatically.")}{" "}
              {t("Provider retry delays are respected.")}
            </small>
            {(row.snapshot.warnings || []).map((warning, i) => (
              <p role="note" key={i}>
                {translateText(warning)}
              </p>
            ))}
            {row.enabled && row.tokenConfigured && (integrationId || !row.snapshot.capabilities?.includes("docker.resources.read")) && (
              <FjordDirectory row={row} apps={fjordHubApps(row)} installed={installedFjordHubApps(row)}/>
            )}
            {!!row.snapshot.storage?.length && (
              <>
                <h3>{t("External storage · read-only")}</h3>
                {row.snapshot.storage.map((storage, i) => (
                  <div key={String(storage.id ?? i)}>
                    <strong>{storage.name || storage.id}</strong>
                    <p>
                      {bytes(Number(storage.used_bytes || 0))}
                      {t(" used ·")} {bytes(Number(storage.free_bytes || 0))}
                      {t(" free ·")} {bytes(Number(storage.total_bytes || 0))}
                      {t(" total")}
                    </p>
                    {Number(storage.total_bytes) > 0 && (
                      <progress
                        aria-label={t("{value0} usage", {
                          value0: storage.name || "Storage",
                        })}
                        max={Number(storage.total_bytes)}
                        value={Number(storage.used_bytes || 0)}
                      />
                    )}
                  </div>
                ))}
              </>
            )}
            {!!Object.keys(row.snapshot.metrics || {}).length && (
              <>
                <h3>{t("Metrics")}</h3>
                <dl>
                  {Object.entries(row.snapshot.metrics || {}).map(
                    ([key, value]) => (
                      <div key={key}>
                        <dt>
                          {key.replaceAll("_", " ").replace(/([A-Z])/g, " $1")}
                        </dt>
                        <dd>
                          {key.endsWith("Bytes")
                            ? bytes(value)
                            : key.endsWith("Percent")
                              ? t("{value0}%", {
                                  value0: value.toLocaleString(getLocale(), {
                                    minimumFractionDigits: 1,
                                    maximumFractionDigits: 1,
                                    useGrouping: false,
                                  }),
                                })
                              : value}
                        </dd>
                      </div>
                    ),
                  )}
                </dl>
              </>
            )}
            <FjordFlix integration={row.id} data={row.snapshot.fjordflix} />
            <FjordHubUpdates row={row} administrator={administrator} />
            <AppLaunchSettings
              row={row}
              administrator={administrator}
              username={username}
              reload={reload}
            />
            {!!row.snapshot.events?.length && (
              <>
                <h3>{t("FjordHub events")}</h3>
                {row.snapshot.events.map((event, i) => (
                  <p key={String(event.id ?? i)}>
                    {t("FjordHub · ")}
                    {translateText(event.message) || event.type}
                  </p>
                ))}
              </>
            )}
          </div>
        </Panel>
      ))}
    </LayoutGroup>
  );
}

export function FjordHubHome({
  administrator,
  username,
}: {
  administrator: boolean;
  username: string;
}) {
  const { integrationId } = useParams();
  return (
    <IntegrationsPage
      integrationId={integrationId}
      administrator={administrator}
      username={username}
      showTokenGuide={false}
    />
  );
}
