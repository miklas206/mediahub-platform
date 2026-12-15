import { useState } from "react";
import { Copy, RefreshCw, FolderOpen } from "lucide-react";
import { api } from "./api";
import { getLocale, t } from "./i18n";
import { NotificationPopup } from "./notification-popup";
import type { StorageShare } from "./storage-settings";

type Location = { id: string; label: string; source: string; ready: boolean };
type Access = {
  status: "ready" | "unmounted" | "stopped" | "unverified" | "access-denied";
  checkedAt: number;
  canRead: boolean | null;
  canWrite: boolean | null;
};
type Measurement = Access & { folders?: (Access & { storageId: string })[] };

function Permissions({ result }: { result?: Access }) {
  const field = (label: string, enabled?: boolean | null) => (
    <span>
      {label}{" "}
      <strong className={enabled ? "status-ready" : ""}>
        {enabled == null ? t("Unknown") : enabled ? t("Yes") : t("No")}
      </strong>
    </span>
  );
  return (
    <div className="windows-rights">
      {field(t("Read"), result?.canRead)}
      {field(t("Write"), result?.canWrite)}
    </div>
  );
}

function Help({ status }: { status: Access["status"] }) {
  if (status === "unmounted")
    return (
      <p>
        {t(
          "The disk or NAS is disconnected. Reconnect it before using the share. Files may still be on the original drive.",
        )}
      </p>
    );
  if (status === "stopped")
    return (
      <p>
        {t(
          "Windows sharing is stopped. Check storage and the SMB service on the server.",
        )}
      </p>
    );
  if (status === "unverified")
    return (
      <p>
        {t(
          "MediaHub could not verify the connected folder and its permissions. Refresh storage and check again.",
        )}
      </p>
    );
  if (status === "access-denied")
    return (
      <p>
        {t(
          "The account has fewer rights here than the share allows. A subfolder may have different permissions.",
        )}
      </p>
    );
  return null;
}

function NetworkPath({ value }: { value: string }) {
  const [notice, setNotice] = useState<"ok" | "error">();
  return (
    <>
      <div className="storage-unc">
        <code dir="ltr">{value}</code>
        <button
          type="button"
          aria-label={t("Copy network path")}
          title={t("Copy network path")}
          onClick={async () => {
            setNotice(undefined);
            try {
              await navigator.clipboard.writeText(value);
              setNotice("ok");
            } catch {
              setNotice("error");
            }
          }}
        >
          <Copy size={16} aria-hidden="true" />
        </button>
      </div>
      {notice && (
        <NotificationPopup tone={notice === "ok" ? "success" : "danger"}>
          {notice === "ok"
            ? t("Network path copied")
            : t("Copy the displayed network path manually")}
        </NotificationPopup>
      )}
    </>
  );
}

export function WindowsDriveGuide({
  share,
  locations = [],
  running = true,
}: {
  share: StorageShare;
  locations?: Location[];
  running?: boolean;
}) {
  const [report, setReport] = useState<Measurement>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const location = locations.find((row) => row.id === share.storageId);
  const status =
    location?.ready === false
      ? "unmounted"
      : !running
        ? "stopped"
        : report?.status;
  const check = async () => {
    setBusy(true);
    setError("");
    setReport(undefined);
    try {
      setReport(
        await api<Measurement>(
          "/storage-control/shares/" +
            encodeURIComponent(share.name) +
            "/access",
        ),
      );
    } catch (error) {
      setError((error as Error).message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <>
      <NetworkPath value={share.unc} />
      <div className="windows-summary">
        <span>
          {t("Windows username:")} <strong>{share.username}</strong>
        </span>
        <span>
          {t("Share setting")} ·{" "}
          {t(share.readOnly ? "Read-only access" : "Read and write access")}
        </span>
      </div>
      <div className="windows-access">
        <div className="windows-check">
          <strong>{t("Server access")}</strong>
          <button type="button" disabled={busy} onClick={() => void check()}>
            <RefreshCw size={15} aria-hidden="true" />
            {busy ? t("Working…") : t("Check access")}
          </button>
        </div>
        {error && <NotificationPopup tone="danger">{error}</NotificationPopup>}
        <div aria-live="polite" aria-busy={busy}>
          {report && (
            <>
              <Permissions result={report} />
              <small className="muted">
                {t("Last checked")} ·{" "}
                {new Date(report.checkedAt * 1000).toLocaleString(getLocale())}
              </small>
            </>
          )}
          {status && <Help status={status} />}
          {report?.folders?.map((folder) => {
            const row = locations.find((l) => l.id === folder.storageId);
            const prefix = location?.source.replace(/\/$/, "") + "/";
            if (!row || !location || !row.source.startsWith(prefix))
              return null;
            const unc =
              share.unc +
              "\\" +
              row.source.slice(prefix.length).replaceAll("/", "\\");
            return (
              <div className="windows-child" key={folder.storageId}>
                <strong>
                  <FolderOpen size={16} aria-hidden="true" />
                  {t(row.label)}
                </strong>
                <NetworkPath value={unc} />
                <Permissions result={row.ready ? folder : undefined} />
                <Help status={row.ready ? folder.status : "unmounted"} />
              </div>
            );
          })}
        </div>
        <small className="muted">
          {t(
            "Checks registered folders as the sharing account without creating a file. Test the Windows login in File Explorer.",
          )}
        </small>
      </div>
      <details className="storage-guide">
        <summary>{t("Connect this folder in Windows")}</summary>
        <ol>
          <li>{t("Connect your PC to the same home network as MediaHub.")}</li>
          <li>
            {t(
              "Press Win + E and paste this path into the address bar in File Explorer.",
            )}{" "}
            <code>{share.unc}</code>
          </li>
          <li>
            {t(
              "Open File Explorer, right-click This PC and choose Map network drive.",
            )}
          </li>
          <li>
            {t(
              "Choose an unused drive letter and paste the network path above.",
            )}
          </li>
          <li>
            {t(
              "Select Reconnect at sign-in and Connect using different credentials.",
            )}
          </li>
          <li>
            {t(
              "Use the username below and the Windows sharing password you created here.",
            )}{" "}
            <strong>{share.username}</strong>
          </li>
        </ol>
        <p>
          {share.readOnly
            ? t(
                "For a read-only share, open the folder and check that its contents appear.",
              )
            : t(
                "In a folder that allows writing, create a new text document with a unique name. Save a line, reopen the file and delete only your test document.",
              )}
        </p>
        <strong>{t("Windows rejected the account")}</strong>
        <p>
          {t(
            "Your MediaHub login and NAS password are separate from the Windows sharing password.",
          )}
        </p>
        <p>
          {t(
            "If Windows reports multiple credentials, close files on this server and remove only its old connection in Credential Manager. Other mapped drives can stay connected.",
          )}
        </p>
      </details>
    </>
  );
}
