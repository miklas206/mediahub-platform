import { useCallback, useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { Files, RefreshCw } from "lucide-react";
import { api } from "./api";
import { useConfirm } from "./confirmation-dialog";
import { NotificationPopup } from "./notification-popup";
import { t } from "./i18n";
import { CopySummary, working, type CopyJob } from "./storage-copy-view";
import "./storage-copy.css";

const endpoint = "/container-apps/jellyfin/storage-copy";
interface Report {
  installed: boolean;
  appId?: string;
  stopped?: boolean;
  desiredRunning?: boolean;
  mounted?: boolean;
  source?: string;
  locations?: { id: string; label: string; path: string }[];
  job?: CopyJob;
}
type Action = "copy" | "cancel" | "activate" | "check" | "recover" | "stop";

export function StorageCopy() {
  const [report, setReport] = useState<Report>();
  const [issue, setIssue] = useState("");
  const [pending, setPending] = useState(false);
  const [storageId, setStorageId] = useState("");
  const [folder, setFolder] = useState("");
  const [notice, setNotice] = useState<{ error: boolean; text: string }>();
  const request = useRef<AbortController | null>(null);
  const confirm = useConfirm();
  const load = useCallback(async () => {
    request.current?.abort();
    const active = new AbortController();
    request.current = active;
    try {
      const data = await api<Report>(endpoint, "GET", undefined, active.signal);
      if (active.signal.aborted) return;
      setReport(data);
      setIssue("");
    } catch (error) {
      if (!active.signal.aborted) setIssue((error as Error).message);
    } finally {
      if (request.current === active) request.current = null;
    }
  }, []);
  const job = report?.job;
  const phase = job?.phase;
  const busy = working(phase);
  const waiting = ["review", "ready"].includes(phase ?? "");
  const mustStop =
    report?.installed && (!report.stopped || report.desiredRunning);
  const location =
    report?.locations?.find((l) => l.id === storageId) ??
    report?.locations?.[0];
  useEffect(() => {
    void load();
    return () => request.current?.abort();
  }, [load]);
  useEffect(() => {
    if (pending) return;
    const refresh = () => {
      if (!document.hidden && !request.current) void load();
    };
    const timer = window.setInterval(refresh, busy ? 1500 : 15000);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", refresh);
    };
  }, [busy, load, pending]);
  const act = async (action: Action) => {
    if (pending) return;
    const explanation = {
      copy: t(
        "Create the new copy? The original folder stays connected. Jellyfin remains stopped.",
      ),
      activate: t(
        "Switch Jellyfin to the verified copy? The stopped container will be replaced using the same image. All original files are kept.",
      ),
      cancel: t(
        "Cancel this operation? The original stays connected. Any files already copied are kept.",
      ),
      recover: t(
        "Check the two containers and restore the previous connection if the switch is incomplete? Both folders are preserved.",
      ),
      stop: t(
        "Keep Jellyfin stopped until you start it again? Any playing sessions will end.",
      ),
      check: "",
    }[action];
    const button = {
      copy: t("Create copy"),
      activate: t("Activate copy"),
      cancel: t("Cancel operation"),
      recover: t("Check and recover"),
      stop: t("Stop Jellyfin"),
      check: "",
    }[action];
    if (
      explanation &&
      !(await confirm(
        [explanation, action !== "stop" && job?.destination]
          .filter(Boolean)
          .join("\n"),
        {
          title: button,
          confirmLabel: button,
          danger: ["activate", "stop", "recover"].includes(action),
        },
      ))
    )
      return;
    setPending(true);
    setNotice(undefined);
    request.current?.abort();
    try {
      if (action === "stop" && report?.appId) {
        await api(
          "/apps/" + encodeURIComponent(report.appId) + "/actions/stop",
          "POST",
        );
        setNotice({ error: false, text: t("Jellyfin stop requested") });
      } else {
        const data =
          action === "check"
            ? { action, storageId: location?.id, folder }
            : {
                action,
                operationId: job?.operationId,
                ...(action === "cancel" ? {} : { confirm: true }),
                ...(["copy", "activate"].includes(action)
                  ? { sha256: job?.sha256 }
                  : {}),
              };
        const next = await api<CopyJob>(endpoint, "POST", data);
        setReport((old) => old && { ...old, job: next });
      }
    } catch (error) {
      setNotice({ error: true, text: (error as Error).message });
    } finally {
      await load();
      setPending(false);
    }
  };
  const valid = /^[a-zA-Z0-9][a-zA-Z0-9_-]{0,39}$/.test(folder);
  const enabled = !issue && !pending && !mustStop && report?.mounted === true;
  return (
    <section className="panel copy-guide" aria-labelledby="copy-title">
      {notice && (
        <NotificationPopup tone={notice.error ? "danger" : "success"}>
          {notice.text}
        </NotificationPopup>
      )}
      <header className="panel-heading">
        <h3 id="copy-title">
          <Files size={20} aria-hidden="true" />
          {t("Copy Jellyfin app data")}
        </h3>
        <button
          type="button"
          onClick={() => void load()}
          disabled={pending}
          aria-label={t("Refresh copy status")}
        >
          <RefreshCw size={17} aria-hidden="true" />
        </button>
      </header>
      <p>
        {t(
          "Copy the library index, settings and cache to one private folder. The films and series stay where they are. MediaHub keeps the original.",
        )}
      </p>
      {issue && (
        <p role="status">
          {t("Status unavailable. Refresh before continuing.")} {t(issue)}
        </p>
      )}
      {!report && !issue && <p>{t("Loading…")}</p>}
      {report && !report.installed && (
        <Link to="/apps/install/jellyfin">
          {t("Install Jellyfin in MediaHub before copying its data.")}
        </Link>
      )}
      {report?.installed && (
        <>
          <ol className="copy-stages">
            {[t("Inspect"), t("Copy"), t("Activate")].map((label, i) => (
              <li
                key={i}
                aria-current={
                  i ===
                  ([
                    "ready",
                    "activating",
                    "complete",
                    "recovery",
                    "recovering",
                  ].includes(phase ?? "")
                    ? 2
                    : ["review", "copying", "verifying"].includes(phase ?? "")
                      ? 1
                      : 0)
                    ? "step"
                    : undefined
                }
              >
                {i + 1}. {label}
              </li>
            ))}
          </ol>
          {job?.operationId && <CopySummary job={job} />}
          {phase === "recovery" ? (
            <div className="actions">
              <button
                type="button"
                disabled={pending || !!issue}
                onClick={() => void act("recover")}
              >
                {t("Check and recover")}
              </button>
            </div>
          ) : (
            <>
              {!busy && (
                <>
                  {report.mounted === false && (
                    <p>
                      {t(
                        "Reconnect the approved app storage and verify write access.",
                      )}
                    </p>
                  )}
                  {mustStop && (
                    <div className="copy-stop">
                      <p>
                        {report.stopped
                          ? t(
                              "The container is stopped, but automatic start is still requested. Confirm that Jellyfin should stay stopped.",
                            )
                          : t(
                              "Stop Jellyfin so the database stays unchanged during the copy.",
                            )}
                      </p>
                      <button
                        type="button"
                        disabled={pending || !!issue || !report.appId}
                        onClick={() => void act("stop")}
                      >
                        {report.stopped
                          ? t("Keep Jellyfin stopped")
                          : t("Stop Jellyfin")}
                      </button>
                    </div>
                  )}
                  {!waiting && (
                    <form
                      onSubmit={(event) => {
                        event.preventDefault();
                        if (valid && enabled && location) void act("check");
                      }}
                    >
                      <p>
                        {t("Active app folder")} <code>{report.source}</code>
                      </p>
                      <div className="copy-inputs">
                        <label>
                          {t("Approved storage")}
                          <select
                            value={location?.id ?? ""}
                            required
                            disabled={pending}
                            onChange={(event) =>
                              setStorageId(event.target.value)
                            }
                          >
                            {report.locations?.map((l) => (
                              <option key={l.id} value={l.id}>
                                {t(l.label)} · {l.path}
                              </option>
                            ))}
                          </select>
                        </label>
                        <label>
                          {t("New folder suffix")}
                          <input
                            required
                            autoComplete="off"
                            maxLength={40}
                            disabled={pending}
                            value={folder}
                            placeholder="Jellyfin-2"
                            onChange={(e) => setFolder(e.target.value)}
                            aria-invalid={!!folder && !valid}
                            aria-describedby="copy-suffix-help"
                          />
                        </label>
                      </div>
                      <small id="copy-suffix-help" className="muted">
                        {t(
                          "Start with a letter or number. Use A–Z, 0–9, hyphens or underscores. The destination must be empty.",
                        )}
                      </small>
                      {!location ? (
                        <p>
                          {t(
                            "No approved app data folder is available on this host.",
                          )}
                        </p>
                      ) : (
                        valid && (
                          <code>
                            {location.path}/mediahub-jellyfin-{folder}
                          </code>
                        )
                      )}
                      <div>
                        <button
                          type="submit"
                          className="primary"
                          disabled={!enabled || !valid || !location}
                        >
                          {t("Check space and contents")}
                        </button>
                      </div>
                    </form>
                  )}
                </>
              )}
              <div className="actions">
                {waiting && (
                  <button
                    type="button"
                    className="primary"
                    disabled={
                      !enabled ||
                      !job?.sha256 ||
                      (phase === "ready" && job.sha256 !== job.copySha256)
                    }
                    onClick={() =>
                      void act(phase === "review" ? "copy" : "activate")
                    }
                  >
                    {phase === "review" ? t("Create copy") : t("Activate copy")}
                  </button>
                )}
                {(waiting ||
                  ["checking", "copying", "verifying"].includes(
                    phase ?? "",
                  )) && (
                  <button
                    type="button"
                    disabled={pending || !!issue}
                    onClick={() => void act("cancel")}
                  >
                    {t("Cancel operation")}
                  </button>
                )}
                {phase === "complete" && (
                  <Link to="/apps/install/jellyfin">{t("Go to Jellyfin")}</Link>
                )}
              </div>
            </>
          )}
        </>
      )}
    </section>
  );
}
