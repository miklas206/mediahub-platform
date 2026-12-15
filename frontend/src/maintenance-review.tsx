import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "./api";
import { useData } from "./use-data";
import { bytes } from "./format";
import { useConfirm } from "./confirmation-dialog";
import { NotificationPopup } from "./notification-popup";
import { canRunMaintenance, cleanupSpaceMessage } from "./maintenance-health";
import { dateTime } from "./health-report";
import { t, translateText } from "./i18n";
type ImageRow = {
  component: string;
  id: string;
  tags: string[];
  sourceFingerprint: string;
  references: string[];
};
type Review = {
  images: ImageRow[];
  hasHelperLedger: boolean;
  checkedAt: number;
  revision: string;
  cacheBytes: number;
  stagingCount: number;
  packageCount: number;
};
type Operation = {
  state: string;
  message: string;
  operationId?: string;
  kind?: "preview" | "cleanup";
  reclaimedBytes?: number | null;
  review?: Review;
};
function protection(item: string) {
  const [type, id] = item.split(":");
  const options: Record<string, string> = {
    "no-ledger": t("No verified helper register"),
    compose: t("Active Compose configuration"),
    current: t("Current helper"),
    previous: t("Previous helper"),
    rollback: t("Rollback copy"),
    running: t("Running container"),
    stopped: t("Stopped container"),
    paused: t("Paused container"),
    container: t("Container"),
  };
  return (
    <li key={item}>
      {options[type] || t("Protected reference")}
      {id && (
        <>
          {" "}
          · <code>{id}</code>
        </>
      )}
    </li>
  );
}
function ReviewList({ items }: { items: ImageRow[] }) {
  return (
    <ul className="review-items">
      {items.map((row) => (
        <li key={row.id}>
          <strong>{row.tags[0]}</strong>
          <small>
            {t("Owner · MediaHub · {component}", { component: row.component })}
          </small>
          {row.references.length ? (
            <ul>{row.references.map(protection)}</ul>
          ) : (
            <span>{t("No active, stopped or rollback references")}</span>
          )}
          <details>
            <summary>{t("Image ID and source")}</summary>
            <p>
              <code>{row.id}</code>
            </p>
            <p>
              {t("Source revision or fingerprint")} ·{" "}
              <code>{row.sourceFingerprint}</code>
            </p>
          </details>
        </li>
      ))}
    </ul>
  );
}
export function reviewEligible(review: Review) {
  return (
    review.images.filter((item) => item.references.length === 0).length +
    review.packageCount +
    review.stagingCount
  );
}
export function CleanupReview({ busy }: { busy: boolean }) {
  const { data, error, poll, reload } = useData<Operation>("/maintenance");
  const confirm = useConfirm();
  const [posting, setPosting] = useState(false);
  const [pending, setPending] = useState("");
  const [failure, setFailure] = useState("");
  const [clock, setClock] = useState(Date.now);
  const started = useRef(false);
  const live = ["queued", "running"].includes(data?.state || "");
  const staleResponse = !!pending && data?.operationId !== pending;
  const locked = !canRunMaintenance(
    data,
    error,
    posting || busy || staleResponse,
  );
  const review =
    data?.state === "review" && !staleResponse ? data.review : undefined;
  const expired = !!review && clock >= review.checkedAt * 1000 + 600000;
  useEffect(() => {
    if (!pending) return;
    if (data?.operationId === pending || error) setPending("");
  }, [data, error, pending]);
  useEffect(() => {
    const timer = window.setInterval(
      () => {
        setClock(Date.now());
        poll();
      },
      live || pending ? 1900 : 13000,
    );
    return () => window.clearInterval(timer);
  }, [poll, live, pending]);
  useEffect(() => {
    if (!pending) return;
    const timeout = window.setTimeout(() => {
      setPending("");
      setFailure(t("The operation changed. Check the newest status."));
      reload();
    }, 15000);
    return () => window.clearTimeout(timeout);
  }, [pending, reload]);
  const propose = async (chosen?: Review) => {
    if (started.current || locked) return;
    started.current = true;
    setFailure("");
    try {
      if (
        chosen &&
        !(await confirm(
          t(
            "Remove only the {count} reviewed items? The host checks ownership and references again before removal. This action cannot be undone.",
            { count: reviewEligible(chosen) },
          ),
          {
            title: t("Approve this cleanup?"),
            confirmLabel: t("Remove reviewed items"),
            danger: true,
          },
        ))
      )
        return;
      setPosting(true);
      const item = chosen
        ? await api<Operation>("/maintenance/cleanup", "POST", {
            confirm: true,
            revision: chosen.revision,
            checkedAt: chosen.checkedAt,
          })
        : await api<Operation>("/maintenance", "POST", {});
      if (!item.operationId)
        throw new Error(
          t(
            "The host did not return an operation ID. Check the latest status first.",
          ),
        );
      setPending(item.operationId);
      reload();
    } catch (e) {
      setFailure((e as Error).message);
      reload();
    } finally {
      setPosting(false);
      started.current = false;
    }
  };
  return (
    <div className="cleanup-review">
      <h3>{t("Review before cleanup")}</h3>
      <p>
        {t(
          "Preview unused MediaHub images, old update downloads and complete APT archives. Media, backups, containers and the shared Docker build cache are preserved.",
        )}
      </p>
      <div className="button-row">
        <button type="button" disabled={locked} onClick={() => void propose()}>
          {t("Preview cleanup")}
        </button>
        {(error || data?.state === "invalid" || pending) && (
          <button type="button" onClick={reload}>
            {t("Refresh")}
          </button>
        )}
      </div>
      {(error || failure) && (
        <NotificationPopup tone="danger" replaceKey="cleanup-status">
          {translateText(error || failure)}
        </NotificationPopup>
      )}
      {data?.state === "unavailable" && (
        <p>
          {t(
            "The host is preparing safe cleanup. If preparation failed, retry from Updates.",
          )}{" "}
          <Link className="text-link" to="/settings?section=Updates">
            {t("Updates")}
          </Link>
        </p>
      )}
      {data?.state === "invalid" && (
        <p>
          {t(
            "The latest cleanup report could not be verified. Request a new preview.",
          )}
        </p>
      )}
      {(live || staleResponse || posting) && (
        <p role="status">
          {data?.kind === "cleanup" && !staleResponse
            ? t("The server is checking and cleaning the approved items.")
            : t("Waiting for the host to verify the plan…")}
        </p>
      )}
      {review && (
        <div className="review-plan">
          <p role="status">
            {t("Checked {time}. Nothing has been removed.", {
              time: dateTime(review.checkedAt * 1000),
            })}
          </p>
          {!review.hasHelperLedger && (
            <p>
              {t("The host has no helper register. Helper images are kept.")}
            </p>
          )}
          <h4>{t("Eligible for cleanup")}</h4>
          <p>
            {t(
              "{updates} old update files and {archives} package archives · {size}",
              {
                updates: review.stagingCount,
                archives: review.packageCount,
                size: bytes(review.cacheBytes),
              },
            )}
          </p>
          <ReviewList
            items={review.images.filter((item) => !item.references.length)}
          />
          <details>
            <summary>
              {t("Protected images and references ({count})", {
                count: review.images.filter(
                  (item) => item.references.length > 0,
                ).length,
              })}
            </summary>
            <ReviewList
              items={review.images.filter((item) => item.references.length > 0)}
            />
          </details>
          {reviewEligible(review) === 0 ? (
            <p>{t("Nothing is eligible for cleanup.")}</p>
          ) : expired ? (
            <p>{t("Cleanup review expired. Preview it again.")}</p>
          ) : (
            <>
              <p>
                {t(
                  "Approval is valid for ten minutes. If a reference changes, review again.",
                )}
              </p>
              <button
                type="button"
                className="danger"
                disabled={locked}
                onClick={() => void propose(review)}
              >
                {t("Review and approve ({count})", {
                  count: reviewEligible(review),
                })}
              </button>
            </>
          )}
        </div>
      )}
      {data &&
        !staleResponse &&
        ["succeeded", "failed"].includes(data.state) && (
          <div className="maintenance-cleanup-result">
            <small>
              {data.state === "succeeded"
                ? t("Last completed cleanup")
                : t("Last maintenance attempt")}
            </small>
            <strong>{translateText(data.message)}</strong>
            {data.kind !== "preview" && (
              <>
                <small>{cleanupSpaceMessage(data)}</small>
                <small>
                  {t(
                    "Measured from the change in free disk space during cleanup. Other activity can affect this measurement.",
                  )}
                </small>
              </>
            )}
          </div>
        )}
    </div>
  );
}
