import { useEffect, useEffectEvent, useRef, useState, type KeyboardEvent, type PointerEvent as ReactPointerEvent } from "react";
import { useQuery } from "@tanstack/react-query";
import { AlertCircle, ExternalLink, FileText, Globe, Loader2, Maximize2, Minimize2, X } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Markdown } from "@/components/chat/markdown";
import { cn } from "@/lib/utils";
import { ApiError, apiUrl, TOKEN_KEY } from "@/lib/api/client";
import {
  fetchChunkText,
  fetchSourceObjectUrl,
  sourceLabel,
  sourceViewer,
  type ChatSource,
  type DocumentSource,
} from "@/lib/api/chat";

export function errorMessage(error: unknown): string {
  if (error instanceof ApiError || error instanceof Error) return error.message;
  return String(error);
}

export function ErrorNote({ children }: { children: React.ReactNode }) {
  return (
    <div className="flex items-start gap-2 rounded-xl border border-destructive/30 bg-destructive/5 px-3 py-2 text-sm text-destructive">
      <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" />
      <div className="min-w-0 break-words">{children}</div>
    </div>
  );
}

/** Narrowest the panel gets, and the room it always leaves the conversation. */
const MIN_PANEL_WIDTH = 320;
const MIN_CHAT_WIDTH = 360;
const KEY_STEP = 32;

export function SourcePanel({
  source,
  index,
  onClose,
  resizable,
  width,
  onResize,
}: {
  source: ChatSource;
  index: number;
  onClose: () => void;
  /** Side by side with the conversation (wide screens); else the panel covers it. */
  resizable: boolean;
  /** Width in px chosen by the user; null for the default. */
  width: number | null;
  onResize: (width: number | null) => void;
}) {
  const viewer = sourceViewer(source);
  const Icon = source.kind === "web" ? Globe : FileText;
  const ref = useRef<HTMLElement>(null);
  const [dragging, setDragging] = useState(false);
  const [maximized, setMaximized] = useState(false);
  const restoreWidth = useRef<number | null>(null);
  const endDrag = useRef<(() => void) | null>(null);
  // Widest the panel may render now; re-measured as the row or the chat list changes.
  const [cap, setCap] = useState<number | null>(null);

  // A drag still running when the panel closes (Escape) must not keep resizing it.
  useEffect(() => () => endDrag.current?.(), []);

  // While dragging, the whole page shows the resize cursor and nothing gets selected.
  useEffect(() => {
    if (!dragging) return;
    const { classList } = document.body;
    classList.add("select-none", "cursor-col-resize");
    return () => classList.remove("select-none", "cursor-col-resize");
  }, [dragging]);

  /** Widest the panel may get: the conversation column keeps MIN_CHAT_WIDTH. */
  const maxWidth = () => {
    const panel = ref.current;
    const chat = panel?.previousElementSibling;
    if (!panel || !chat) return MIN_PANEL_WIDTH;
    return Math.max(MIN_PANEL_WIDTH, panel.getBoundingClientRect().right - chat.getBoundingClientRect().left - MIN_CHAT_WIDTH);
  };
  const clampWidth = (w: number) => Math.round(Math.min(maxWidth(), Math.max(MIN_PANEL_WIDTH, w)));
  const currentWidth = () => ref.current?.getBoundingClientRect().width ?? MIN_PANEL_WIDTH;

  useEffect(() => {
    const panel = ref.current;
    const row = panel?.parentElement;
    const chat = panel?.previousElementSibling;
    if (!resizable || !panel || !row || !chat) return;
    // Fires once on observe, then on every size change.
    const observer = new ResizeObserver(() => setCap(maxWidth()));
    observer.observe(row);
    observer.observe(chat);
    return () => observer.disconnect();
  }, [resizable]);

  const startDrag = (event: ReactPointerEvent) => {
    if (event.button !== 0 || !ref.current) return;
    event.preventDefault();
    const right = ref.current.getBoundingClientRect().right;
    setDragging(true);
    setMaximized(false);
    const move = (e: PointerEvent) => onResize(clampWidth(right - e.clientX));
    const end = () => {
      endDrag.current = null;
      setDragging(false);
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", end);
      window.removeEventListener("pointercancel", end);
    };
    endDrag.current = end;
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", end);
    window.addEventListener("pointercancel", end);
  };

  const onHandleKey = (event: KeyboardEvent) => {
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
    event.preventDefault();
    setMaximized(false);
    onResize(clampWidth(currentWidth() + (event.key === "ArrowLeft" ? KEY_STEP : -KEY_STEP)));
  };

  const toggleMaximize = () => {
    if (maximized) {
      onResize(restoreWidth.current);
    } else {
      restoreWidth.current = width;
      onResize(maxWidth());
    }
    setMaximized(!maximized);
  };

  return (
    <aside
      ref={ref}
      style={
        resizable && width !== null
          ? { width: cap === null ? width : Math.min(width, cap), maxWidth: `calc(100% - ${MIN_CHAT_WIDTH}px)` }
          : undefined
      }
      className={cn(
        "absolute inset-0 z-30 flex flex-col bg-card lg:relative lg:inset-auto lg:z-auto lg:shrink-0 lg:border-l",
        width === null && "lg:w-[44%] lg:max-w-[720px]",
      )}
    >
      {resizable && (
        <div
          role="separator"
          aria-orientation="vertical"
          aria-label="Resize the source panel"
          tabIndex={0}
          onPointerDown={startDrag}
          onKeyDown={onHandleKey}
          onDoubleClick={() => {
            setMaximized(false);
            onResize(null);
          }}
          title="Drag to resize, double-click to reset"
          className="group/handle absolute inset-y-0 -left-1.5 z-20 flex w-3 cursor-col-resize justify-center outline-none"
        >
          <span
            className={cn(
              "h-full w-0.5 transition-colors group-hover/handle:bg-primary/40 group-focus-visible/handle:bg-primary/60",
              dragging && "bg-primary/60",
            )}
          />
        </div>
      )}
      <div className="flex h-12 shrink-0 items-center gap-2.5 border-b px-4">
        <span className="flex h-6 min-w-6 items-center justify-center rounded-md bg-primary/10 px-1.5 text-[11px] font-semibold text-primary">
          {index + 1}
        </span>
        <Icon className="h-4 w-4 shrink-0 text-muted-foreground" />
        <span className="flex-1 truncate text-sm font-medium" title={sourceLabel(source)}>
          {sourceLabel(source)}
        </span>
        {resizable && (
          <Button
            variant="ghost"
            size="icon"
            className="h-8 w-8 rounded-full"
            onClick={toggleMaximize}
            aria-label={maximized ? "Restore the source panel" : "Widen the source panel"}
            title={maximized ? "Restore" : "Widen"}
          >
            {maximized ? <Minimize2 className="h-4 w-4" /> : <Maximize2 className="h-4 w-4" />}
          </Button>
        )}
        <Button
          variant="ghost"
          size="icon"
          className="h-8 w-8 rounded-full"
          onClick={onClose}
          aria-label="Close source"
          // Covering the conversation: focus moves in, and back to the source when it closes.
          autoFocus={!resizable}
        >
          <X className="h-4 w-4" />
        </Button>
      </div>
      <div className={cn("min-h-0 flex-1 overflow-auto", dragging && "pointer-events-none")}>
        {source.kind === "web" ? (
          <div className="space-y-3 p-5">
            <a
              href={source.url}
              target="_blank"
              rel="noopener noreferrer"
              className="flex items-center gap-1.5 font-medium text-primary hover:underline"
            >
              {source.title || source.url}
              <ExternalLink className="h-3.5 w-3.5" />
            </a>
            <p className="break-all text-xs text-muted-foreground">{source.url}</p>
            {source.snippet && <p className="whitespace-pre-wrap text-sm leading-6">{source.snippet}</p>}
          </div>
        ) : viewer === "text" ? (
          <ChunkText source={source} />
        ) : (
          <FileViewer key={`${source.filePath}#${source.page}`} source={source} />
        )}
      </div>
    </aside>
  );
}

function ChunkText({ source }: { source: DocumentSource }) {
  const query = useQuery({
    queryKey: ["chat-v2", "chunk", source.chunkPath],
    enabled: !!source.chunkPath,
    queryFn: () => fetchChunkText(source.chunkPath!),
    staleTime: Infinity,
  });
  if (!source.chunkPath) return <p className="p-5 text-sm text-muted-foreground">This passage is not available.</p>;
  if (query.isLoading) return <PanelLoading />;
  if (query.isError)
    return (
      <div className="p-5">
        <ErrorNote>{errorMessage(query.error)}</ErrorNote>
      </div>
    );
  return (
    <div className="p-5">
      <div className="mb-3 text-[11px] font-semibold uppercase tracking-wider text-muted-foreground">Cited passage</div>
      <div className="rounded-xl border bg-muted/30 p-4">
        <Markdown>{query.data || "_Empty passage._"}</Markdown>
      </div>
    </div>
  );
}

function PanelLoading() {
  return (
    <div className="flex h-full items-center justify-center p-8 text-sm text-muted-foreground">
      <Loader2 className="mr-2 h-4 w-4 animate-spin" /> Loading…
    </div>
  );
}

/**
 * Audio and video straight from `/static`, so they stream as they play: only
 * with a cookie session on this origin. A bearer token can't ride on a media
 * request, so token sessions download the file first.
 */
function streamableUrl(source: DocumentSource): string | null {
  const viewer = sourceViewer(source);
  if ((viewer !== "video" && viewer !== "audio") || !source.filePath || localStorage.getItem(TOKEN_KEY)) return null;
  const url = new URL(apiUrl(source.filePath), window.location.href);
  return url.origin === window.location.origin ? url.href : null;
}

function FileViewer({ source }: { source: DocumentSource }) {
  const path = source.filePath;
  const streamed = streamableUrl(source);
  // Tagged with the file it answers: a new one shows loading, never the last one's file or error.
  // Keyed by path, not by the object: another tab's save replaces the object, not the file.
  const [result, setResult] = useState<{ path: string | null; url?: string; error?: string } | null>(null);
  const current = result?.path === path ? result : null;
  const error = current?.error ?? null;
  const url = error ? null : (streamed ?? current?.url ?? null);
  // A streamed file that fails to play falls back like one that failed to download.
  const failed = () => setResult({ path, error: "the file could not be played" });
  const viewer = sourceViewer(source);
  const load = useEffectEvent((signal: AbortSignal) => fetchSourceObjectUrl(source, signal));

  useEffect(() => {
    if (streamed) return;
    const controller = new AbortController();
    let objectUrl: string | null = null;
    load(controller.signal)
      .then((u) => {
        objectUrl = u;
        setResult({ path, url: u });
      })
      .catch((e) => {
        if (!controller.signal.aborted) setResult({ path, error: errorMessage(e) });
      });
    return () => {
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [path, streamed]);

  if (error) {
    // The original may be gone while its passage is still indexed.
    return source.chunkPath ? (
      <div>
        <p className="px-5 pt-5 text-xs text-muted-foreground">The original file could not be opened ({error}).</p>
        <ChunkText source={source} />
      </div>
    ) : (
      <div className="p-5">
        <ErrorNote>{error}</ErrorNote>
      </div>
    );
  }
  if (!url) return <PanelLoading />;

  switch (viewer) {
    case "pdf":
      return (
        <iframe
          title={sourceLabel(source)}
          src={source.page ? `${url}#page=${encodeURIComponent(source.page)}` : url}
          className="h-full w-full border-0"
        />
      );
    case "image":
      return <img src={url} alt={source.filename} className="mx-auto max-h-full max-w-full object-contain p-4" />;
    case "video":
      return <video src={url} controls onError={failed} className="w-full p-4" />;
    case "audio":
      return (
        <div className="p-5">
          <audio src={url} controls onError={failed} className="w-full" />
        </div>
      );
    default:
      return null;
  }
}
