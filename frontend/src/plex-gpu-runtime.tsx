import { useState, type ReactNode } from "react";
import { Activity, History, Cpu } from "lucide-react";
import type { Runtime } from "./runtime";
import { PlexGPUHistory, PlexGPUSessions } from "./plex-gpu-sessions";
import { Panel } from "./phase2";
import { getLocale, t } from "./i18n";
import { safeAppUrl } from "./app-uptime";

export function PlexGPUPanel({
  report,
  extraCards,
}: {
  report: Runtime;
  appId?: string;
  extraCards?: ReactNode;
}) {
  const [view, setView] = useState<"live" | "history" | "gpu">("live");
  const gpu = report.gpu;
  const dashboard = safeAppUrl(report.url, "org.mediahub.plex-gpu-transcoder");
  const url = dashboard ? new URL(dashboard) : null;
  url?.searchParams.set("lang", getLocale().slice(0, 2));
  // Expiry and the next poll happen together. Retain the last layout while fetching.
  const hasObservation = report.available;
  const stale = hasObservation && !!report.observationHealth;
  const jobs = hasObservation ? gpu?.activeJobs : null;
  const stopped = hasObservation && report.state === "stopped";
  const encoding = !stale && !stopped && (jobs ?? 0) > 0;
  const activity = stale
    ? t("Last observation")
    : stopped
      ? t("Stopped")
      : encoding
        ? t("Encoding now")
        : jobs === 0 && gpu?.linked
          ? t("Ready · no active jobs")
          : t("Status unavailable");
  const checked =
    hasObservation && report.observedAt
      ? new Date(report.observedAt * 1000).toLocaleTimeString()
      : null;
  const value = (number: number | null | undefined, suffix = "") =>
    number == null ? t("Not observed") : `${Math.round(number)}${suffix}`;
  const queued = gpu?.jobs?.filter((item) => item.status === "starting") || [];
  const waits = queued.flatMap((item) =>
    item.queueSeconds != null ? [item.queueSeconds] : [],
  );
  const overview = [
    ["Active playbacks", hasObservation ? gpu?.activePlaybacks : null, ""],
    ["Active GPU jobs", jobs, ""],
    ["GPU encoder", hasObservation ? gpu?.encoderPercent : null, " %"],
    ["Graphics memory", hasObservation ? gpu?.memoryUsedMiB : null, " MiB"],
  ] as const;
  return (
    <div className="stack plex-gpu-view">
      <header className="runtime-summary">
        <div>
          <h1>Plex GPU Transcoder</h1>
          <p>
            {checked
              ? t("Updated at {time}", { time: checked })
              : t("Status unavailable")}
          </p>
        </div>
        <div
          className={`runtime-health ${encoding ? "healthy" : ""}`}
          role="status"
        >
          {activity}
        </div>
      </header>
      <dl className="plex-gpu-overview">
        {overview.map(([label, number, suffix]) => (
          <div key={label}>
            <dt>{t(label)}</dt>
            <dd>{number == null ? "—" : value(number, suffix)}</dd>
          </div>
        ))}
      </dl>
      {hasObservation && !stale && !stopped && queued.length > 0 && (
        <p role="status">
          {t("Preparing {count} jobs. Longest wait before encoding", {
            count: queued.length,
          })}{" "}
          ·{" "}
          {waits.length === queued.length
            ? value(Math.max(...waits), " s")
            : t("Not observed")}
        </p>
      )}
      <nav className="plex-gpu-navigation" aria-label={t("Transcoder views")}>
        {(
          [
            ["live", "Now playing", Activity],
            ["history", "History", History],
            ["gpu", "GPU", Cpu],
          ] as const
        ).map(([key, label, Icon]) => (
          <button
            key={key}
            type="button"
            aria-pressed={view === key}
            onClick={() => setView(key)}
          >
            <Icon size={16} aria-hidden="true" />
            {t(label)}
          </button>
        ))}
      </nav>
      {view === "live" && (
        <PlexGPUSessions
          playbacks={gpu?.playbacks}
          count={gpu?.activePlaybacks}
          available={gpu?.playbackAvailable}
          hasObservation={hasObservation}
        />
      )}
      {view === "history" && (
        <PlexGPUHistory
          playbacks={gpu?.playbacks}
          jobs={gpu?.jobs}
          hasObservation={hasObservation}
        />
      )}
      <div hidden={view !== "gpu"}>
        <div className="stack">
          <div className="runtime-panels">
            <Panel title={t("NVIDIA GPU")}>
              <dl>
                <div className="runtime-row">
                  <dt>{t("Graphics card")}</dt>
                  <dd>{gpu?.name || t("Not observed")}</dd>
                </div>
                <div className="runtime-row">
                  <dt>{t("Driver")}</dt>
                  <dd>{gpu?.driver || t("Not observed")}</dd>
                </div>
                <div className="runtime-row">
                  <dt>{t("Last successful NVENC test")}</dt>
                  <dd>
                    {gpu?.lastTestAt ? (
                      <>
                        {new Date(gpu.lastTestAt * 1000).toLocaleString(
                          getLocale(),
                        )}{" "}
                        · {gpu.testDriver || t("Not observed")}
                      </>
                    ) : (
                      t("No confirmed test yet")
                    )}
                  </dd>
                </div>
                <div className="runtime-row">
                  <dt>{t("GPU encoder")}</dt>
                  <dd>
                    {value(hasObservation ? gpu?.encoderPercent : null, " %")}
                  </dd>
                </div>
                <div className="runtime-row">
                  <dt>{t("Graphics memory")}</dt>
                  <dd>
                    {value(hasObservation ? gpu?.memoryUsedMiB : null)} /{" "}
                    {value(hasObservation ? gpu?.memoryTotalMiB : null, " MiB")}
                  </dd>
                </div>
                <div className="runtime-row">
                  <dt>{t("Temperature")}</dt>
                  <dd>
                    {value(hasObservation ? gpu?.temperature : null, " °C")}
                  </dd>
                </div>
              </dl>
              <p className="muted">
                {t("GPU usage includes other applications sharing the card.")}
              </p>
            </Panel>
            <Panel title={t("Plex connection")}>
              <dl>
                <div className="runtime-row">
                  <dt>{t("Connection")}</dt>
                  <dd>
                    {gpu?.linked
                      ? t("Connected")
                      : t("Waiting for Plex connection")}
                  </dd>
                </div>
                <div className="runtime-row">
                  <dt>{t("Transcode jobs")}</dt>
                  <dd>{jobs ?? t("Not observed")}</dd>
                </div>
              </dl>
              {hasObservation && gpu?.bufferSeconds != null && (
                <p>
                  {t("Starting buffer: {seconds} sec.", {
                    seconds: Math.round(gpu.bufferSeconds),
                  })}
                </p>
              )}
              {url && (
                <a href={url.href} target="_blank" rel="noopener noreferrer">
                  {t("Open GPU dashboard on local network")} ↗
                </a>
              )}
              <p className="muted">
                {t(
                  gpu?.hdrToneMapping
                    ? "HDR10 and HLG use GPU tone mapping to SDR. Unsupported jobs use Plex's original transcoder."
                    : "HDR GPU conversion is unavailable. HDR jobs use Plex's original transcoder.",
                )}
              </p>
            </Panel>
          </div>
          {extraCards}
        </div>
      </div>
    </div>
  );
}
