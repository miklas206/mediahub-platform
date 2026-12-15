import { useEffect, useRef, useState } from "react";
import { FolderSearch, CircleCheck, CircleHelp } from "lucide-react";
import { api } from "./api";
import { getLocale, t } from "./i18n";
import { NotificationPopup } from "./notification-popup";
import "./library-inspection.css";

const access = {
  sample: "Readable video",
  empty: "This folder is readable and empty.",
  denied:
    "Read access denied. Check the media server account and the folder permissions.",
  missing:
    "The assigned folder is missing or has changed. Check storage before scanning.",
  noSample: "Folder is readable. No video found within four levels.",
  partial: "A subfolder could not be read. Check its permissions.",
  unknown: "Could not verify access. Check the server and try again.",
};
const guidance = {
  ready: "Local server connection verified.",
  stopped: "The server is stopped. Start it to check folder access.",
  changed: "The server changed during the check. Check again.",
  missing: "The installation is missing. Check the host and the installation.",
  storage:
    "Storage could not be verified. Reconnect the drive before scanning.",
  offline:
    "No local response. Check whether the server is ready and try again.",
  timeout: "The check timed out. Check the drive connection and retry.",
  key: "Jellyfin responded. Check the library key to see scan results.",
  wizard:
    "Jellyfin is ready for first setup. Open it and create the administrator account.",
  account: "Plex responded. Check the Plex account to load its libraries.",
};
type Folder = {
  path: string;
  state: keyof typeof access;
  sample?: string;
  libraries: string[];
};
type Report = {
  state: keyof typeof guidance;
  folders?: Folder[];
  claimed?: boolean | null;
  scan?: { running: boolean; ended?: string; success: boolean | null };
  latest?: { name: string; at?: string } | null;
  total?: number;
  checkedAt?: number;
  libraries?: number;
};
function when(value?: string | number) {
  return value && Number.isFinite(new Date(value).valueOf())
    ? new Date(value).toLocaleString(getLocale())
    : t("Unknown");
}

function ScanResult({ report }: { report: Report }) {
  const { scan, latest } = report;
  return (
    <div className="folder-check-scan">
      <strong>{t("Library scan")}</strong>
      <p>
        {t(
          !scan
            ? "Scan status unavailable"
            : scan.running
              ? "Scanning now"
              : scan.success === false
                ? "The last scan did not finish. Check the Jellyfin dashboard."
                : scan.success === true
                  ? "Last scan completed"
                  : "No completed scan reported",
        )}
        {!scan?.running && scan?.ended && <> · {when(scan.ended)}</>}
      </p>
      <p>
        {latest === null ? (
          t("No movies or episodes indexed yet.")
        ) : latest?.name ? (
          <>
            {t("Latest movie or episode")} · <bdi>{latest.name}</bdi>
            {latest.at && <> · {when(latest.at)}</>}
          </>
        ) : (
          t("Latest addition unavailable")
        )}
      </p>
    </div>
  );
}
export function LibraryInspection({
  provider,
  running = true,
  url,
}: {
  provider: "plex" | "jellyfin";
  running?: boolean;
  url?: string;
}) {
  const [report, setReport] = useState<Report>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => request.current?.abort(), []);
  const check = async () => {
    request.current?.abort();
    const next = (request.current = new AbortController());
    setBusy(true);
    setError("");
    setReport(undefined);
    try {
      const result = await api<Report>(
        "/library/inspection/" + provider,
        "POST",
        undefined,
        next.signal,
      );
      if (!next.signal.aborted) setReport(result);
    } catch (failure) {
      if (!next.signal.aborted) setError((failure as Error).message);
    } finally {
      if (!next.signal.aborted) setBusy(false);
    }
  };
  return (
    <section className="folder-check">
      {error && <NotificationPopup tone="danger">{t(error)}</NotificationPopup>}
      <h3>
        <FolderSearch size={19} aria-hidden />
        {t("Check folders before scanning")}
      </h3>
      {provider === "jellyfin" && (
        <>
          {url && (
            <p>
              {t("Local address")} ·{" "}
              <bdi>
                <code>{url}</code>
              </bdi>
            </p>
          )}
          {running ? (
            <ol>
              <li>
                {t(
                  "Open Jellyfin. Create the first user in its setup wizard, or sign in as an administrator.",
                )}
              </li>
              <li>
                {t(
                  "Check the folders here. In Jellyfin, choose Add Media Library, select Movies or Shows and use a readable path below.",
                )}
              </li>
              <li>
                {t(
                  "Save and scan in Jellyfin. Save the library key in MediaHub and check again to see the latest addition.",
                )}
              </li>
            </ol>
          ) : (
            <p>{t(guidance.stopped)}</p>
          )}
        </>
      )}
      {running && (
        <>
          <p className="muted">
            {t(
              "The server checks read access and shows one video name per folder. This does not start a scan.",
            )}
          </p>
          <button type="button" disabled={busy} onClick={() => void check()}>
            {t(busy ? "Checking folders…" : "Check folder access")}
          </button>
          {report && (
            <>
              <p role="status">
                {t(guidance[report.state] || guidance.offline)}{" "}
                {report.checkedAt && when(report.checkedAt * 1000)}
              </p>
              {provider === "plex" && report.claimed != null && (
                <p>
                  {t(
                    report.claimed
                      ? "Plex is linked to an account."
                      : "Link this server under Plex account to manage its libraries.",
                  )}
                </p>
              )}
              {report.folders?.length === 0 && (
                <p>
                  {t(
                    "No read-only media folders assigned. Choose storage in the app settings.",
                  )}
                </p>
              )}
              {report.folders && report.folders.length > 0 && (
                <ul>
                  {report.folders.map((row) => {
                    const Icon = ["sample", "empty", "noSample"].includes(
                      row.state,
                    )
                      ? CircleCheck
                      : CircleHelp;
                    return (
                      <li key={row.path}>
                        <div>
                          <Icon size={17} aria-hidden />
                          <code>{row.path}</code>
                        </div>
                        {row.libraries.length > 0 ? (
                          <small>{row.libraries.join(" · ")}</small>
                        ) : (
                          report.state === "ready" && (
                            <small>{t("No library here yet")}</small>
                          )
                        )}
                        <p>
                          {t(access[row.state] || access.unknown)}
                          {row.sample && (
                            <>
                              {" "}
                              · <bdi>{row.sample}</bdi>
                            </>
                          )}
                        </p>
                      </li>
                    );
                  })}
                </ul>
              )}
              {report.total != null &&
                report.folders &&
                report.total > report.folders.length && (
                  <p>
                    {t("Showing the first {count} folders.", {
                      count: report.folders.length,
                    })}
                  </p>
                )}
              {provider === "jellyfin" && report.state === "ready" && (
                <ScanResult report={report} />
              )}
            </>
          )}
        </>
      )}
    </section>
  );
}
