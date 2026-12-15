import {
  createContext,
  useContext,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import type { PlexLibrary } from "./plex-libraries";

export const emptyPlexView = () => ({
  library: "",
  top: null as number | null,
});
export const PlexViewContext = createContext<ReturnType<
  typeof emptyPlexView
> | null>(null);

// The authenticated workspace owns only the selection and its on-screen position.
export function useLibraryView(libraries?: PlexLibrary[]) {
  const view = useContext(PlexViewContext);
  const [selected, setSelected] = useState(view?.library || "");
  const [saved] = useState(() => view?.top);
  const restored = useRef(false);
  const control = useRef<HTMLLabelElement>(null);
  const active = libraries?.some((row) => row.id === selected) ? selected : "";
  useLayoutEffect(() => {
    const target = control.current;
    if (!view || !target || !libraries?.length) return;
    const remember = () => {
      const y = target.getBoundingClientRect().top;
      view.top =
        y < window.innerHeight && y > -target.parentElement!.offsetHeight
          ? y
          : null;
    };
    if (!restored.current && saved != null && active) {
      window.scrollBy({
        top: target.getBoundingClientRect().top - saved,
        behavior: "instant",
      });
    }
    restored.current = true;
    window.addEventListener("scroll", remember, { passive: true });
    return () => window.removeEventListener("scroll", remember);
  }, [active, libraries, saved, view]);
  return {
    active,
    control,
    select: (id: string) => {
      setSelected(id);
      if (view) {
        view.library = id;
        view.top = control.current?.getBoundingClientRect().top ?? null;
      }
    },
  };
}
