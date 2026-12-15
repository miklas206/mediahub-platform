import { createContext } from "react";
import { api } from "./api";
import type { AgentStatus } from "./phase2-types";
import type { AppInfo, Health, Storage } from "./contracts";
export type CoreCheck = { status: string; version: string };
type Group = "core" | "runtime" | "storage" | "apps";
type AppCheck = Pick<
  AppInfo,
  | "id"
  | "packageId"
  | "name"
  | "detailPath"
  | "running"
  | "state"
  | "observedAt"
> & { health?: Health; measured?: number; failed?: boolean };
type StoreCheck = Pick<
  Storage,
  "name" | "id" | "exists" | "readable" | "writable" | "kind"
> & { measured?: number; failed?: boolean };
type Snapshot = {
  core?: CoreCheck;
  runtime?: AgentStatus;
  storage?: StoreCheck[];
  apps?: AppCheck[];
  times: Partial<Record<Group, number>>;
  errors: Partial<Record<Group, true>>;
  busy: string;
  ready: boolean;
  finished: Group[];
};
type Selected =
  { type: "apps"; item: AppCheck } | { type: "storage"; item: StoreCheck };
type Target = Group | Selected | "all";
const sections: Group[] = ["core", "runtime", "storage", "apps"];
export const testKey = (target: Target) =>
  typeof target === "string" ? target : target.type + "-" + target.item.id;
const empty = (): Snapshot => ({
  times: {},
  errors: {},
  busy: "",
  ready: false,
  finished: [],
});
export function classifyApp(app: AppCheck) {
  if (app.failed) return "unavailable";
  if (
    app.running === false ||
    ["stopped", "exited", "created"].includes(app.state)
  )
    return "stopped";
  if (!app.health || app.health.status === "unknown") return "unavailable";
  if (
    app.health.status === "healthy" &&
    !app.health.checks?.some((item) => item.status !== "healthy")
  )
    return "healthy";
  return "degraded";
}
export function causeLines(app: AppCheck) {
  if (app.failed || classifyApp(app) === "stopped") return [];
  const seen = new Set<string>();
  const result: string[] = [];
  for (const detail of app.health?.checks || []) {
    if (detail.status === "healthy") continue;
    const text = (detail.message || detail.name || "")
      .replace(/\s+/g, " ")
      .trim()
      .slice(0, 320);
    const key = text.replace(/[.!]+$/, "").toLowerCase();
    if (text && !seen.has(key)) {
      seen.add(key);
      result.push(text);
    }
  }
  return result.length
    ? result
    : app.health?.summary
      ? [app.health.summary.slice(0, 320)]
      : [];
}
function appRow(app: AppInfo): AppCheck {
  const {
    id,
    packageId,
    name,
    health,
    running,
    state,
    detailPath,
    observedAt,
  } = app;
  return {
    id,
    packageId,
    name,
    health,
    running,
    state,
    detailPath,
    observedAt,
    measured: Date.now(),
  };
}
function storageRow(slot: Storage): StoreCheck {
  const { id, name, exists, readable, writable, kind } = slot;
  return {
    id,
    name,
    exists,
    readable,
    writable,
    kind,
    measured: Date.now(),
    failed: !!slot.error,
  };
}
export function settingsLink(app: AppCheck) {
  if (app.packageId === "org.mediahub.fjordhub")
    return app.detailPath && /^\/integrations\/[\w-]+$/.test(app.detailPath)
      ? app.detailPath
      : "/settings?section=Integrations";
  if (app.packageId === "org.mediahub.windows-share")
    return "/settings?section=Storage";
  return "/app-settings/" + encodeURIComponent(app.packageId);
}
const only = (id: string) => "?only=" + encodeURIComponent(id);
async function retryConnection(app: AppCheck) {
  const href = settingsLink(app);
  if (!href.startsWith("/integrations/")) return;
  type Row = {
    id: string;
    enabled: boolean;
    tokenConfigured: boolean;
    snapshot: { status: string; retry_after?: number };
  };
  const integrations = await api<Row[]>("/integrations");
  const found = integrations.find((row) => "/integrations/" + row.id === href);
  if (!found?.enabled || !found.tokenConfigured || found.snapshot.retry_after)
    return;
  const action = ["timeout", "offline", "invalid_response"].includes(
    found.snapshot.status,
  )
    ? "reconnect"
    : "refresh";
  await api(href + "/" + action, "POST", {});
}
export function createHealthStore(read = api, refreshHub = retryConnection) {
  let view = empty();
  const listeners = new Set<() => void>();
  function update(values: Partial<Snapshot>) {
    view = { ...view, ...values };
    listeners.forEach((notify) => notify());
  }
  async function group(section: Group) {
    const result: Partial<Snapshot> = {};
    try {
      if (section === "core") result.core = await read<CoreCheck>("/health");
      if (section === "runtime")
        result.runtime = await read<AgentStatus>("/runtime");
      if (section === "storage")
        result.storage = (await read<Storage[]>("/storage/locations")).map(
          storageRow,
        );
      if (section === "apps") {
        try {
          result.apps = (await read<AppInfo[]>("/apps")).map(appRow);
        } catch {
          // One unavailable adapter should not conceal every other application.
          const list = await read<AppInfo[]>("/apps?include_health=false");
          if (!list.length) throw new Error("unavailable");
          const items: AppCheck[] = [];
          for (const row of list) {
            try {
              items.push(await checkApp(row.id));
            } catch {
              items.push({ ...appRow(row), failed: true });
            }
          }
          result.apps = items;
        }
      }
      if (!result[section]) throw new Error("unavailable");
    } catch {
      update({
        errors: { ...view.errors, [section]: true },
        times: { ...view.times, [section]: Date.now() },
      });
      return;
    }
    update({
      ...result,
      errors: { ...view.errors, [section]: undefined },
      times: { ...view.times, [section]: Date.now() },
    });
  }
  async function checkApp(id: string) {
    const app = (await read<AppInfo[]>("/apps" + only(id))).find(
      (item) => item.id === id,
    );
    if (!app) throw new Error("unavailable");
    return appRow(app);
  }
  async function selected(target: Selected) {
    const id = target.item.id,
      measured = Date.now();
    if (target.type === "apps") {
      let value: AppCheck;
      try {
        if (target.item.packageId === "org.mediahub.fjordhub")
          await refreshHub(target.item);
        value = await checkApp(id);
      } catch {
        value = { ...target.item, failed: true, measured };
      }
      update({
        apps: view.apps?.map((item) => (item.id === id ? value : item)),
      });
    } else {
      let value: StoreCheck;
      try {
        const data = (
          await read<Storage[]>("/storage/locations" + only(id))
        ).find((item) => item.id === id);
        if (!data) throw new Error("unavailable");
        value = storageRow(data);
      } catch {
        value = { ...target.item, failed: true, measured };
      }
      update({
        storage: view.storage?.map((item) => (item.id === id ? value : item)),
      });
    }
  }
  async function run(target: Target, manual = true) {
    if (view.busy) return;
    update({ busy: testKey(target), finished: [] });
    try {
      if (target === "all")
        await Promise.all(
          sections.map(async (section) => {
            await group(section);
            if (manual) update({ finished: [...view.finished, section] });
          }),
        );
      else if (typeof target === "string") await group(target);
      else await selected(target);
    } finally {
      update({ busy: "", ready: true });
    }
  }
  return {
    getSnapshot: () => view,
    subscribe: (callback: () => void) => {
      listeners.add(callback);
      return () => {
        listeners.delete(callback);
      };
    },
    run,
  };
}
export type HealthSnapshot = Snapshot;
export type HealthTarget = Target;
export type AppAssessment = AppCheck;
export const HealthContext = createContext<ReturnType<
  typeof createHealthStore
> | null>(null);
