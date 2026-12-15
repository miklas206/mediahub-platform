import { CheckCircle2, Files, ShieldCheck } from "lucide-react";
import { getLocale, t } from "./i18n";
import { bytes } from "./format";

export interface CopyJob {
  operationId: string;
  phase: string;
  folder?: string;
  source?: string;
  destination?: string;
  bytes?: number;
  files?: number;
  requiredBytes?: number;
  freeBytes?: number;
  sha256?: string;
  copySha256?: string;
  processedBytes?: number;
  processedFiles?: number;
  partial?: boolean;
  message?: string;
  updatedAt?: number;
}

export const working = (phase?: string) =>
  ["checking", "copying", "verifying", "activating", "recovering"].includes(
    phase ?? "",
  );

export function copyTitle(phase: string) {
  const labels: Record<string, string> = {
    checking: t("Inspecting the source"),
    review: t("Review before copying"),
    copying: t("Copying the app folder"),
    verifying: t("Checking both folders"),
    ready: t("Copy verified · awaiting activation"),
    activating: t("Switching folders"),
    complete: t("Copy activated"),
    failed: t("The operation stopped"),
    interrupted: t("Copy interrupted"),
    cancelled: t("Cancelled"),
    recovery: t("Restore the folder connection"),
    recovering: t("Checking the previous connection"),
    restored: t("Previous folder restored"),
  };
  return labels[phase] ?? t("Unknown");
}

export function CopySummary({ job }: { job: CopyJob }) {
  const busy = working(job.phase);
  const check =
    ["ready", "complete", "activating"].includes(job.phase) &&
    !!job.sha256 &&
    job.sha256 === job.copySha256;
  const counted = ["copying", "verifying"].includes(job.phase) && !!job.bytes;
  return (
    <div className="copy-report">
      <h4 aria-live="polite">
        {job.phase === "complete" ? (
          <CheckCircle2 size={18} />
        ) : check ? (
          <ShieldCheck size={18} />
        ) : (
          <Files size={18} />
        )}
        {copyTitle(job.phase)}
      </h4>
      {job.message && <p>{t(job.message)}</p>}
      {job.updatedAt && (
        <small className="muted">
          {new Date(job.updatedAt * 1000).toLocaleString(getLocale())}
        </small>
      )}
      {busy && (
        <div className="copy-progress">
          <progress
            aria-label={copyTitle(job.phase)}
            value={counted ? job.processedBytes : undefined}
            max={counted ? job.bytes : undefined}
          />
          {["checking", "copying", "verifying"].includes(job.phase) && (
            <span>
              {bytes(job.processedBytes ?? 0)}
              {counted ? " / " + bytes(job.bytes) : ""} ·{" "}
              {t("{count} files", { count: job.processedFiles ?? 0 })}
            </span>
          )}
        </div>
      )}
      {job.partial && !busy && (
        <p>
          {t(
            "An incomplete copy may remain at the destination. Check it before retrying with a new folder name.",
          )}
        </p>
      )}
      {(job.source || job.destination) && (
        <dl className="copy-folders">
          <div>
            <dt>{t("Original folder")}</dt>
            <dd>
              <code>{job.source}</code>
            </dd>
          </div>
          <div>
            <dt>{t("New folder")}</dt>
            <dd>
              <code>{job.destination}</code>
            </dd>
          </div>
        </dl>
      )}
      {job.bytes != null && (
        <dl className="copy-numbers">
          <div>
            <dt>{t("Files")}</dt>
            <dd>{job.files?.toLocaleString(getLocale())}</dd>
          </div>
          <div>
            <dt>{t("Size")}</dt>
            <dd>{bytes(job.bytes)}</dd>
          </div>
          <div>
            <dt>{t("Required incl. reserve")}</dt>
            <dd>{bytes(job.requiredBytes)}</dd>
          </div>
          <div>
            <dt>{t("Available space")}</dt>
            <dd>{bytes(job.freeBytes)}</dd>
          </div>
        </dl>
      )}
      {job.sha256 && (
        <div className="copy-digest">
          <strong>
            {check ? t("Matching SHA-256 checksums") : t("Original SHA-256")}
          </strong>
          <code dir="ltr">{job.sha256}</code>
        </div>
      )}
      {job.phase === "ready" && (
        <p>
          {t(
            "Jellyfin still uses the original. Activation checks both folders again and only changes the configuration and cache mounts. Both folders are kept.",
          )}
        </p>
      )}
      {job.phase === "complete" && (
        <p>
          {t(
            "The original is preserved. Start Jellyfin separately when you are ready to check the library.",
          )}
        </p>
      )}
    </div>
  );
}
