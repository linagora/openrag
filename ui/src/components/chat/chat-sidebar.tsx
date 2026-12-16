import { useMemo, useState } from "react";
import { createPortal } from "react-dom";
import { Search, SquarePen, Trash2, TriangleAlert } from "lucide-react";

import { sidebarItemClassName } from "@/components/layout/sidebar-item";
import { NewBadge } from "@/components/shared/new-badge";
import { MAX_CONVERSATIONS, groupByDate, type Conversation } from "@/lib/chat-history";
import { cn } from "@/lib/utils";

/** Where the app's sidebar lets the chat render: null while it isn't there (closed on a phone). */
export interface ChatSidebarSlots {
  /** Above the navigation. */
  top: HTMLElement | null;
  /** Below the navigation. */
  history: HTMLElement | null;
}

/**
 * The chat's part of the app's sidebar, on every page: "New chat" at the top,
 * the past chats below the navigation. The sidebar folded to icons keeps only
 * "New chat".
 */
export function ChatSidebar({
  slots,
  onChatPage,
  conversations,
  activeId,
  onNew,
  onSelect,
  onDelete,
}: {
  slots: ChatSidebarSlots;
  /** The chat page is the one shown: its open chat is marked, and its shortcut works. */
  onChatPage: boolean;
  conversations: Conversation[];
  activeId: string | null;
  onNew: () => void;
  onSelect: (id: string, byKeyboard: boolean) => void;
  onDelete: (conversation: Conversation) => void;
}) {
  const [search, setSearch] = useState("");
  const groups = useMemo(() => {
    const q = search.trim().toLowerCase();
    return groupByDate(
      q
        ? conversations.filter(
            (c) => c.title.toLowerCase().includes(q) || c.messages.some((m) => m.content.toLowerCase().includes(q)),
          )
        : conversations,
    );
  }, [conversations, search]);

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
          </div>,
          slots.top,
        )}
      {slots.history &&
        createPortal(
          <section aria-label="Chats" className="border-t border-sidebar-foreground/30 px-2 pb-2 pt-4 group-data-[collapsible=icon]:hidden">
            <h2 className="px-3 pb-2 text-base font-semibold text-sidebar-foreground">Chats</h2>
            <div className="relative">
              <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-sidebar-foreground/80" />
              <input
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder="Search chats"
                aria-label="Search chats"
                className="h-9 w-full rounded-lg border border-sidebar-foreground/30 bg-sidebar-foreground/10 pl-9 pr-2 text-sm text-sidebar-foreground outline-none transition-colors placeholder:text-sidebar-foreground/80 hover:bg-sidebar-foreground/15 focus:bg-sidebar-foreground/15 focus:ring-1 focus:ring-sidebar-ring/60"
              />
            </div>
            <p role="note" className="mt-2.5 flex gap-2 px-3 text-xs text-sidebar-foreground/85">
              <TriangleAlert className="mt-px h-3.5 w-3.5 shrink-0 text-amber-300" />
              <span>Kept only in this browser: the {MAX_CONVERSATIONS} most recent, deleted when you sign out.</span>
            </p>
            {groups.length === 0 && (
              <p className="px-3 py-4 text-sm text-sidebar-foreground/90">
                {search.trim() ? "No chat matches your search." : "Your chats will appear here."}
              </p>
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
    </>
  );
}
