import { useEffect, useEffectEvent, useLayoutEffect, useMemo, useRef, useState, type RefObject } from "react";
import { ArrowUp, MessageCircle, Plus, Trash2, X } from "lucide-react";

import { Popover, PopoverAnchor, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { ChatQuote } from "@/lib/chat-history";
import { answerSelection, type AnswerSelection } from "@/lib/quote-selection";
import { cn } from "@/lib/utils";

// Keep the box clear of the app header.
const COLLISION_PADDING = { top: 56, left: 8, right: 8, bottom: 8 };
/** A selection still changing (keyboard, touch handles) is left to settle. */
const SETTLE_MS = 200;

/** A passage waiting in the message box, still highlighted in its answer. */
export interface PinnedQuote extends ChatQuote {
  id: string;
  range: Range;
}

/** Highlight ranges without touching the page (`::highlight(name)` in index.css); older browsers show none. */
function useHighlight(name: string, ranges: Range[]) {
  useEffect(() => {
    if (!ranges.length || typeof Highlight === "undefined" || typeof CSS === "undefined" || !CSS.highlights) return;
    CSS.highlights.set(name, new Highlight(...ranges));
    return () => {
      CSS.highlights.delete(name);
    };
  }, [name, ranges]);
}

/** The passage, then the question about it. */
function QuestionBox({
  quote,
  question,
  onQuestionChange,
  canSend,
  onSend,
  inputRef,
  action,
}: {
  quote: string;
  question: string;
  onQuestionChange: (question: string) => void;
  canSend: boolean;
  onSend: () => void;
  inputRef: RefObject<HTMLTextAreaElement | null>;
  action: { label: string; icon: React.ReactNode; onClick: () => void };
}) {
  useLayoutEffect(() => {
    const el = inputRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 120)}px`;
  }, [question, inputRef]);
  const sendable = canSend && !!question.trim();
  const button =
    "flex h-7 w-7 shrink-0 items-center justify-center rounded-full text-muted-foreground transition-colors hover:bg-muted hover:text-foreground disabled:pointer-events-none disabled:opacity-40";
  return (
    <>
      <p className="line-clamp-2 border-l-2 border-foreground/20 pl-2.5 text-xs leading-[1.4] text-muted-foreground">{quote}</p>
      <div className="mt-2 flex items-end gap-0.5">
        <textarea
          ref={inputRef}
          rows={1}
          value={question}
          onChange={(event) => onQuestionChange(event.target.value)}
          onKeyDown={(event) => {
            if (event.key !== "Enter" || event.shiftKey || event.nativeEvent.isComposing) return;
            event.preventDefault();
            if (sendable) onSend();
          }}
          placeholder="Ask about this"
          aria-label="Question about the quote"
          className="max-h-[120px] min-w-0 flex-1 resize-none bg-transparent py-1 text-sm leading-5 outline-none placeholder:text-muted-foreground/70"
        />
        <Tooltip>
          <TooltipTrigger asChild>
            <button type="button" aria-label={action.label} onClick={action.onClick} className={button}>
              {action.icon}
            </button>
          </TooltipTrigger>
          <TooltipContent>{action.label}</TooltipContent>
        </Tooltip>
        <Tooltip>
          <TooltipTrigger asChild>
            <button type="button" aria-label="Send question" disabled={!sendable} onClick={onSend} className={button}>
              <ArrowUp className="h-4 w-4" />
            </button>
          </TooltipTrigger>
          <TooltipContent>Send now (Enter)</TooltipContent>
        </Tooltip>
      </div>
    </>
  );
}

const BOX_CLASS = "w-80 max-w-[calc(100vw-1rem)] rounded-2xl p-3";

/**
 * Select a passage of an answer: a box opens on it to ask about it, now or in
 * the next message. The selection keeps the focus, so it can still be copied;
 * typing goes to the box.
 */
export function QuoteSelection({
  canSend,
  onSend,
  onPin,
}: {
  canSend: boolean;
  /** Ask now; `sent` closes the box, which stays when the question could not go. */
  onSend: (quote: ChatQuote, sent: () => void) => void;
  onPin: (quote: Omit<PinnedQuote, "id">) => void;
}) {
  const [selected, setSelected] = useState<AnswerSelection | null>(null);
  const [question, setQuestion] = useState("");
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const boxRef = useRef<HTMLDivElement>(null);
  useHighlight(
    "chat-quote-selection",
    useMemo(() => (selected ? [selected.range] : []), [selected]),
  );

  const close = () => {
    setSelected(null);
    setQuestion("");
  };
  const read = useEffectEvent(() => {
    // In the box: the page's selection is no longer the reader's.
    if (boxRef.current?.contains(document.activeElement)) return;
    const next = answerSelection(document.getSelection());
    if (next) setSelected(next);
    else if (selected) close();
  });
  useEffect(() => {
    let timer: number | undefined;
    let pressed = false;
    let changed = false;
    const settle = (delay: number) => {
      window.clearTimeout(timer);
      timer = window.setTimeout(() => {
        changed = false;
        read();
      }, delay);
    };
    const onSelection = () => {
      changed = true;
      if (!pressed) settle(SETTLE_MS);
    };
    // Dragging with the mouse: wait for the button's release.
    const onDown = (event: PointerEvent) => {
      if (event.pointerType !== "touch") pressed = true;
    };
    const onUp = () => {
      pressed = false;
      if (changed) settle(0);
    };
    document.addEventListener("selectionchange", onSelection);
    document.addEventListener("pointerdown", onDown, true);
    document.addEventListener("pointerup", onUp, true);
    document.addEventListener("pointercancel", onUp, true);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener("selectionchange", onSelection);
      document.removeEventListener("pointerdown", onDown, true);
      document.removeEventListener("pointerup", onUp, true);
      document.removeEventListener("pointercancel", onUp, true);
    };
  }, []);

  // Typing right after selecting starts the question.
  const open = !!selected;
  useEffect(() => {
    if (!open) return;
    const onKey = (event: globalThis.KeyboardEvent) => {
      if (event.key.length !== 1 || event.key === " " || event.ctrlKey || event.metaKey || event.altKey) return;
      if (event.target instanceof Element && event.target.closest("input, textarea, select, [contenteditable]")) return;
      inputRef.current?.focus();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open]);

  const anchor = useMemo(() => {
    if (!selected) return null;
    const { range } = selected;
    const around = range.commonAncestorContainer;
    // `contextElement`: the box follows the answer when the chat scrolls.
    return {
      current: {
        getBoundingClientRect: () => range.getBoundingClientRect(),
        contextElement: around instanceof Element ? around : (around.parentElement ?? undefined),
      },
    };
  }, [selected]);

  if (!selected || !anchor) return null;
  const { messageId, text, range } = selected;
  return (
    <Popover open onOpenChange={(next) => !next && close()}>
      <PopoverAnchor virtualRef={anchor} />
      <PopoverContent
        ref={boxRef}
        side="top"
        align="center"
        sideOffset={8}
        collisionPadding={COLLISION_PADDING}
        aria-label="Ask about the selected text"
        className={BOX_CLASS}
        onOpenAutoFocus={(event) => event.preventDefault()}
        onCloseAutoFocus={(event) => event.preventDefault()}
      >
        <QuestionBox
          quote={text}
          question={question}
          onQuestionChange={setQuestion}
          canSend={canSend}
          onSend={() => onSend({ messageId, text, question: question.trim() }, close)}
          inputRef={inputRef}
          action={{
            label: "Add to message",
            icon: <Plus className="h-4 w-4" />,
            onClick: () => {
              onPin({ messageId, text, question: question.trim(), range });
              close();
            },
          }}
        />
      </PopoverContent>
    </Popover>
  );
}

function QuoteChip({
  quote,
  canSend,
  onChange,
  onRemove,
  onSend,
}: {
  quote: PinnedQuote;
  canSend: boolean;
  onChange: (question: string) => void;
  onRemove: () => void;
  onSend: () => void;
}) {
  const [open, setOpen] = useState(false);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const label = quote.question.trim() || quote.text;
  return (
    <span className="flex max-w-[260px] items-center rounded-full border bg-card text-xs">
      <Popover open={open} onOpenChange={setOpen}>
        <PopoverTrigger asChild>
          <button
            type="button"
            aria-label={`Quote: ${label}`}
            className="flex min-w-0 items-center gap-1.5 rounded-l-full py-1 pl-2 pr-1 transition-colors hover:text-primary"
          >
            <MessageCircle className="h-3.5 w-3.5 shrink-0 text-primary" />
            <span className="truncate">{label}</span>
          </button>
        </PopoverTrigger>
        <PopoverContent
          side="top"
          align="start"
          sideOffset={8}
          collisionPadding={COLLISION_PADDING}
          aria-label="Quoted text"
          className={BOX_CLASS}
          onOpenAutoFocus={(event) => {
            event.preventDefault();
            inputRef.current?.focus();
          }}
        >
          <QuestionBox
            quote={quote.text}
            question={quote.question}
            onQuestionChange={onChange}
            canSend={canSend}
            onSend={onSend}
            inputRef={inputRef}
            action={{ label: "Remove", icon: <Trash2 className="h-4 w-4" />, onClick: onRemove }}
          />
        </PopoverContent>
      </Popover>
      <button
        type="button"
        aria-label="Remove quote"
        onClick={onRemove}
        className="mr-1.5 rounded-full p-0.5 text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
      >
        <X className="h-3 w-3" />
      </button>
    </span>
  );
}

/** The passages the next message asks about: each opens to change its question, and stays highlighted in its answer. */
export function QuoteChips({
  quotes,
  canSend,
  onChange,
  onSend,
  className,
}: {
  quotes: PinnedQuote[];
  canSend: boolean;
  onChange: (quotes: PinnedQuote[]) => void;
  /** Ask about this one alone, now. */
  onSend: (quote: PinnedQuote) => void;
  className?: string;
}) {
  useHighlight(
    "chat-quote-pinned",
    useMemo(() => quotes.map((q) => q.range), [quotes]),
  );
  if (!quotes.length) return null;
  return (
    <div className={cn("flex flex-wrap gap-1.5", className)}>
      {quotes.map((quote) => (
        <QuoteChip
          key={quote.id}
          quote={quote}
          canSend={canSend}
          onChange={(question) => onChange(quotes.map((q) => (q.id === quote.id ? { ...q, question } : q)))}
          onRemove={() => onChange(quotes.filter((q) => q.id !== quote.id))}
          onSend={() => onSend(quote)}
        />
      ))}
    </div>
  );
}

/** The passages a sent question is about, each with its own question if it had one. */
export function QuotedPassages({ quotes }: { quotes: ChatQuote[] }) {
  return quotes.map((quote, index) => (
    <div key={index} className="mb-1.5 last:mb-0">
      <blockquote className="line-clamp-6 border-l-2 border-foreground/25 pl-2.5 text-[13px] leading-5 text-muted-foreground">
        {quote.text}
      </blockquote>
      {quote.question && <p className="mt-1">{quote.question}</p>}
    </div>
  ));
}
