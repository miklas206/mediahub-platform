import { useState } from "react";
import { getLocale, t } from "./i18n";
import { api } from "./api";
import { NotificationPopup } from "./notification-popup";
import { useConfirm } from "./confirmation-dialog";

const endpoint = "/app-packages/plex-gpu-transcoder/";
type History = {
  rollback?: string | null;
  count: number;
  bytes: number;
  revision: string;
};
type Hardware = {
  ready: boolean;
  name?: string;
  device?: string;
  driver?: string;
  active?: number | null;
};
const amount = (bytes: number) =>
  (bytes / 1048576).toLocaleString(getLocale(), { maximumFractionDigits: 2 }) +
  " MiB";

export function GPUChecks({
  installed,
  ready,
  disabled,
}: {
  installed: boolean;
  ready: (ok: boolean) => void;
  disabled: boolean;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [history, setHistory] = useState<History>();
  const [hardware, setHardware] = useState<Hardware>();
  const [completed, setCompleted] = useState<number>();
  const confirm = useConfirm();
  async function preview() {
    setBusy(true);
    setError("");
    setHistory(undefined);
    setHardware(undefined);
    ready(false);
    try {
      const card = await api<Hardware>(endpoint + "compatibility", "POST");
      setHardware(card);
      ready(card.ready && card.active === 0);
      if (installed)
        setHistory(await api<History>(endpoint + "versions", "POST", {}));
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  async function remove() {
    if (!history?.count || !history.rollback || !history.revision) return;
    const message = t(
      "Remove {count} stopped adapters? Their writable layers use about {size}. The current adapter, version {version} for rollback, images, volumes and media will stay.",
      {
        count: history.count,
        size: amount(history.bytes),
        version: history.rollback,
      },
    );
    if (
      !(await confirm(message, {
        danger: true,
        title: t("Remove older adapters?"),
      }))
    )
      return;
    setBusy(true);
    setError("");
    setCompleted(undefined);
    try {
      const result = await api<{ removed: number }>(
        endpoint + "versions",
        "POST",
        { revision: history.revision, confirm: true },
      );
      setCompleted(result.removed);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setHistory(undefined);
      setBusy(false);
    }
  }
  return (
    <div className="stack gpu-compatibility">
      {error && <NotificationPopup tone="danger">{t(error)}</NotificationPopup>}
      {completed != null && (
        <NotificationPopup tone="success">
          {t("Removed {count} stopped adapters.", { count: completed })}
        </NotificationPopup>
      )}
      <p>
        {t(
          "Check the NVIDIA device and driver on the Plex host before downloading. The container then encodes four test frames before switching.",
        )}
      </p>
      <div>
        <button
          type="button"
          disabled={busy || disabled}
          onClick={() => void preview()}
        >
          {t(busy ? "Checking the GPU…" : "Check GPU compatibility")}
        </button>
      </div>
      {hardware && (
        <>
          <p role="status">
            {t(
              hardware.ready
                ? "Host requirements met"
                : "Check GPU access on the host",
            )}{" "}
            · {hardware.name || hardware.device} · {t("Driver")}{" "}
            {hardware.driver || t("Not observed")}
          </p>
          {hardware.active !== 0 && (
            <p>
              {t(
                hardware.active == null
                  ? "Playback count is unknown. Check Plex connectivity and try again."
                  : hardware.active === 1
                    ? "One active Plex session. Check again after playback finishes."
                    : "{count} active Plex sessions. Check again after playback finishes.",
                { count: hardware.active ?? 0 },
              )}
            </p>
          )}
        </>
      )}
      {history && (
        <>
          <strong>
            {t("Rollback version")} ·{" "}
            {history.rollback || t("No verified previous adapter")}
          </strong>
          {history.count > 0 && (
            <>
              <p>
                {t(
                  "{count} older stopped containers use about {size} in writable layers. Images and volumes stay on disk. Actual savings can be lower.",
                  { count: history.count, size: amount(history.bytes) },
                )}
              </p>
              <div>
                <button
                  type="button"
                  disabled={busy || disabled}
                  onClick={() => void remove()}
                >
                  {t("Review cleanup")}
                </button>
              </div>
            </>
          )}
        </>
      )}
    </div>
  );
}
