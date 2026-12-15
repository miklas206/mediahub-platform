import { emptyPlexView } from "./plex-view";
import { useLayoutEffect, useRef, useState } from "react";
import type { User } from "./contracts";

export type HomeView = {
  query: string;
  filter: string;
  y: number;
  focus?: { appId?: string; target: string; top: number };
};

export function emptyHome(): HomeView {
  return { query: "", filter: "all", y: 0 };
}

// Only view controls survive expiry. The actual catalog and requests belong to
// ServiceSnapshots and are cleared even when the same account signs back in.
export class AccountView {
  private owner?: Pick<User, "id" | "role">;
  home = emptyHome();
  plex = emptyPlexView();

  enter(user: Pick<User, "id" | "role">) {
    const changed = !!this.owner &&
      (this.owner.id !== user.id || this.owner.role !== user.role);
    if (changed) this.clear();
    this.owner = { id: user.id, role: user.role };
    return changed;
  }
  clear() {
    this.owner = undefined;
    this.home = emptyHome();
    this.plex = emptyPlexView();
  }
}

const controls = [
  ".hub-card-settings", ".hub-card-action", ".hub-card-extension",
  ".hub-search input", ".hub-filters [aria-pressed=true]",
];

export function useHomeNavigation(saved: HomeView | undefined, ready: boolean) {
  const local = useRef(emptyHome());
  const view = saved ?? local.current;
  const root = useRef<HTMLDivElement>(null);
  const [query, changeQuery] = useState(view.query);
  const [filter, changeFilter] = useState(view.filter);
  const [resume] = useState(() => ({ y: view.y, focus: view.focus }));
  const restored = useRef(false);

  useLayoutEffect(() => {
    const element = root.current;
    if (!element) return;
    const remember = (event: Event) => {
      const current = event.target;
      if (!(current instanceof Element)) return;
      const target = controls.find(selector => current.closest(selector));
      const control = target && current.closest<HTMLElement>(target);
      if (!target || !control) return;
      const appId = control.closest<HTMLElement>("[data-app-id]")?.dataset.appId;
      view.y = window.scrollY;
      view.focus = { appId, target, top: control.getBoundingClientRect().top };
    };
    const position = () => {
      if (restored.current) view.y = window.scrollY;
    };
    element.addEventListener("focusin", remember);
    // Safari can open a link without focusing it.
    element.addEventListener("click", remember, true);
    window.addEventListener("scroll", position, { passive: true });
    const restore = history.scrollRestoration;
    history.scrollRestoration = "manual";
    return () => {
      element.removeEventListener("focusin", remember);
      element.removeEventListener("click", remember, true);
      window.removeEventListener("scroll", position);
      history.scrollRestoration = restore;
    };
  }, [view]);

  useLayoutEffect(() => {
    if (!ready || restored.current || !root.current) return;
    const element = root.current;
    const frame = requestAnimationFrame(() => {
      restored.current = true;
      if (document.activeElement && document.activeElement !== document.body) return;
      const { focus } = resume;
      const card = focus?.appId
        ? [...element.querySelectorAll<HTMLElement>("[data-app-id]")]
            .find(item => item.dataset.appId === focus.appId)
        : element;
      const control = focus && (card?.querySelector<HTMLElement>(focus.target)
        || card?.querySelector<HTMLElement>(".hub-card-action")
        || element.querySelector<HTMLElement>(".hub-search input"));
      window.scrollTo({ top: resume.y, behavior: "instant" });
      if (!control || !focus) return;
      control.focus({ preventScroll: true });
      const rect = control.getBoundingClientRect();
      if (rect.top < 72 || rect.bottom > innerHeight - 32) {
        const top = Math.max(80, Math.min(innerHeight - rect.height - 44, focus.top));
        window.scrollBy({ top: rect.top - top, behavior: "instant" });
      }
    });
    return () => cancelAnimationFrame(frame);
  }, [ready, resume]);

  return {
    root, query, filter,
    setQuery(value: string) { view.query = value; changeQuery(value); },
    setFilter(value: string) { view.filter = value; changeFilter(value); },
  };
}
