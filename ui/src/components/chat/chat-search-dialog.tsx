import { useMemo, useRef, useState, type RefObject } from "react";
import { MessageSquare } from "lucide-react";

import { Command, CommandEmpty, CommandGroup, CommandInput, CommandItem, CommandList } from "@/components/ui/command";
import { Dialog, DialogContent, DialogDescription, DialogTitle } from "@/components/ui/dialog";
import { groupByDate, searchConversations, type Conversation } from "@/lib/chat-history";

/** Search the past chats, titles and messages: the recent ones until something is typed. */
export function ChatSearchDialog({
  open,
  onOpenChange,
  conversations,
  onPick,
  opener,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  conversations: Conversation[];
  onPick: (id: string) => void;
  /** The button that opens it: it gets the focus back, unless a chat was picked. */
  opener: RefObject<HTMLButtonElement | null>;
}) {
  const picked = useRef(false);
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        showCloseButton={false}
        className="gap-0 overflow-hidden rounded-xl p-0 sm:max-w-2xl"
        onCloseAutoFocus={(event) => {
          event.preventDefault();
          if (!picked.current) opener.current?.focus();
          picked.current = false;
        }}
      >
        <DialogTitle className="sr-only">Search chats</DialogTitle>
        <DialogDescription className="sr-only">Search the titles and messages of your chats.</DialogDescription>
        <SearchList
          conversations={conversations}
          onPick={(id) => {
            picked.current = true;
            onOpenChange(false);
            onPick(id);
          }}
        />
      </DialogContent>
    </Dialog>
  );
}

/** Mounted while the dialog is open only, so each search starts empty. */
function SearchList({ conversations, onPick }: { conversations: Conversation[]; onPick: (id: string) => void }) {
  const [search, setSearch] = useState("");
  const searching = search.trim() !== "";
  const matches = useMemo(() => searchConversations(conversations, search), [conversations, search]);
  const recent = useMemo(() => groupByDate(conversations), [conversations]);

  const item = (conversation: Conversation, excerpt?: React.ReactNode) => (
    <CommandItem
      key={conversation.id}
      value={conversation.id}
      onSelect={() => onPick(conversation.id)}
      className="gap-3 rounded-lg px-3 py-2"
    >
      <MessageSquare />
      <span className="min-w-0 flex-1">
        <span className="block truncate">{conversation.title}</span>
        {excerpt && <span className="block truncate text-xs text-muted-foreground">{excerpt}</span>}
      </span>
    </CommandItem>
  );

  return (
    <Command shouldFilter={false} className="[&_[data-slot=command-input-wrapper]]:h-12">
      <CommandInput placeholder="Search chats" aria-label="Search chats" value={search} onValueChange={setSearch} />
      <CommandList className="h-[min(420px,60svh)] max-h-none p-1">
        <CommandEmpty className="py-10 text-center text-sm text-muted-foreground">
          {searching ? "No chat matches your search." : "Your chats will appear here."}
        </CommandEmpty>
        {searching
          ? matches.length > 0 && (
              <CommandGroup>
                {matches.map(({ conversation, excerpt }) =>
                  item(
                    conversation,
                    excerpt && (
                      <>
                        {excerpt.before}
                        <mark className="bg-transparent font-semibold text-foreground">{excerpt.match}</mark>
                        {excerpt.after}
                      </>
                    ),
                  ),
                )}
              </CommandGroup>
            )
          : recent.map((group) => (
              <CommandGroup key={group.label} heading={group.label} className="[&_[cmdk-group-heading]]:px-3">
                {group.items.map((conversation) => item(conversation))}
              </CommandGroup>
            ))}
      </CommandList>
    </Command>
  );
}
