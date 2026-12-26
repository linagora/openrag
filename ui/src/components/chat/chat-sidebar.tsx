import { useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Search, SquarePen, Trash2, TriangleAlert } from "lucide-react";

import { ChatSearchDialog } from "@/components/chat/chat-search-dialog";
import { sidebarItemClassName, sidebarItemInactiveClassName } from "@/components/layout/sidebar-item";
import { NewBadge } from "@/components/shared/new-badge";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { MAX_CONVERSATIONS, groupByDate, type Conversation } from "@/lib/chat-history";
import { cn } from "@/lib/utils";

/** Where the app's sidebar lets the chat render: null while it isn't there (closed on a phone). */
export interface ChatSidebarSlots {
  /** Above the navigation. */
  top: HTMLElement | null;
  /** Below the navigation. */
  history: HTMLElement | null;
}

/** Where the chats are kept: shown on hover, on focus and, for touch screens, on a tap. */
function StorageNote() {
  const [open, setOpen] = useState(false);
  const note = `Kept only in this browser: the ${MAX_CONVERSATIONS} most recent, deleted when you sign out.`;
  return (
    <TooltipProvider delayDuration={100}>
      <Tooltip open={open} onOpenChange={setOpen}>
        <TooltipTrigger asChild>
          <button
            type="button"
            aria-label={note}
            onClick={(event) => {
              // The tooltip would close on a click.
              event.preventDefault();
              setOpen(true);
            }}
            className="flex h-6 w-6 items-center justify-center rounded-md text-amber-300 outline-none focus-visible:ring-2 focus-visible:ring-sidebar-ring"
          >
            <TriangleAlert className="h-4 w-4" />
          </button>
        </TooltipTrigger>
        <TooltipContent side="top" collisionPadding={8} className="max-w-56">
          {note}
        </TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}

/**
 * The chat's part of the app's sidebar, on every page: "New chat" and "Search
 * chats" at the top, the past chats below the navigation. The sidebar folded to
 * icons keeps only the two buttons.
 */
export function ChatSidebar({
  slots,
  onChatPage,
  conversations,
  activeId,
  onNew,
  onSelect,
  onFound,
  onDelete,
}: {
  slots: ChatSidebarSlots;
  /** The chat page is the one shown: its open chat is marked, and its shortcut works. */
  onChatPage: boolean;
  conversations: Conversation[];
  activeId: string | null;
  onNew: () => void;
  onSelect: (id: string, byKeyboard: boolean) => void;
  /** A chat picked in the search. */
  onFound: (id: string) => void;
  onDelete: (conversation: Conversation) => void;
}) {
  const [searching, setSearching] = useState(false);
  const searchButton = useRef<HTMLButtonElement>(null);
  const groups = useMemo(() => groupByDate(conversations), [conversations]);

  return (
    <>
      {slots.top &&
        createPortal(
          <div className="px-5 pt-3 group-data-[collapsible=icon]:px-1.5">
            <button
              type="button"
              onClick={onNew}
              title={onChatPage ? "New chat (Ctrl+Shift+O)" : "New chat"}
              aria-label="New chat"
              className={cn(
                sidebarItemClassName,
                "@container w-full bg-sidebar-foreground/10 text-sidebar-foreground hover:bg-sidebar-foreground/20",
              )}
            >
              <SquarePen className="h-4.5 w-4.5 shrink-0" />
              <span className="truncate group-data-[collapsible=icon]:hidden">New chat</span>
              <span className="ml-auto flex items-center gap-1.5 group-data-[collapsible=icon]:hidden">
                {/* Gone when the sidebar is narrowed: "New chat" stays whole. */}
                <span className="hidden rounded bg-sidebar-foreground/15 px-1 py-px text-[10px] font-semibold uppercase @min-[185px]:inline">
                  Beta
                </span>
                <NewBadge feature="sidebar.chat_v2" className="bg-sidebar-primary text-sidebar-primary-foreground" />
              </span>
            </button>
            <button
              ref={searchButton}
              type="button"
              onClick={() => setSearching(true)}
              title="Search chats"
              aria-label="Search chats"
              aria-haspopup="dialog"
              className={cn(sidebarItemClassName, sidebarItemInactiveClassName, "mt-1 w-full")}
            >
              <Search className="h-4.5 w-4.5 shrink-0" />
              <span className="truncate group-data-[collapsible=icon]:hidden">Search chats</span>
            </button>
          </div>,
          slots.top,
        )}
      {slots.history &&
        createPortal(
          <section aria-label="Chats" className="border-t border-sidebar-foreground/30 px-2 pb-2 pt-4 group-data-[collapsible=icon]:hidden">
            <div className="flex items-center gap-1 px-3">
              <h2 className="text-base font-semibold text-sidebar-foreground">Chats</h2>
              <StorageNote />
            </div>
            {groups.length === 0 && (
              <p className="px-3 py-4 text-sm text-sidebar-foreground/90">Your chats will appear here.</p>
            )}
            {groups.map((group) => (
              <div key={group.label} className="mt-3">
                <div className="px-3 pb-1 text-xs font-semibold text-sidebar-foreground/80">{group.label}</div>
                {group.items.map((c) => (
                  <div key={c.id} className="group/item relative">
                    <button
                      type="button"
                      onClick={(event) => onSelect(c.id, event.detail === 0)}
                      aria-current={(onChatPage && c.id === activeId) || undefined}
                      className={cn(
                        "flex w-full items-center gap-2 rounded-lg px-3 py-1.5 pr-8 text-left text-sm transition-colors",
                        onChatPage && c.id === activeId
                          ? "bg-sidebar-accent font-medium text-sidebar-accent-foreground"
                          : "text-sidebar-foreground/90 hover:bg-sidebar-accent/60 hover:text-sidebar-accent-foreground",
                      )}
                      title={c.title}
                    >
                      <span className="truncate">{c.title}</span>
                      {c.messages.some((m) => m.status === "streaming") && (
                        <span
                          className="ml-auto h-1.5 w-1.5 shrink-0 animate-pulse rounded-full bg-sidebar-primary"
                          aria-label="Answering"
                        />
                      )}
                    </button>
                    <button
                      type="button"
                      onClick={() => onDelete(c)}
                      aria-label={`Delete chat ${c.title}`}
                      className="absolute right-1 top-1/2 flex h-6 w-6 -translate-y-1/2 items-center justify-center rounded-md text-sidebar-foreground/70 opacity-0 transition hover:bg-sidebar-foreground/20 hover:text-sidebar-foreground focus:opacity-100 group-hover/item:opacity-100 [@media(hover:none)]:opacity-100"
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  </div>
                ))}
              </div>
            ))}
          </section>,
          slots.history,
        )}
      <ChatSearchDialog
        open={searching}
        onOpenChange={setSearching}
        conversations={conversations}
        onPick={onFound}
        opener={searchButton}
      />
    </>
  );
}
