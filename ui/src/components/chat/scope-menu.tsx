import { useMemo, useState, type ReactNode } from "react";
import { Check, ChevronDown } from "lucide-react";

import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
  CommandSeparator,
} from "@/components/ui/command";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { cn } from "@/lib/utils";

export interface ScopeOption {
  value: string;
  label: string;
}

// Keep the list clear of the app header.
const HEADER_HEIGHT = 56;

/** Match on the label only: option values carry prefixes ("openrag-", JSON) that would match everything. */
function filterByLabel(_value: string, search: string, keywords?: string[]): number {
  return (keywords ?? []).join(" ").toLowerCase().includes(search.trim().toLowerCase()) ? 1 : 0;
}

/**
 * The chat's scope picker: a ghost trigger opening a searchable list, with one
 * option pinned on top ("All partitions", "All documents") and the others
 * sorted below it under a heading.
 */
export function ScopeMenu({
  icon,
  value,
  triggerLabel,
  pinned,
  options,
  heading,
  searchPlaceholder,
  emptyText,
  onChange,
  disabled,
  loading = false,
  onOpenChange,
  className,
  "aria-label": ariaLabel,
}: {
  icon: ReactNode;
  value: string;
  triggerLabel: string;
  pinned: ScopeOption | null;
  options: ScopeOption[];
  heading: string;
  searchPlaceholder: string;
  emptyText: string;
  onChange: (value: string) => void;
  disabled?: boolean;
  /** The options are still loading: said in place of "none found". */
  loading?: boolean;
  onOpenChange?: (open: boolean) => void;
  className?: string;
  "aria-label": string;
}) {
  const [open, setOpen] = useState(false);
  const sorted = useMemo(
    () => [...options].sort((a, b) => a.label.localeCompare(b.label, undefined, { sensitivity: "base" })),
    [options],
  );

  const choose = (next: string) => {
    if (next !== value) onChange(next);
    setOpen(false);
  };

  const item = (option: ScopeOption) => (
    <CommandItem
      key={option.value}
      value={option.value}
      keywords={[option.label]}
      onSelect={() => choose(option.value)}
      className="rounded-lg px-2.5 py-2"
    >
      <span className="truncate">{option.label}</span>
      <Check className={cn("ml-auto", option.value === value ? "opacity-100" : "opacity-0")} />
    </CommandItem>
  );

  return (
    <Popover
      open={open}
      onOpenChange={(next) => {
        setOpen(next);
        onOpenChange?.(next);
      }}
    >
      <PopoverTrigger asChild>
        <button
          type="button"
          role="combobox"
          aria-expanded={open}
          aria-label={ariaLabel}
          disabled={disabled}
          className={cn(
            "flex h-9 min-w-0 items-center gap-2 rounded-lg px-2.5 text-muted-foreground outline-none transition-colors hover:bg-muted hover:text-foreground focus-visible:bg-muted disabled:pointer-events-none disabled:opacity-50 data-[state=open]:bg-muted data-[state=open]:text-foreground",
            className,
          )}
        >
          {icon}
          <span className="truncate">{triggerLabel}</span>
          <ChevronDown className="h-4 w-4 shrink-0 opacity-60" />
        </button>
      </PopoverTrigger>
      <PopoverContent align="start" collisionPadding={{ top: HEADER_HEIGHT }} className="w-72 overflow-hidden rounded-xl p-0">
        <Command defaultValue={value} filter={filterByLabel} className="[&_[data-slot=command-input-wrapper]]:h-11">
          <CommandInput placeholder={searchPlaceholder} />
          <CommandList className="max-h-[min(340px,calc(var(--radix-popover-content-available-height,340px)-44px))] p-1">
            <CommandEmpty className="py-5 text-center text-sm text-muted-foreground">
              {loading ? "Loading…" : emptyText}
            </CommandEmpty>
            {pinned && <CommandGroup className="p-0">{item(pinned)}</CommandGroup>}
            {pinned && sorted.length > 0 && <CommandSeparator className="mx-1 my-1" />}
            {sorted.length > 0 && (
              <CommandGroup heading={heading} className="p-0 [&_[cmdk-group-heading]]:px-2.5">
                {sorted.map(item)}
              </CommandGroup>
            )}
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  );
}
