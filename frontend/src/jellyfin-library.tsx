import "./library-delivery.css";
import { useEffect, useState } from "react";
import { api } from "./api";
import { t } from "./i18n";
import { NotificationPopup } from "./notification-popup";
import { useConfirm } from "./confirmation-dialog";

export function JellyfinLibrary({ running }: { running: boolean }) {
  const confirm = useConfirm();
  const [key, setKey] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [status, setStatus] = useState("");
  const [configured, setConfigured] = useState<boolean>();
  useEffect(() => {
    const controller = new AbortController();
    void api<{ configured: boolean }>(
      "/container-apps/jellyfin/library-key",
      "GET",
      undefined,
      controller.signal,
    )
      .then((state) => {
        if (!controller.signal.aborted)
          setConfigured((value) => value ?? state.configured);
      })
      .catch((e) => {
        if (!controller.signal.aborted) setError(e.message);
      });
    return () => controller.abort();
  }, []);
  async function save(remove: boolean) {
    if (
      remove &&
      !(await confirm(
        t("Stop sending new files to Jellyfin? The media files stay in place."),
      ))
    )
      return;
    setError("");
    setStatus("");
    setBusy(true);
    try {
      await api(
        "/container-apps/jellyfin/library-key",
        remove ? "DELETE" : "PUT",
        remove ? undefined : { key: key.trim() },
      );
      setConfigured(!remove);
      setStatus(
        remove
          ? t("Library access removed")
          : t("Jellyfin library access verified"),
      );
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
      setKey("");
    }
  }
  return (
    <details className="panel stack library-setup">
      <summary>{t("Connect Jellyfin to MediaSeed and MediaUpload")}</summary>
      <p>
        {t(
          "In Jellyfin, open Dashboard → API Keys and create a key for MediaHub. Only shared library folders can be selected in the apps.",
        )}
      </p>
      {configured !== undefined && (
        <p data-library-configured={configured}>
          {configured
            ? t("A Jellyfin key is saved.")
            : t("No Jellyfin key is saved.")}
        </p>
      )}
      {!running && (
        <p>{t("Start Jellyfin and complete its setup to verify the key.")}</p>
      )}
      <form
        className="stack"
        onSubmit={(event) => {
          event.preventDefault();
          void save(false);
        }}
      >
        <label>
          {t("Jellyfin API key")}
          <input
            required
            type="password"
            autoComplete="new-password"
            value={key}
            disabled={!running || busy}
            minLength={16}
            maxLength={128}
            onChange={(event) => setKey(event.currentTarget.value)}
          />
        </label>
        <div className="assisted-actions">
          <button type="submit" className="primary" disabled={!running || busy}>
            {busy ? t("Working…") : t("Verify and save")}
          </button>
          <button
            type="button"
            disabled={busy || configured === false}
            onClick={() => void save(true)}
          >
            {t("Remove library access")}
          </button>
        </div>
      </form>
      {status && <NotificationPopup tone="success">{status}</NotificationPopup>}
      {error && <NotificationPopup tone="danger">{error}</NotificationPopup>}
    </details>
  );
}
