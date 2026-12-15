import { OperationProgress, type OperationState } from "./operation-progress";
import {
  useContext,
  useEffect,
  useId,
  useState,
  useSyncExternalStore,
} from "react";
import { Link } from "react-router-dom";
import { t, translateText, getLocale } from "./i18n";
import {
  classifyApp,
  causeLines,
  settingsLink,
  testKey,
  createHealthStore,
  HealthContext,
  type AppAssessment,
  type HealthTarget,
  type HealthSnapshot,
} from "./health-checks";
import { NotificationPopup } from "./notification-popup";
import "./health-report.css";

export function HealthSession({ children }: { children: React.ReactNode }) {
  const [store] = useState(createHealthStore);
  return <HealthContext value={store}>{children}</HealthContext>;
}
export function useHealthChecks() {
  const shared = useContext(HealthContext);
  const [store] = useState(() => shared || createHealthStore());
  const state = useSyncExternalStore(
    store.subscribe,
    store.getSnapshot,
    store.getSnapshot,
  );
  useEffect(() => {
    if (!store.getSnapshot().ready) void store.run("all", false);
  }, [store]);
  return { state, run: store.run };
}
export function dateTime(stamp: number | undefined) {
  if (!stamp || !Number.isFinite(stamp)) return t("No measurement yet");
  return new Date(stamp).toLocaleString(getLocale(), {
    dateStyle: "short",
    timeStyle: "medium",
  });
}
function stamp(app: AppAssessment) {
  if (app.failed) return app.measured;
  const n = app.observedAt;
  if (n && n > 0) return n < 1e12 ? n * 1000 : n;
  const healthTime = app.health?.lastChecked
    ? Date.parse(app.health.lastChecked)
    : NaN;
  return Number.isFinite(healthTime) ? healthTime : app.measured;
}
function consequence(app: AppAssessment) {
  const state = classifyApp(app);
  if (state === "stopped")
    return t(
      "The app is stopped. Start it when you need it. Checking leaves it stopped.",
    );
  if (app.packageId === "org.mediahub.fjordhub")
    return t(
      "Remote app data may be out of date. Recheck the connection before acting there.",
    );
  if (state === "unavailable")
    return t(
      "There was no reliable reply. Check the connection before restarting or resubmitting a job.",
    );
  switch (app.packageId) {
    case "org.mediahub.mediavpn":
      return t(
        "Transfers through this VPN may pause. Review the tunnel and route first.",
      );
    case "org.mediahub.mediaseed":
    case "org.mediahub.seedbox":
      return t("Check the queue before adding the same download again.");
    case "org.mediahub.plex":
    case "org.mediahub.jellyfin":
      return t(
        "Opening or scanning a library may fail. Check the app and its folders.",
      );
    default:
      return t(
        "Some actions may fail. Review the app before starting new work.",
      );
  }
}
type Item = {
  key: string;
  title: string;
  kind: ReturnType<typeof classifyApp> | "missing";
  source: string;
  when?: number;
  advice?: string;
  issues?: string[];
  link: string;
  linkTitle: string;
  target: HealthTarget;
};
export function results(view: HealthSnapshot, advanced: boolean) {
  const list: Item[] = [];
  const appLink = t("App settings"),
    events = t("Open logs");
  const location = t("Storage settings");
  const logs = "/settings?section=Logs",
    storage = "/settings?section=Storage";
  const service = (
    type: "core" | "runtime" | "storage" | "apps",
    name: string,
    source: string,
    advice: string,
    link: string,
    linkTitle: string,
    good = false,
  ) => {
    list.push({
      key: type,
      title: name,
      kind: good ? "healthy" : "unavailable",
      source,
      advice,
      link,
      linkTitle,
      target: type,
      when: view.times[type],
    });
  };
  service(
    "core",
    "MediaHub Core",
    t("Core API"),
    t("Commands may be delayed. Check the Core log before trying again."),
    logs,
    events,
    !view.errors.core && view.core?.status === "healthy",
  );
  service(
    "runtime",
    t("Agent runtime"),
    t("Host Agent"),
    t(
      "Start, stop and folder checks require a connected Agent. Check the host connection.",
    ),
    advanced ? "/settings?section=Agent" : "/hosts",
    advanced ? t("Agent") : t("Host connection"),
    !view.errors.runtime && !!view.runtime?.connected,
  );
  if (view.errors.storage || !view.storage?.length) {
    service(
      "storage",
      t("Storage"),
      t("Registered folders"),
      view.errors.storage
        ? t(
            "The Agent could not verify the folders. Check the host connection.",
          )
        : t("Register a storage folder before selecting it for an app."),
      storage,
      location,
    );
  } else
    for (const place of view.storage) {
      const kind = place.failed
        ? "unavailable"
        : !place.exists
          ? "missing"
          : place.readable
            ? "healthy"
            : "degraded";
      list.push({
        key: "storage-" + place.id,
        title: place.name,
        kind,
        source: t("Agent · folder access"),
        when: place.measured,
        link: storage,
        linkTitle: location,
        target: { type: "storage", item: place },
        advice:
          kind === "missing"
            ? t(
                "Check the mount before writing. Otherwise files may land on the system disk.",
              )
            : t(
                "Files may be unavailable to apps. Check the mount and the folder permissions.",
              ),
      });
    }
  if (view.errors.apps || !view.apps?.length) {
    service(
      "apps",
      t("Installed apps"),
      t("Local app register"),
      view.errors.apps
        ? t("App status could not be collected. Retry this check.")
        : t("No installed apps to check."),
      "/",
      t("Open MediaHub"),
    );
  } else
    for (const app of view.apps) {
      const fjord = app.packageId === "org.mediahub.fjordhub";
      list.push({
        key: "apps-" + app.id,
        title: app.name,
        kind: classifyApp(app),
        when: stamp(app),
        source: fjord
          ? t("FjordHub · saved measurement")
          : app.state === "registered"
            ? t("Local app connection")
            : t("Agent · app diagnostics"),
        advice: consequence(app),
        issues: causeLines(app),
        link: settingsLink(app),
        linkTitle: fjord ? t("FjordHub overview") : appLink,
        target: { type: "apps", item: app },
      });
    }
  return list;
}
function Finding({
  entry,
  busy,
  run,
}: {
  entry: Item;
  busy: string;
  run: (target: HealthTarget) => Promise<void>;
}) {
  const title = useId(),
    again = testKey(entry.target) === busy;
  const labels = {
    stopped: t("Stopped"),
    unavailable: t("Unavailable"),
    missing: t("Missing folder"),
    healthy: t("Healthy"),
    degraded: t("Needs attention"),
  };
  return (
    <article
      className="health-item"
      data-health={entry.kind}
      aria-labelledby={title}
      aria-busy={again}
    >
      <div className="health-label">
        <h4 id={title}>{entry.title}</h4>
        <strong>{labels[entry.kind]}</strong>
      </div>
      <small>
        {entry.source} · {dateTime(entry.when)}
      </small>
      {entry.kind !== "healthy" && (
        <>
          <p>{entry.advice}</p>
          {!!entry.issues?.length && (
            <ul>
              {entry.issues.map((issue) => (
                <li key={issue}>{translateText(issue)}</li>
              ))}
            </ul>
          )}
          <div className="button-row">
            <button
              type="button"
              disabled={!!busy}
              aria-label={t("Check {name} again", { name: entry.title })}
              onClick={() => void run(entry.target)}
            >
              {again ? t("Running…") : t("Check again")}
            </button>
            <Link className="text-link" to={entry.link}>
              {entry.linkTitle}
            </Link>
          </div>
        </>
      )}
    </article>
  );
}
export function HealthReport({
  state,
  run,
  advanced,
}: {
  state: HealthSnapshot;
  run: (target: HealthTarget) => Promise<void>;
  advanced: boolean;
}) {
  const id = useId();
  const names = {
    core: "Check MediaHub Core",
    runtime: "Check Agent runtime",
    storage: "Validate registered storage",
    apps: "Check installed apps",
  };
  const routes = {
    core: "/health",
    runtime: "/runtime",
    storage: "/storage/locations",
    apps: "/apps",
  };
  const steps: OperationState["steps"] = (
    Object.keys(names) as (keyof typeof names)[]
  ).map((section) => ({
    label: names[section],
    state: !state.finished.includes(section)
      ? "running"
      : state.errors[section]
        ? "error"
        : "complete",
  }));
  const progress: OperationState = {
    title: t("Maintenance"),
    status: state.busy
      ? "running"
      : steps.some((step) => step.state === "error")
        ? "error"
        : "success",
    progress: state.finished.length * 25,
    message: state.busy
      ? t("Checking…")
      : t("Status checks finished. No files were removed."),
    steps,
    details: state.finished.map(
      (key) =>
        "GET " +
        routes[key] +
        " · " +
        dateTime(state.times[key]) +
        " · " +
        (state.errors[key] ? t("Unavailable") : t("Reply received")),
    ),
  };
  const list = state.ready ? results(state, advanced) : [];
  const good = list.filter((x) => x.kind === "healthy");
  const findings = list.filter((x) => x.kind !== "healthy");
  const [note, setNote] = useState<{
    tone: "success" | "info";
    text: string;
  }>();
  async function repeat(target: HealthTarget) {
    setNote(undefined);
    await run(target);
    const title = document.getElementById(id);
    if (title && document.activeElement === document.body)
      title.focus({ preventScroll: true });
    setNote({
      tone: "info",
      text: t("Single check finished. The other results are unchanged."),
    });
  }
  return (
    <div className="health-report" aria-busy={!!state.busy}>
      {state.finished.length > 0 && <OperationProgress operation={progress} />}
      <h3 id={id} tabIndex={-1}>
        {t("Results by service and app")}
      </h3>
      <p className="muted" role="status" aria-live="polite">
        {state.busy
          ? t("Checking…")
          : t("{good} passed · {rest} to review", {
              good: good.length,
              rest: findings.length,
            })}
      </p>
      {note && (
        <NotificationPopup tone={note.tone} replaceKey="health-retry">
          {note.text}
        </NotificationPopup>
      )}
      {findings.map((item) => (
        <Finding key={item.key} entry={item} busy={state.busy} run={repeat} />
      ))}
      {!!good.length && (
        <details>
          <summary>
            {t("Show successful checks ({count})", { count: good.length })}
          </summary>
          {good.map((item) => (
            <Finding
              key={item.key}
              entry={item}
              busy={state.busy}
              run={repeat}
            />
          ))}
        </details>
      )}
    </div>
  );
}
