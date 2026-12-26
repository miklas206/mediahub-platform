import { useState, type ReactNode } from "react";
import { ChevronDown } from "lucide-react";
import { Link } from "react-router-dom";
import { ServiceIcon } from "./service-icon";
import { t } from "./startup-language";
import type { HubEntry } from "./hub-home";

const installationNames: Record<string, string> = {
  "/store/mediaseed": "MediaSeed",
  "/store/mediavpn": "MediaVPN",
  "/store/kometa": "Kometa",
  "/store/mediaupload": "MediaUpload",
  "/store/video-downloader": "Video Downloader",
  "/store/fjordhub": "FjordHub",
  "/apps/install/plex": "Plex",
  "/apps/install/jellyfin": "Jellyfin",
  "/apps/install/seedbox": "MediaSeed",
};

export function installationName(path: string) {
  return installationNames[path.replace(/\/$/, "")];
}

export function externalLabel(id: string, app: string) {
  if (
    [
      "org.mediahub.plex",
      "org.mediahub.jellyfin",
      "org.mediahub.fjordhub",
    ].includes(id)
  )
    return t("Open {app} in a new tab", { app });
}

export function Brand() {
  return (
    <div className="brand">
      <ServiceIcon packageId="mediahub" size={34} />
      <span>
        Media<span>Hub</span>
      </span>
    </div>
  );
}

export function HubTopbar({
  username,
  displayName,
  children,
  actions,
  tools,
}: {
  username: string;
  displayName: string;
  children?: ReactNode;
  actions?: ReactNode;
  tools?: ReactNode;
}) {
  return (
    <header className="topbar">
      <Link className="shell-brand" to="/" aria-label="MediaHub">
        <Brand />
      </Link>
      {children}
      <div className="topbar-right">
        {tools}
        <div className="topbar-actions">
          {actions}
          <Link
            className="topbar-account"
            to="/settings"
            aria-label={t("Account settings")}
          >
            <span className="avatar topbar-avatar">
              {username.slice(0, 1).toUpperCase()}
            </span>
            <span className="account-copy">
              <strong>{username}</strong>
              <small>{displayName}</small>
            </span>
          </Link>
        </div>
      </div>
    </header>
  );
}

export function HubFooter({ version }: { version?: string }) {
  return (
    <footer className="footer">
      <span>
        {t("MediaHub Core ")}
        <span className="muted">/</span> {version || "…"}
      </span>
      <span>{t("Self-hosted · Your media, your control")}</span>
    </footer>
  );
}
export function HubAppCard({
  entry,
  children,
  hasDetails = false,
}: {
  hasDetails?: boolean;
  entry: Pick<
    HubEntry,
    | "id"
    | "name"
    | "status"
    | "statusLabel"
    | "statusDetail"
    | "configured"
    | "description"
  >;
  children?: ReactNode;
}) {
  const [expanded, setExpanded] = useState(false);
  return (
    <article
      data-details={hasDetails ? (expanded ? "open" : "closed") : undefined}
      className={`hub-app-card ${entry.configured ? "configured" : "setup"}`}
      data-app-id={entry.id}
    >
      <div className="hub-card-main">
        <span className="hub-app-icon">
          {entry.id === "healthcheck" ? (
            <ServiceIcon packageId="healthcheck" size={29} />
          ) : (
            <ServiceIcon packageId={entry.id} size={32} />
          )}
        </span>
        <div className="hub-card-copy">
          <h3>{t(entry.name)}</h3>
          <span
            className={`hub-app-status ${entry.status}`}
            title={entry.statusDetail ? t(entry.statusDetail) : undefined}
          >
            <span />
            {t(entry.statusLabel)}
          </span>
        </div>
      </div>
      {hasDetails && (
        <button
          type="button"
          className="hub-card-details"
          aria-label={t("Details") + " · " + t(entry.name)}
          aria-expanded={expanded}
          onClick={() => setExpanded(!expanded)}
        >
          {t("Details")}
          <ChevronDown size={16} aria-hidden="true" />
        </button>
      )}
      <p className="hub-card-description">{t(entry.description)}</p>
      {children}
    </article>
  );
}
