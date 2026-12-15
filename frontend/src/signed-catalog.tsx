import { useCallback, useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { RefreshCw, ShieldCheck, ShieldAlert } from "lucide-react";
import { api } from "./api";
import { t, getLocale } from "./i18n";
import { NotificationPopup } from "./notification-popup";
import "./signed-catalog.css";

const endpoint = "/app-packages/catalog";
const known = {
  mediaupload: "MediaUpload",
  "video-downloader": "Video Downloader",
  "plex-gpu-transcoder": "Plex GPU Transcoder",
};
export type CatalogApp = keyof typeof known;
export type Release = {
  app: string;
  version: string;
  sha256: string;
  minimumHub: string;
  eligible: boolean;
  reason: string | null;
};
export type Channel = {
  state:
    "online" | "offline" | "rejected" | "cache-error" | "bundled" | "cached";
  source: "github" | "cached" | "bundled";
  sequence: number | null;
  keyId: string | null;
  publishedAt: number | null;
  verifiedAt: number | null;
  checkedAt: number | null;
  digest: string | null;
  apps: Release[];
  hubVersion: string;
  hostReady: boolean;
};

export function usePackageCatalog() {
  const [catalog, setCatalog] = useState<Channel>();
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [feedback, setFeedback] = useState(false);
  const pending = useRef<AbortController | null>(null);
  const check = useCallback(async (manual = false) => {
    if (pending.current) return;
    const controller = new AbortController();
    pending.current = controller;
    setLoading(true);
    setFeedback(false);
    try {
      const result = await api<Channel>(
        manual ? endpoint + "/refresh" : endpoint,
        manual ? "POST" : "GET",
        undefined,
        controller.signal,
      );
      if (!controller.signal.aborted) {
        if (!Array.isArray(result.apps))
          throw new Error(t("The catalog response is incomplete."));
        setCatalog(result);
        setError("");
        setFeedback(manual);
      }
    } catch (e) {
      if (!controller.signal.aborted) setError((e as Error).message);
    } finally {
      if (pending.current === controller) pending.current = null;
      if (!controller.signal.aborted) setLoading(false);
    }
  }, []);
  useEffect(() => {
    void check();
    const refresh = () => {
      if (!document.hidden) void check();
    };
    const timer = window.setInterval(refresh, 90000);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", refresh);
      pending.current?.abort();
      pending.current = null;
    };
  }, [check]);
  return { catalog, loading, error, feedback, check };
}

function date(timestamp: number) {
  return new Date(timestamp * 1000).toLocaleString(getLocale(), {
    dateStyle: "medium",
    timeStyle: "short",
  });
}

export function eligible(
  channel: Channel | undefined,
  app: string,
  error = "",
) {
  const row = channel?.apps.find((item) => item.app === app);
  return (
    !error &&
    channel?.state === "online" &&
    channel.hostReady &&
    channel.source === "github" &&
    !!channel.digest &&
    /^[a-f0-9]{64}$/.test(channel.digest) &&
    Object.hasOwn(known, app) &&
    !!row?.eligible &&
    !row.reason
  );
}

function reason(item: Release, hubVersion: string) {
  switch (item.reason) {
    case "hub":
      return t(
        "Requires MediaHub {required} or later. This server runs {actual}.",
        { required: item.minimumHub, actual: hubVersion },
      );
    case "installer":
      return t("Update MediaHub to support this installer.");
    case "downgrade":
      return t("A newer version is already installed.");
    case "installed-version":
      return t("The installed version could not be verified.");
    default:
      return "";
  }
}

function statusText(state: Channel["state"]) {
  return {
    online: t("Signature verified"),
    offline: t("No connection to GitHub"),
    rejected: t("Catalog rejected"),
    "cache-error": t("Catalog could not be saved"),
    cached: t("Saved catalog"),
    bundled: t("Catalog supplied with MediaHub"),
  }[state];
}

type Props = ReturnType<typeof usePackageCatalog> & {
  app?: CatalogApp;
  plexId?: string;
};

export function CatalogPanel({
  catalog,
  loading,
  error,
  feedback,
  check,
  app,
  plexId,
}: Props) {
  const rows = catalog?.apps.filter((row) => !app || row.app === app) ?? [];
  const online = catalog?.state === "online" && !error;
  const status = error
    ? t("Catalog status unavailable")
    : catalog
      ? statusText(catalog.state)
      : t("Checking the catalog…");
  const heading = app ? known[app] : t("Signed app catalog");
  return (
    <section
      className={"signed-catalog" + (app ? " single" : " panel")}
      aria-label={heading}
    >
      {feedback && (
        <NotificationPopup
          tone={online ? "success" : "danger"}
          replaceKey="signed-catalog"
        >
          {status}
        </NotificationPopup>
      )}
      <header>
        <div>
          <h3>
            {online ? <ShieldCheck size={18} /> : <ShieldAlert size={18} />}
            {heading}
          </h3>
          <p role="status">
            {status}
            {catalog?.sequence
              ? " · " + t("Revision {n}", { n: catalog.sequence })
              : ""}
          </p>
        </div>
        <button
          type="button"
          onClick={() => void check(true)}
          disabled={loading}
        >
          <RefreshCw size={16} aria-hidden="true" />
          {t("Refresh catalog")}
        </button>
      </header>
      {catalog?.verifiedAt ? (
        <p className="muted">
          {t("Last verified on {date}", { date: date(catalog.verifiedAt) })}
        </p>
      ) : catalog?.publishedAt ? (
        <p className="muted">
          {t("Included with MediaHub · published {date}", {
            date: date(catalog.publishedAt),
          })}
        </p>
      ) : null}
      {catalog?.state === "rejected" && (
        <p>
          {t(
            "The signature, version or contents could not be verified. The last trusted release is preserved.",
          )}
        </p>
      )}
      {catalog && !catalog.hostReady && (
        <p>
          {t(
            "Wait for server preparation or update the Linux installer in MediaHub.",
          )}
        </p>
      )}
      {!online && (catalog || error) && (
        <p>
          {t(
            "Read only. Refresh the catalog before installing or updating a package.",
          )}
        </p>
      )}
      {error && <p className="muted">{t(error)}</p>}
      {catalog && app && !rows.length && (
        <p>{t("This package is missing from the checked catalog.")}</p>
      )}
      {catalog &&
        rows.map((row) => {
          const recognized = Object.hasOwn(known, row.app);
          const name = recognized ? known[row.app as CatalogApp] : row.app;
          const path =
            row.app === "plex-gpu-transcoder"
              ? plexId
                ? "/apps/" + encodeURIComponent(plexId) + "#plex-acceleration"
                : ""
              : recognized
                ? "/store/" + row.app
                : "";
          const why = reason(row, catalog.hubVersion);
          return (
            <div key={row.app} className="catalog-item">
              <div>
                <strong>
                  {app
                    ? t("Package version {version}", { version: row.version })
                    : name + " · " + row.version}
                </strong>
                <p className={why ? "" : "muted"}>
                  {why ||
                    t("Requires MediaHub {version} or later", {
                      version: row.minimumHub,
                    })}
                </p>
                {!app && row.app === "plex-gpu-transcoder" && !plexId && (
                  <p>{t("Connect Plex to check the GPU on its server.")}</p>
                )}
                <details>
                  <summary>{t("Package checksum")}</summary>
                  <code dir="ltr">SHA-256 · {row.sha256}</code>
                  <small>
                    {t("Signing key")} · {catalog.keyId}
                  </small>
                </details>
              </div>
              {!app && path && eligible(catalog, row.app, error) && (
                <Link to={path}>{t("Review {name}", { name })}</Link>
              )}
            </div>
          );
        })}
    </section>
  );
}

export function CatalogOverview({ plexId }: { plexId?: string }) {
  const channel = usePackageCatalog();
  return <CatalogPanel {...channel} plexId={plexId} />;
}
