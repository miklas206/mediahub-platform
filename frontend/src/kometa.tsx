import { useEffect, useRef, useState } from "react";
import {
  CalendarClock,
  Check,
  ChevronDown,
  Film,
  Layers,
  LoaderCircle,
  Play,
  Plus,
  Save,
  Square,
  Trash2,
} from "lucide-react";
import { api } from "./api";
import { NotificationPopup } from "./notification-popup";
import { useConfirm } from "./confirmation-dialog";
import "./kometa.css";

const endpoint = "/plex/kometa";
const rules = {
  transformers: ["Transformers", "Filmserie · sorteret efter premieredato"],
  popular: [
    "Populært lige nu",
    "Ugens 50 mest populære film på TMDB i rangorden",
  ],
  new: ["Nye film", "Senest tilføjede film i Plex, nyeste først"],
  friday: [
    "Film til fredag aften",
    "Op til 20 tilfældige film · vises som række om fredagen",
  ],
  atmos: ["Dolby Atmos", "Atmos i lydsporets titel eller filstien"],
  vision: ["4K Dolby Vision", "Titler med 4K og Dolby Vision i Plex"],
  imdb: ["IMDb Top 250", "I rækkefølge efter IMDb’s rangliste"],
  christmas: ["Julefilm", "TMDB’s julefilm · vises som række i december"],
  custom: ["Min filmserie", "Dine TMDB-film i premiererækkefølge"],
};
type Rule = keyof typeof rules;
type Collection = { rule: Rule; name: string; home: boolean; ids: number[] };
type Settings = {
  library: string;
  collections: Collection[];
  daily: boolean;
  hour: number;
  posters: boolean;
  recentDays: number;
  maxMinutes: number;
};
type Status = {
  settings: Settings | null;
  libraries: { title: string; id: string }[];
  issue: string | null;
  installed: boolean | null;
  plexPass?: boolean | null;
  phase: string | null;
  last: { state: string; started: string; message?: string } | null;
};
type Action = "save" | "run" | "stop" | "forget";
const series = new Map([
  [1858, "Transformers (2007)"],
  [8373, "Revenge of the Fallen (2009)"],
  [38356, "Dark of the Moon (2011)"],
  [91314, "Age of Extinction (2014)"],
  [335988, "The Last Knight (2017)"],
  [424783, "Bumblebee (2018)"],
  [667538, "Rise of the Beasts (2023)"],
]);
const preset = (rule: Rule): Collection => ({
  rule,
  name: rules[rule][0],
  home: true,
  ids: rule === "transformers" ? Array.from(series.keys()) : [],
});
const options = Object.keys(rules) as Rule[];
export const initialSettings = (library: string): Settings => ({
  library,
  collections: options.filter((r) => r !== "custom").map(preset),
  daily: false,
  hour: 4,
  posters: false,
  recentDays: 90,
  maxMinutes: 120,
});
export function invalid(plan: Settings) {
  if (!plan.library) return "Vælg et filmbibliotek.";
  if (!plan.collections.length) return "Vælg mindst én samling.";
  const names = new Set<string>();
  for (const c of plan.collections) {
    if (
      !/^[\p{L}\p{N}][\p{L}\p{N} &'’.()!+-]*$/u.test(c.name) ||
      c.name.trim() !== c.name ||
      c.name.endsWith(".")
    )
      return "Kontrollér samlingens navn. Start med et bogstav eller tal, og undgå specialtegn.";
    if (names.has(c.name.toLowerCase()))
      return "Vælg forskellige navne til samlingerne.";
    names.add(c.name.toLowerCase());
    if (
      (c.rule === "custom" || c.rule === "transformers") &&
      (!c.ids.length ||
        c.ids.length > 100 ||
        new Set(c.ids).size !== c.ids.length ||
        c.ids.some((n) => !Number.isInteger(n) || n <= 0 || n > 99999999))
    )
      return "Angiv 1–100 forskellige TMDB-film-ID’er i " + c.name + ".";
  }
  if (
    plan.recentDays < 1 ||
    plan.recentDays > 365 ||
    !Number.isInteger(plan.recentDays) ||
    plan.maxMinutes < 60 ||
    plan.maxMinutes > 300 ||
    !Number.isInteger(plan.maxMinutes)
  )
    return "Kontrollér antal dage og spilletid.";
  return "";
}

export default function Kometa() {
  const [status, setStatus] = useState<Status>();
  const [plan, setPlan] = useState<Settings>();
  const [key, setKey] = useState("");
  const [busy, setBusy] = useState<Action>();
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [refresh, setRefresh] = useState(0);
  const confirm = useConfirm();
  const lastPhase = useRef(false);
  useEffect(() => {
    const abort = new AbortController();
    let timer: number;
    async function load() {
      try {
        const result = await api<Status>(
          endpoint,
          "GET",
          undefined,
          abort.signal,
        );
        if (abort.signal.aborted) return;
        setStatus(result);
        setError("");
        setPlan(
          (old) =>
            old ??
            result.settings ??
            initialSettings(result.libraries[0]?.id ?? ""),
        );
        if (lastPhase.current && !result.phase && result.last?.message) {
          if (result.last.state === "error") setError(result.last.message);
          else setNotice(result.last.message);
        }
        lastPhase.current = !!result.phase;
        if (result.phase || result.settings?.daily)
          timer = window.setTimeout(load, result.phase ? 3500 : 45000);
      } catch (e) {
        if (!abort.signal.aborted) {
          setError((e as Error).message);
          if (lastPhase.current) timer = window.setTimeout(load, 8000);
        }
      }
    }
    void load();
    return () => {
      abort.abort();
      window.clearTimeout(timer);
    };
  }, [refresh]);
  const retry = () => setRefresh((i) => i + 1);
  if (!status || !plan)
    return (
      <section className="panel">
        {error ? (
          <>
            <NotificationPopup tone="danger">{error}</NotificationPopup>
            <p>
              Kunne ikke hente Plex. Kontrollér at serveren kører, og at Agenten
              er opdateret.
            </p>
            <button onClick={retry}>Prøv igen</button>
          </>
        ) : (
          <p role="status">Henter filmbiblioteker …</p>
        )}
      </section>
    );
  const change = (fields: Partial<Settings>) => setPlan({ ...plan, ...fields });
  const update = (i: number, fields: Partial<Collection>) =>
    change({
      collections: plan.collections.map((item, k) =>
        k === i ? { ...item, ...fields } : item,
      ),
    });
  const dirty =
    !!key || JSON.stringify(status.settings) !== JSON.stringify(plan);
  const running = !!status.phase;
  const rowsAvailable = status.plexPass === true;
  const blocked = !!busy || running;
  const problem =
    status.issue ||
    invalid(plan) ||
    ((key || !status.settings) && !/^[a-f0-9]{32}$/i.test(key)
      ? "Indtast din TMDB API-nøgle på 32 tegn."
      : "");
  const warning =
    "Kometa synkroniserer også eksisterende samlinger med samme navn. Film kan derfor udgå af disse samlinger. Mediefilerne bevares." +
    (plan.posters ? " Plakaterne i hele biblioteket får mærker." : "");
  const act = async (action: Action) => {
    if (
      action === "forget" &&
      !(await confirm(
        "API-nøglen, reglerne og tidsplanen fjernes. Samlinger, plakater og plakatkopier bevares.",
        { title: "Nulstil Kometa?", danger: true, confirmLabel: "Nulstil" },
      ))
    )
      return;
    if (
      (action === "run" || (action === "save" && plan.daily)) &&
      !(await confirm(warning, {
        title: action === "run" ? "Opdatér Plex nu?" : "Aktivér daglig kørsel?",
        confirmLabel: action === "run" ? "Kør nu" : "Gem tidsplan",
      }))
    )
      return;
    setBusy(action);
    setError("");
    setNotice("");
    try {
      await api(
        endpoint,
        "POST",
        action === "save"
          ? { action, settings: plan, key: key || null }
          : { action },
      );
      if (action === "save" || action === "forget") {
        setKey("");
        setPlan(undefined);
        setStatus(undefined);
      }
      if (action === "run") {
        setStatus({ ...status, phase: "Starter Kometa" });
        lastPhase.current = true;
      }
      setNotice(
        {
          save: "Opsætningen er gemt.",
          forget: "Opsætningen er nulstillet.",
          run: "Kometa starter.",
          stop: "Stop er sendt.",
        }[action],
      );
      retry();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(undefined);
    }
  };
  const icon = (action: Action, Icon: typeof Play) =>
    busy === action ? (
      <LoaderCircle className="km-spin" size={17} />
    ) : (
      <Icon size={17} />
    );
  const missing = options.filter(
    (r) => r === "custom" || !plan.collections.some((c) => c.rule === r),
  );
  return (
    <div className="km">
      {error && <NotificationPopup tone="danger">{error}</NotificationPopup>}
      {notice && <NotificationPopup tone="success">{notice}</NotificationPopup>}
      <header>
        <div>
          <span className="eyebrow">PLEX · KOMETA</span>
          <h1>Samlinger og plakater</h1>
        </div>
        <div className="km-state" role="status">
          {running ? (
            <>
              <LoaderCircle className="km-spin" size={16} />
              {status.phase}
            </>
          ) : status.installed === null ? (
            "Docker-status ukendt"
          ) : status.installed ? (
            "Kometa 2.5.5 klar"
          ) : (
            "Kometa hentes ved første kørsel"
          )}
        </div>
      </header>
      <div className="km-layout">
        <section className="panel">
          <div className="km-title">
            <Layers size={19} />
            <h2>Samlinger</h2>
            <span>{plan.collections.length}</span>
          </div>
          <p>
            Find kategorierne under Samlinger i Plex. Alle film viser kun film.
            Åbn en samling her for at ændre navn, regler og synlighed.
          </p>
          {!rowsAvailable && (
            <p className="km-guide">
              {status.plexPass === false
                ? "Plex-serveren melder Plex Pass inaktivt. Kategorierne vises kun under Samlinger. Valg af rækker gemmes til senere."
                : "Plex Pass kunne ikke bekræftes. Du kan stadig oprette samlinger."}
            </p>
          )}
          <fieldset disabled={blocked}>
            {plan.collections.map((c, i) => (
              <details
                key={c.rule + ":" + i + ":" + plan.collections.length}
                className="km-row"
                ref={(element) => {
                  if (element && c.rule === "custom" && !c.ids.length)
                    element.open = true;
                }}
              >
                <summary>
                  <ChevronDown size={16} />
                  <div>
                    <strong>{c.name || "Uden navn"}</strong>
                    <p>{rules[c.rule][1]}</p>
                  </div>
                  <small>{rowsAvailable && c.home ? "Række" : "Samling"}</small>
                </summary>
                <div className="km-edit">
                  <label>
                    Navn
                    <input
                      value={c.name}
                      maxLength={70}
                      onChange={(e) => update(i, { name: e.target.value })}
                    />
                  </label>
                  {(c.rule === "transformers" || c.rule === "custom") && (
                    <>
                      <label>
                        TMDB-film-ID’er, adskilt med komma
                        <textarea
                          rows={2}
                          spellCheck={false}
                          defaultValue={c.ids.join(", ")}
                          onChange={(e) =>
                            update(i, {
                              ids: e.target.value.trim()
                                ? e.target.value
                                    .trim()
                                    .split(/[,\s]+/)
                                    .map((x) =>
                                      /^\d+$/.test(x) ? Number(x) : 0,
                                    )
                                : [],
                            })
                          }
                        />
                      </label>
                      {c.rule === "transformers" && (
                        <ol>
                          {Array.from(series)
                            .filter(([id]) => c.ids.includes(id))
                            .map(([id, title]) => (
                              <li key={id}>{title}</li>
                            ))}
                        </ol>
                      )}
                    </>
                  )}
                  {c.rule === "new" && (
                    <label>
                      Antal dage siden tilføjelse (1–365)
                      <input
                        type="number"
                        min="1"
                        max="365"
                        value={plan.recentDays || ""}
                        onChange={(e) =>
                          change({ recentDays: Number(e.target.value) })
                        }
                      />
                    </label>
                  )}
                  {c.rule === "friday" && (
                    <label>
                      Maksimal spilletid i minutter (60–300)
                      <input
                        type="number"
                        min="60"
                        max="300"
                        value={plan.maxMinutes || ""}
                        onChange={(e) =>
                          change({ maxMinutes: Number(e.target.value) })
                        }
                      />
                    </label>
                  )}
                  <div className="km-line">
                    <label>
                      <input
                        type="checkbox"
                        checked={c.home}
                        onChange={(e) => update(i, { home: e.target.checked })}
                      />
                      Vis som række under Anbefalet og på min Plex-forside (Plex
                      Pass)
                    </label>
                    <button
                      onClick={() =>
                        change({
                          collections: plan.collections.filter(
                            (_, k) => k !== i,
                          ),
                        })
                      }
                    >
                      <Trash2 size={15} />
                      Fjern fra planen
                    </button>
                  </div>
                </div>
              </details>
            ))}
            <div className="km-add">
              {missing.map((r) => (
                <button
                  disabled={plan.collections.length >= 24}
                  key={r}
                  onClick={() =>
                    change({ collections: [...plan.collections, preset(r)] })
                  }
                >
                  <Plus size={16} />
                  {r === "custom" ? "Ny filmserie" : rules[r][0]}
                </button>
              ))}
            </div>
          </fieldset>
          <p>
            Rækker kræver Plex Pass. Alle med adgang til biblioteket kan se
            rækkerne under Anbefalet. Andre brugeres forsider er uændrede.
            Fjernede regler efterlader samlingen i Plex.
          </p>
        </section>
        <aside>
          <section className="panel">
            <div className="km-title">
              <Film size={19} />
              <h2>Dit bibliotek</h2>
            </div>
            <fieldset disabled={blocked}>
              <label>
                Filmbibliotek
                <select
                  disabled={!!status.settings}
                  value={plan.library}
                  onChange={(e) => change({ library: e.target.value })}
                >
                  {status.libraries.map((l) => (
                    <option key={l.id} value={l.id}>
                      {l.title}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                TMDB API-nøgle (v3)
                <input
                  type="password"
                  autoComplete="new-password"
                  value={key}
                  placeholder={
                    status.settings ? "Gemt · skriv for at skifte" : "32 tegn"
                  }
                  onChange={(e) => setKey(e.target.value.trim())}
                />
              </label>
              <a
                href="https://www.themoviedb.org/settings/api"
                target="_blank"
                rel="noreferrer"
              >
                Find nøgle hos TMDB ↗
              </a>
              <label>
                <input
                  type="checkbox"
                  checked={plan.posters}
                  onChange={(e) => change({ posters: e.target.checked })}
                />
                Tilføj billed- og lydmærker
              </label>
              <p>
                Kometa ændrer plakater i hele biblioteket og gemmer originaler
                separat. Mærker bygger også på filnavne. Fravalg gendanner ikke
                plakater.
              </p>
              <label>
                <input
                  type="checkbox"
                  checked={plan.daily}
                  onChange={(e) => change({ daily: e.target.checked })}
                />
                Opdatér dagligt
              </label>
              {plan.daily && (
                <label>
                  Klokkeslæt i Danmark
                  <select
                    value={plan.hour}
                    onChange={(e) => change({ hour: Number(e.target.value) })}
                  >
                    {Array.from({ length: 24 }, (_, h) => (
                      <option key={h} value={h}>
                        {String(h).padStart(2, "0")}.00
                      </option>
                    ))}
                  </select>
                </label>
              )}
            </fieldset>
            <div className="km-review">
              <div className="km-title">
                <CalendarClock size={18} />
                <h2>Gennemgå planen</h2>
              </div>
              <p>
                {plan.collections.length} samlinger ·{" "}
                {rowsAvailable &&
                  `${plan.collections.filter((c) => c.home).length} valgt som rækker · `}
                {plan.posters ? "med" : "uden"} plakatmærker
              </p>
              {problem ? (
                <p className="km-guide">{problem}</p>
              ) : dirty ? (
                <p>Gem ændringerne før du kører Kometa.</p>
              ) : (
                <p>
                  <Check size={14} /> Opsætningen er gemt.
                </p>
              )}
              {status.issue && (
                <button
                  onClick={() => {
                    setPlan(undefined);
                    retry();
                  }}
                >
                  Tjek igen
                </button>
              )}
              <div className="km-buttons">
                <button
                  disabled={blocked || !dirty || !!problem}
                  className={dirty ? "primary" : ""}
                  onClick={() => act("save")}
                >
                  {icon("save", Save)}Gem
                </button>
                {running ? (
                  <button disabled={!!busy} onClick={() => act("stop")}>
                    {icon("stop", Square)}Stop
                  </button>
                ) : (
                  <button
                    className={!dirty ? "primary" : ""}
                    disabled={blocked || dirty || !!problem}
                    onClick={() => act("run")}
                  >
                    {icon("run", Play)}Kør nu
                  </button>
                )}
              </div>
            </div>
            {status.last && (
              <div role="status">
                <strong>
                  Seneste kørsel ·{" "}
                  {new Date(status.last.started).toLocaleString("da-DK", {
                    dateStyle: "short",
                    timeStyle: "short",
                  })}
                </strong>
                <p className={status.last.state === "error" ? "km-guide" : ""}>
                  {status.phase || status.last.message}
                </p>
              </div>
            )}
            {status.settings && (
              <button disabled={blocked} onClick={() => act("forget")}>
                {icon("forget", Trash2)}Nulstil opsætning
              </button>
            )}
          </section>
        </aside>
      </div>
    </div>
  );
}
