import { useRef, type KeyboardEvent, type PointerEvent } from "react";
import { MAX_SIDEBAR_WIDTH, MIN_SIDEBAR_WIDTH, clampSidebarWidth, sidebarWidthCss } from "@/hooks/use-sidebar-width";

const KEY_STEP = 16;

const wrapperOf = (handle: Element) => handle.closest<HTMLElement>("[data-slot=sidebar-wrapper]");
const widthOf = (handle: Element) =>
  handle.closest("[data-slot=sidebar-container]")?.getBoundingClientRect().width ?? MIN_SIDEBAR_WIDTH;

/** The sidebar's right edge: drag it, or use the arrow keys, to resize; double-click to reset. */
export function SidebarResizeHandle({
  width,
  onResize,
}: {
  width: number | null;
  onResize: (width: number | null) => void;
}) {
  // While dragging, the width is written straight to the CSS: rendering every
  // page and the chat at each move would lag behind the mouse.
  const dragged = useRef<number | null>(null);

  const start = (event: PointerEvent<HTMLDivElement>) => {
    if (event.button !== 0) return;
    event.preventDefault();
    // Captured, the moves still arrive over a PDF's frame.
    event.currentTarget.setPointerCapture(event.pointerId);
    wrapperOf(event.currentTarget)?.setAttribute("data-resizing", "");
  };
  const move = (event: PointerEvent<HTMLDivElement>) => {
    if (!event.currentTarget.hasPointerCapture(event.pointerId)) return;
    dragged.current = clampSidebarWidth(event.clientX);
    wrapperOf(event.currentTarget)?.style.setProperty("--sidebar-width", sidebarWidthCss(dragged.current));
  };
  const end = (event: PointerEvent<HTMLDivElement>) => {
    wrapperOf(event.currentTarget)?.removeAttribute("data-resizing");
    if (dragged.current !== null) onResize(dragged.current);
    dragged.current = null;
  };
  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
    event.preventDefault();
    const step = event.key === "ArrowRight" ? KEY_STEP : -KEY_STEP;
    onResize(clampSidebarWidth((width ?? widthOf(event.currentTarget)) + step));
  };

  return (
    <div
      role="separator"
      aria-orientation="vertical"
      aria-label="Resize the sidebar"
      aria-valuemin={MIN_SIDEBAR_WIDTH}
      aria-valuemax={MAX_SIDEBAR_WIDTH}
      aria-valuenow={width ?? undefined}
      tabIndex={0}
      title="Drag to resize, double-click to reset"
      onPointerDown={start}
      onPointerMove={move}
      onLostPointerCapture={end}
      onKeyDown={onKeyDown}
      onDoubleClick={() => onResize(null)}
      className="group/handle absolute inset-y-0 -right-1.5 z-20 hidden w-3 cursor-col-resize touch-none select-none justify-center outline-none group-data-[collapsible=icon]:hidden md:flex"
    >
      <span className="h-full w-0.5 transition-colors group-hover/handle:bg-primary/60 group-focus-visible/handle:bg-primary group-active/handle:bg-primary" />
    </div>
  );
}
