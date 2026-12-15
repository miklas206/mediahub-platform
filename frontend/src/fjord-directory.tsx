import {
  createContext,
  useContext,
  useEffect,
  useRef,
  useState,
} from "react";
import { getLocale, t, translateText } from "./i18n";
import type { Integration } from "./integrations";
import { FjordHubIcon } from "./fjordhub-updates";
import { fjordHubAppLink } from "./fjordhub-app-link";
import { fjordGuide } from "./fjord-guides";

type AppRow = Record<string, string | number>;
type Filter = "all" | "installed" | "running" | "stopped" | "catalog";
type Place = {
  query: string;
  filter: Filter;
  details: string;
  anchor: string;
  top: number | null;
};
export const FjordViews = createContext<Map<string, Place> | null>(null);

export function hubRevision(data: Integration["snapshot"]) {
  if (data.version) return data.version;
  if (data.revision) return t("Revision {hash}", { hash: data.revision });
  return t("Version not provided by FjordHub");
}

export function childState(app: AppRow, installed: boolean) {
  if (!installed) return "catalog";
  const running = app.running_count,
    count = app.container_count;
  if (
    typeof running !== "number" ||
    typeof count !== "number" ||
    count <= 0 ||
    running < 0 ||
    running > count
  )
    return "unknown";
  return running > 0 ? "running" : "stopped";
}

export function FjordDirectory({
  row,
  apps,
  installed,
}: {
  row: Integration;
  apps: AppRow[];
  installed: AppRow[];
}) {
  const views = useContext(FjordViews);
  const [place, setPlace] = useState<Place>(
    () =>
      views?.get(row.id) ?? {
        query: "",
        filter: "all",
        details: "",
        anchor: "",
        top: null,
      },
  );
  const section = useRef<HTMLElement>(null);
  const restored = useRef(false);
  const measured = !!row.snapshot.capabilities?.includes(
    "docker.resources.read",
  );
  const stale =
    row.snapshot.stale === true ||
    (!measured && row.snapshot.app_info_stale === true);
  const present = new Set(installed.map((item) => item.id));
  const children = apps.filter(
    (item) => item.id !== "fjordhub" && /^[\w-]{1,100}$/.test(String(item.id)),
  );
  const matches = children.filter((item) => {
    const term = place.query.toLocaleLowerCase().trim();
    if (
      term &&
      ![item.name, item.id].some((value) =>
        String(value || "")
          .toLocaleLowerCase()
          .includes(term),
      )
    )
      return false;
    const available = present.has(item.id);
    return (
      place.filter === "all" ||
      (place.filter === "installed"
        ? available
        : childState(item, available) === place.filter)
    );
  });
  const labels = {
    running: t("Running"),
    stopped: t("Stopped"),
    unknown: t("Installed · no running status"),
    catalog: t("Catalog entry"),
  };
  function change(part: Partial<Place>) {
    const value = { ...place, ...part };
    views?.set(row.id, value);
    setPlace(value);
  }
  useEffect(() => {
    const box = section.current;
    if (!box || !views || !apps.length) return;
    const entries = () =>
      Array.from(box.querySelectorAll<HTMLElement>("[data-fjord-app]"));
    const remember = () => {
      const card = entries().find((item) => {
        const rect = item.getBoundingClientRect();
        return rect.bottom > 100 && rect.top < window.innerHeight;
      });
      const top = card?.getBoundingClientRect().top ?? null;
      views.set(row.id, {
        ...place,
        anchor: card?.dataset.fjordApp || "",
        top,
      });
    };
    if (!restored.current && place.anchor && place.top != null) {
      const target = entries().find(
        (item) => item.dataset.fjordApp === place.anchor,
      );
      if (target)
        window.scrollBy({
          top: target.getBoundingClientRect().top - place.top,
          behavior: "instant",
        });
    }
    restored.current = true;
    window.addEventListener("scroll", remember, { passive: true });
    remember();
    return () => window.removeEventListener("scroll", remember);
  }, [apps.length, place, row.id, views]);
  const stamp = row.lastSuccessfulSync
    ? new Date(row.lastSuccessfulSync).toLocaleString(getLocale())
    : "";
  return (
    <section
      ref={section}
      className="fjord-directory"
      aria-label={t("Apps on this FjordHub")}
    >
      <h3>
        {measured ? t("Installed app groups") : t("Installable app catalog")}
      </h3>
      <p>
        {t(
          "Accounts, files and queues belong to {name}. Open a child app in a new tab to work there. MediaHub keeps your place here.",
          { name: row.name },
        )}
      </p>
      <p className="muted">
        {t("Only apps reported to this connection are shown.")}{" "}
        {stale && stamp && t("Last known state from {date}.", { date: stamp })}
      </p>
      {!!children.length && (
        <>
          <div className="fjord-controls">
            <label>
              {t("Find a FjordHub app")}
              <input
                type="search"
                autoComplete="off"
                maxLength={90}
                value={place.query}
                onChange={(event) =>
                  change({ query: event.target.value, details: "" })
                }
              />
            </label>
            <label>
              {t("Show apps")}
              <select
                value={place.filter}
                onChange={(event) =>
                  change({ filter: event.target.value as Filter, details: "" })
                }
              >
                <option value="all">{t("All reported apps")}</option>
                <option value="installed">{t("Installed")}</option>
                <option value="running">{labels.running}</option>
                <option value="stopped">{labels.stopped}</option>
                <option value="catalog">{labels.catalog}</option>
              </select>
            </label>
            <span className="muted" aria-live="polite">
              {t("{visible} of {total}", {
                visible: matches.length,
                total: children.length,
              })}
            </span>
          </div>
          {(place.query || place.filter !== "all") && (
            <button
              type="button"
              className="fjord-reset"
              onClick={() => change({ filter: "all", query: "", details: "" })}
            >
              {t("Clear app filters")}
            </button>
          )}
        </>
      )}
      {!matches.length && (
        <p>
          {children.length
            ? t("No apps match these filters.")
            : t("No apps reported by the API.")}
        </p>
      )}
      <div className="fjord-cards">
        {matches.map((item) => {
          const id = String(item.id),
            name = String(item.name || id);
          const isInstalled = present.has(item.id);
          const state = childState(item, isInstalled);
          const url = fjordHubAppLink(
            row.baseUrl,
            isInstalled ? item : { id },
            isInstalled ? row.appLaunchOverrides : {},
            row.allowHttp,
          );
          const stateName = stale
            ? t("Last known · {state}", { state: labels[state] })
            : labels[state];
          const details = place.details === id;
          const guide = fjordGuide(id);
          const count = Number(item.container_count);
          return (
            <article key={id} className="fjord-card" data-fjord-app={id}>
              <div className="fjord-heading">
                <FjordHubIcon row={row} appId={id} size={34} />
                <div>
                  <strong>{name}</strong>
                  <small className="muted">{stateName}</small>
                </div>
              </div>
              {state !== "catalog" &&
                count > 0 &&
                typeof item.running_count === "number" && (
                  <p className="muted">
                    {t("{value0} / {value1} containers running", {
                      value0: item.running_count,
                      value1: count,
                    })}
                  </p>
                )}
              {guide ? (
                <p>{guide[0]}</p>
              ) : (
                typeof item.description === "string" &&
                item.description && <p>{translateText(item.description)}</p>
              )}
              <div className="fjord-actions">
                {url && (
                  <a
                    href={url.href}
                    className="text-link"
                    target="_blank"
                    rel="noopener noreferrer"
                  >
                    {url.management ? t("Manage in FjordHub") : t("Open app")}
                  </a>
                )}
                {!!guide && (
                  <button
                    aria-expanded={details}
                    type="button"
                    onClick={() => change({ details: details ? "" : id })}
                  >
                    {details ? t("Hide guide") : t("First steps")}
                  </button>
                )}
              </div>
              {details && guide && (
                <div className="fjord-hint">
                  {stale && (
                    <p>
                      {t(
                        "Reconnect to see the current state before changing anything.",
                      )}
                    </p>
                  )}
                  {state === "catalog" && (
                    <p>{t("Check the installation in FjordHub first.")}</p>
                  )}
                  {state === "stopped" && (
                    <p>{t("Start this app in FjordHub, then refresh here.")}</p>
                  )}
                  <p>{guide[1]}</p>
                  <p>{guide[2]}</p>
                </div>
              )}
            </article>
          );
        })}
      </div>
    </section>
  );
}
