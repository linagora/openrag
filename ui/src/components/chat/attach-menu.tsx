import { useMemo, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Check, FileText, Loader2, Paperclip, X } from "lucide-react";

import { Command, CommandEmpty, CommandGroup, CommandInput, CommandItem, CommandList } from "@/components/ui/command";
import { Popover, PopoverAnchor, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { listPartitionFiles } from "@/lib/api/partitions";
import { ApiError } from "@/lib/api/client";
import { listWorkspaceFiles } from "@/lib/api/workspaces";
import type { ChatAttachment } from "@/lib/chat-history";
import { cn } from "@/lib/utils";

// Keep the list clear of the app header.
const HEADER_HEIGHT = 56;

// Rows rendered at most: a partition can hold thousands of files, the search narrows them.
const MAX_ROWS = 200;

const keyOf = (a: Pick<ChatAttachment, "partition" | "fileId">) => JSON.stringify([a.partition, a.fileId]);

/**
 * Pick the documents a question is limited to. A file id is unique only within
 * its partition, so one question takes files from one partition only.
 */
export function AttachMenu({
  open,
  onOpenChange,
  anchor,
  mention,
  partitions,
  workspace,
  value,
  onChange,
  onWorkspaceGone,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** The message box: the list opens above it, the message stays in sight. */
  anchor: HTMLElement | null;
  /** Opened by an "@" in the message: one document is picked, then the message goes on. */
  mention: {
    /** A document was picked, or the "@" erased: take it out of the message. */
    consume: () => void;
    /** Closed from the keyboard, or by a pick: back to the message. */
    focusMessage: () => void;
  } | null;
  /** The partitions the chat can search. */
  partitions: string[];
  /** The chat's workspace, by id and generation: only its files are offered. */
  workspace: { partition: string; workspaceId: string; createdAt: string | null } | null;
  /** The workspace was deleted, or replaced under the same id. */
  onWorkspaceGone?: () => void;
  value: ChatAttachment[];
  onChange: (attachments: ChatAttachment[]) => void;
}) {
  const [search, setSearch] = useState("");
  const clickedOutside = useRef(false);
  const anchorRef = useMemo(() => ({ current: anchor! }), [anchor]);
  const sources = workspace ? [workspace.partition] : partitions;
  const queryClient = useQueryClient();
  const queryKey = ["chat-v2", "attachable-files", sources, workspace];
  const filesQuery = useQuery({
    queryKey,
    enabled: open && sources.length > 0,
    staleTime: 60_000,
    // Downloads stop when the picker closes or the scope changes.
    queryFn: async ({ signal }): Promise<{ files: ChatAttachment[]; failed: string[] }> => {
      if (workspace) {
        // Every member, named from the partition's list.
        const { partition: p, workspaceId, createdAt } = workspace;
        let members: string[];
        try {
          // The generation too: a workspace created again under this id is another one.
          members = (await listWorkspaceFiles(p, workspaceId, createdAt, signal)).file_ids;
        } catch (error) {
          if (error instanceof ApiError && (error.status === 404 || error.status === 409)) onWorkspaceGone?.();
          throw error;
        }
        const names = new Map<string, string>();
        try {
          for (const f of (await listPartitionFiles(p, { signal })).files) names.set(f.file_id, f.filename || f.file_id);
        } catch {
          // The ids stand for the names, unless the picker closed.
          signal.throwIfAborted();
        }
        return { files: members.map((id) => ({ partition: p, fileId: id, filename: names.get(id) ?? id })), failed: [] };
      }
      // Whole lists, as the workspace tab loads them: the search reaches every file.
      const results = await Promise.allSettled(sources.map((p) => listPartitionFiles(p, { signal })));
      signal.throwIfAborted();
      const failed = sources.filter((_, index) => results[index].status === "rejected");
      if (failed.length && failed.length === sources.length) throw new Error("No document list could be loaded.");
      const files = results.flatMap((result, index): ChatAttachment[] =>
        result.status === "fulfilled"
          ? result.value.files.map((f) => ({ partition: sources[index], fileId: f.file_id, filename: f.filename || f.file_id }))
          : [],
      );
      return { files, failed };
    },
  });

  const { groups, matches } = useMemo(() => {
    const q = search.trim().toLowerCase();
    const found = (filesQuery.data?.files ?? []).filter(
      (f) => !q || f.filename.toLowerCase().includes(q) || f.partition.toLowerCase().includes(q),
    );
    const shown = [...found]
      .sort((a, b) => a.partition.localeCompare(b.partition) || a.filename.localeCompare(b.filename))
      .slice(0, MAX_ROWS);
    const byPartition = new Map<string, ChatAttachment[]>();
    for (const file of shown) byPartition.set(file.partition, [...(byPartition.get(file.partition) ?? []), file]);
    return {
      groups: [...byPartition.entries()].map(([partition, files]) => ({ partition, files })),
      matches: found.length,
    };
  }, [filesQuery.data, search]);

  const picked = new Set(value.map(keyOf));
  const partition = value[0]?.partition ?? null;
  const changeOpen = (next: boolean) => {
    onOpenChange(next);
    if (next) return;
    setSearch("");
    // A list still loading isn't wanted any more.
    void queryClient.cancelQueries({ queryKey });
  };
  const endMention = () => {
    mention?.consume();
    changeOpen(false);
  };
  const select = (file: ChatAttachment) => {
    const isPicked = picked.has(keyOf(file));
    if (mention) {
      if (!isPicked) onChange([...value, file]);
      endMention();
    } else onChange(isPicked ? value.filter((a) => keyOf(a) !== keyOf(file)) : [...value, file]);
  };

  return (
    <Popover open={open} onOpenChange={changeOpen}>
      {anchor && <PopoverAnchor virtualRef={anchorRef} />}
      <Tooltip>
        <TooltipTrigger asChild>
          <PopoverTrigger asChild>
            <button
              type="button"
              aria-label="Ask about documents"
              className="relative flex h-8 w-8 items-center justify-center rounded-full text-muted-foreground transition-colors hover:bg-muted hover:text-foreground data-[state=open]:bg-muted data-[state=open]:text-foreground"
            >
              <Paperclip className="h-4 w-4" />
            </button>
          </PopoverTrigger>
        </TooltipTrigger>
        <TooltipContent>Ask about specific documents (or type @)</TooltipContent>
      </Tooltip>
      <PopoverContent
        side="top"
        align="start"
        collisionPadding={{ top: HEADER_HEIGHT }}
        className="w-96 overflow-hidden rounded-xl p-0"
        onInteractOutside={() => {
          clickedOutside.current = true;
        }}
        onCloseAutoFocus={(event) => {
          const clicked = clickedOutside.current;
          clickedOutside.current = false;
          if (!mention || clicked) return;
          event.preventDefault();
          mention.focusMessage();
        }}
      >
        <Command shouldFilter={false} className="[&_[data-slot=command-input-wrapper]]:h-11">
          <CommandInput
            placeholder="Search documents"
            value={search}
            onValueChange={setSearch}
            onKeyDown={(event) => {
              // The search follows the "@": erasing past its start erases it.
              if (!mention || event.key !== "Backspace" || search) return;
              event.preventDefault();
              endMention();
            }}
          />
          <CommandList className="max-h-[min(360px,calc(var(--radix-popover-content-available-height,360px)-80px))] p-1">
            {filesQuery.isLoading ? (
              <div className="flex items-center justify-center gap-2 py-6 text-sm text-muted-foreground">
                <Loader2 className="h-4 w-4 animate-spin" /> Loading documents
              </div>
            ) : filesQuery.isError ? (
              <div className="flex flex-col items-center gap-2 py-5 text-sm text-muted-foreground">
                Could not load the documents.
                <button
                  type="button"
                  onClick={() => void filesQuery.refetch()}
                  className="rounded-md border px-2.5 py-1 text-xs text-foreground transition-colors hover:bg-muted"
                >
                  Retry
                </button>
              </div>
            ) : (
              <CommandEmpty className="py-5 text-center text-sm text-muted-foreground">No document found.</CommandEmpty>
            )}
            {groups.map((group) => (
              <CommandGroup
                key={group.partition}
                heading={sources.length > 1 ? group.partition : undefined}
                className="p-0 [&_[cmdk-group-heading]]:px-2.5"
              >
                {group.files.map((file) => {
                  const otherPartition = partition !== null && file.partition !== partition;
                  return (
                    <CommandItem
                      key={keyOf(file)}
                      value={keyOf(file)}
                      disabled={otherPartition}
                      onSelect={() => select(file)}
                      className="rounded-lg px-2.5 py-2"
                    >
                      <FileText className="shrink-0 text-muted-foreground" />
                      <span className="min-w-0 truncate" title={file.filename}>
                        {file.filename}
                      </span>
                      <Check className={cn("ml-auto shrink-0", picked.has(keyOf(file)) ? "opacity-100" : "opacity-0")} />
                    </CommandItem>
                  );
                })}
              </CommandGroup>
            ))}
          </CommandList>
        </Command>
        {matches > MAX_ROWS && (
          <p className="border-t px-3 py-2 text-[11px] text-muted-foreground">
            Showing {MAX_ROWS} of {matches} documents: type to narrow the list.
          </p>
        )}
        {filesQuery.data?.failed.length ? (
          <p className="flex items-center gap-2 border-t px-3 py-2 text-[11px] text-amber-700">
            <span className="min-w-0 flex-1">Not loaded: {filesQuery.data.failed.join(", ")}.</span>
            <button type="button" onClick={() => void filesQuery.refetch()} className="shrink-0 underline">
              Retry
            </button>
          </p>
        ) : null}
        {partition && sources.length > 1 && (
          <p className="border-t px-3 py-2 text-[11px] text-muted-foreground">
            One question takes documents from one partition: {partition}.
          </p>
        )}
      </PopoverContent>
    </Popover>
  );
}

/** The attached documents, each removable. */
export function AttachmentChips({
  attachments,
  onRemove,
  className,
}: {
  attachments: ChatAttachment[];
  onRemove?: (attachment: ChatAttachment) => void;
  className?: string;
}) {
  if (!attachments.length) return null;
  return (
    <div className={cn("flex flex-wrap gap-1.5", className)}>
      {attachments.map((a) => (
        <span
          key={keyOf(a)}
          title={`${a.filename} (${a.partition})`}
          className="flex max-w-[260px] items-center gap-1.5 rounded-full border bg-card py-1 pl-2 pr-2.5 text-xs"
        >
          <FileText className="h-3.5 w-3.5 shrink-0 text-primary" />
          <span className="truncate">{a.filename}</span>
          {onRemove && (
            <button
              type="button"
              aria-label={`Remove ${a.filename}`}
              onClick={() => onRemove(a)}
              className="-mr-1 rounded-full p-0.5 text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
            >
              <X className="h-3 w-3" />
            </button>
          )}
        </span>
      ))}
    </div>
  );
}
