import { PlexViewContext } from "./plex-view";
import {
  lazy,
  Suspense,
  useState,
  useCallback,
  useEffect,
  useRef,
  type FormEvent,
} from "react";
import { ArrowUpRight, RefreshCw, ShieldCheck } from "lucide-react";
import { api, ApiError, setCsrf } from "./api";
import { Brand } from "./hub-frame";
import { setAccountAppearance, useAppearanceTheme } from "./appearance";
import { setLanguage, t, translateText, useLanguage } from "./startup-language";
import { NotificationPopup } from "./notification-popup";
import { PlatformVersion } from "./platform-version";
import type { User } from "./contracts";

import { serviceSnapshots } from "./service-snapshots";
import { AccountView } from "./home-navigation";
import { useLocation, useNavigate } from "react-router-dom";
const loadWorkspace = () => import("./ui");
type StartSession = {
  user: User | null;
  needsSetup: boolean;
  setupRequired: boolean;
  defaultLanguage: "da" | "en";
};

const SetupWizard = lazy(() =>
  import("./wizard").then((module) => ({ default: module.SetupWizard })),
);
function Loading() {
  return (
    <div role="status" className="loading">
      <RefreshCw size={18} className="spin" />
      {t(" Loading MediaHub…")}
    </div>
  );
}
export function Application() {
  useLanguage();
  useAppearanceTheme();
  const [user, setUser] = useState<User | null>(null);
  const [view] = useState(() => new AccountView());
  const [expiredSession, setExpiredSession] = useState(false);
  const navigate = useNavigate();
  const [ready, setReady] = useState(false);
  const [needsSetup, setNeedsSetup] = useState(false);
  const [setupRequired, setSetupRequired] = useState(false);
  const [connectionError, setConnectionError] = useState("");
  const [workspace, setWorkspace] =
    useState<Awaited<ReturnType<typeof loadWorkspace>>>();
  const { pathname } = useLocation();
  const home =
    pathname === "/" &&
    user?.role === "administrator" &&
    !setupRequired &&
    (!user.totpRequired || user.totpEnabled);
  useEffect(() => {
    // Start the local catalog alongside the workspace import. HubHome shares the
    // pending request, and the last subscriber aborts it on navigation/sign-out.
    if (!home) return;
    const path = "/catalog?include_apps=true";
    return serviceSnapshots.acquire("page:" + path, 30000, (signal) =>
      api(path, "GET", undefined, signal),
    );
  }, [home, user?.id]);
  useEffect(() => {
    if (!user || workspace || setupRequired || connectionError) return;
    let active = true;
    void loadWorkspace()
      .then((module) => {
        if (active) setWorkspace(module);
      })
      .catch(() => {
        if (active)
          setConnectionError(
            "MediaHub could not load this page. Reload to use the current version.",
          );
      });
    return () => {
      active = false;
    };
  }, [user, workspace, setupRequired, connectionError]);
  const attempt = useRef<AbortController | null>(null);
  const refresh = useCallback(async () => {
    attempt.current?.abort();
    const current = new AbortController();
    attempt.current = current;
    setReady(false);
    try {
      let session = await api<Partial<StartSession>>(
        "/auth/status?include_session=true",
        "GET",
        undefined,
        current.signal,
      );
      // A server still running the previous release ignores the optional flag.
      if (
        typeof session?.needsSetup === "boolean" &&
        !("setupRequired" in session)
      ) {
        const setup = await api<{
          setup_required: boolean;
          defaultLanguage?: "da" | "en";
        }>("/setup/status", "GET", undefined, current.signal);
        let user: User | null = null;
        if (!session.needsSetup) {
          try {
            user = await api<User>(
              "/auth/me",
              "GET",
              undefined,
              current.signal,
            );
          } catch (error) {
            if (!(
              error instanceof ApiError &&
              error.status === 401 &&
              error.code === "unauthorized"
            ))
              throw error;
          }
        }
        session = {
          ...session,
          user,
          setupRequired: setup.setup_required,
          defaultLanguage: setup.defaultLanguage || "en",
        };
      }
      if (
        typeof session.setupRequired !== "boolean" ||
        typeof session.needsSetup !== "boolean" ||
        (session.user !== null && (!session.user?.id || !session.user.csrf))
      )
        throw new Error();
      const me = session.user;
      setCsrf(me?.csrf || "");
      setLanguage(me?.language || session.defaultLanguage || "en");
      setAccountAppearance(me?.appearance || null);
      setSetupRequired(session.setupRequired);
      setNeedsSetup(session.needsSetup);
      if (me) view.enter(me);
      setUser(me);
      setConnectionError("");
    } catch {
      if (!current.signal.aborted)
        setConnectionError(
          "MediaHub could not check your session. Check the connection and try again.",
        );
    } finally {
      if (!current.signal.aborted) setReady(true);
    }
  }, [view]);
  useEffect(() => {
    void refresh();
    return () => attempt.current?.abort();
  }, [refresh]);
  useEffect(() => {
    if (!user || (user.totpRequired && !user.totpEnabled)) return;
    const resume = new URLSearchParams(window.location.search).get("sso");
    if (!resume) return;
    const target = new URL(resume, window.location.origin);
    if (
      target.origin === window.location.origin &&
      target.pathname === "/api/v1/sso/authorize"
    )
      window.location.replace(target.href);
  }, [user]);
  useEffect(() => {
    const expired = () => {
      setExpiredSession(true);
      setUser(null);
      setCsrf("");
      setAccountAppearance(null);
    };
    window.addEventListener("session-expired", expired);
    return () => window.removeEventListener("session-expired", expired);
  }, []);
  if (!ready) return <Loading />;
  if (connectionError)
    return (
      <main className="login-screen">
        <section className="login-panel">
          <Brand />
          <h1>{t("Connection interrupted")}</h1>
          <p role="status">{t(connectionError)}</p>
          <button
            type="button"
            className="primary"
            onClick={() => (user ? window.location.reload() : void refresh())}
          >
            {t("Retry")}
          </button>
        </section>
      </main>
    );
  if (setupRequired)
    return (
      <Suspense fallback={<Loading />}>
        <SetupWizard
          user={user}
          hasAdmin={!needsSetup}
          onSignedIn={(value) => {
            setCsrf(value.csrf);
            setLanguage(value.language || "en");
            setAccountAppearance(value.appearance);
            view.enter(value);
            setUser(value);
            setNeedsSetup(false);
          }}
          onComplete={() => setSetupRequired(false)}
        />
      </Suspense>
    );
  if (!user)
    return (
      <Login
        needsSetup={needsSetup}
        retry={refresh}
        expired={expiredSession}
        onLogin={(value) => {
          if (view.enter(value)) navigate("/", { replace: true });
          setExpiredSession(false);
          setCsrf(value.csrf);
          setLanguage(value.language || "en");
          setAccountAppearance(value.appearance);
          setUser(value);
        }}
      />
    );
  if (!workspace) return <Loading />;
  const { MemberApps, Shell } = workspace;
  if (user.role !== "administrator")
    return (
      <Suspense fallback={<Loading />}>
        <MemberApps
          user={user}
          onLogout={async () => {
            await api("/auth/logout", "POST");
            view.clear();
            navigate("/", { replace: true });
            setUser(null);
            setCsrf("");
            setAccountAppearance(null);
          }}
        />
      </Suspense>
    );
  return (
    <Suspense fallback={<Loading />}>
      <PlexViewContext.Provider value={view.plex}>
      <Shell
        homeView={view.home}
        key={user.id}
        user={user}
        onLogout={async () => {
          await api("/auth/logout", "POST");
          view.clear();
          navigate("/", { replace: true });
          setUser(null);
          setCsrf("");
          setLanguage("en");
          setAccountAppearance(null);
        }}
      />
      </PlexViewContext.Provider>
    </Suspense>
  );
}

function Login({
  expired,
  needsSetup,
  retry,
  onLogin,
}: {
  needsSetup: boolean;
  expired: boolean;
  retry: () => void;
  onLogin: (user: User) => void;
}) {
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setBusy(true);
    setError("");
    const form = new FormData(event.currentTarget);
    try {
      onLogin(
        await api<User>("/auth/login", "POST", {
          username: form.get("username"),
          password: form.get("password"),
          secondFactor: form.get("secondFactor") || "",
        }),
      );
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <main className="login-screen">
      <div className="login-panel">
        <Brand />
        <span className="eyebrow">{t("YOUR LOCAL CONTROL ROOM")}</span>
        <h1>{needsSetup ? t("A fresh foundation.") : t("Welcome back.")}</h1>
        <p className="muted">
          {expired
            ? t("Your session expired. Sign in with the same account to continue.")
            : needsSetup
            ? t("Create your administrator locally to unlock MediaHub.")
            : t("Sign in to manage your MediaHub.")}
        </p>
        {error && (
          <NotificationPopup tone="danger">
            {translateText(error)}
          </NotificationPopup>
        )}
        {needsSetup ? (
          <div className="setup-instructions">
            <p>{t("Run this in the new project’s terminal:")}</p>
            <code>python -m mediahub.cli admin</code>
            <p>
              {t(
                "Your password is entered privately. No default credentials are configured.",
              )}
            </p>
            <button onClick={retry}>
              <RefreshCw size={16} />
              {t(" Check again")}
            </button>
          </div>
        ) : (
          <form
            onSubmit={submit}
            onFocus={() => {
              void loadWorkspace().catch(() => undefined);
            }}
          >
            <label>
              {t("Username")}
              <input
                autoComplete="username"
                name="username"
                required
                maxLength={80}
              />
            </label>
            <label>
              {t("Password")}
              <input
                autoComplete="current-password"
                type="password"
                name="password"
                required
                maxLength={256}
              />
            </label>
            <label>
              {t("Authenticator or recovery code")}
              <input
                autoComplete="one-time-code"
                name="secondFactor"
                maxLength={32}
                placeholder={t("If two-factor authentication is enabled")}
              />
            </label>
            <button className="primary" disabled={busy}>
              {busy ? t("Signing in…") : t("Sign in")}
              <ArrowUpRight size={17} />
            </button>
          </form>
        )}
        <div className="login-foot">
          <ShieldCheck size={16} />
          {t(" Your private media workspace")}{" "}
          <span>
            {t("v")}
            <PlatformVersion />
          </span>
        </div>
      </div>
    </main>
  );
}
