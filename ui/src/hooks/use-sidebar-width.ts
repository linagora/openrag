import { useCallback, useState } from "react";

const STORAGE_KEY = "openrag_sidebar_width";
/** Below it "New chat" and its NEW marker no longer fit: fold the sidebar instead. */
export const MIN_SIDEBAR_WIDTH = 224;
export const MAX_SIDEBAR_WIDTH = 480;

export const clampSidebarWidth = (width: number) =>
  Math.round(Math.min(MAX_SIDEBAR_WIDTH, Math.max(MIN_SIDEBAR_WIDTH, width)));

/** The CSS width: whatever was picked, the page keeps half of the window. */
export const sidebarWidthCss = (width: number) => `min(${width}px, 50vw)`;

function load(): number | null {
  try {
    const width = Number(localStorage.getItem(STORAGE_KEY));
    return Number.isFinite(width) && width > 0 ? clampSidebarWidth(width) : null;
  } catch {
    return null;
  }
}

/** The sidebar's width, kept in this browser; null is the default one. */
export function useSidebarWidth() {
  const [width, setWidth] = useState(load);
  const resize = useCallback((next: number | null) => {
    setWidth(next);
    try {
      if (next === null) localStorage.removeItem(STORAGE_KEY);
      else localStorage.setItem(STORAGE_KEY, String(next));
    } catch {
      // Kept until the page is closed.
    }
  }, []);
  return [width, resize] as const;
}
