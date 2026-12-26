import { useState } from "react";
import { Check, ChevronDown, Cpu } from "lucide-react";

import { Command, CommandEmpty, CommandGroup, CommandInput, CommandItem, CommandList } from "@/components/ui/command";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { cn } from "@/lib/utils";

// Keep the list clear of the app header.
const HEADER_HEIGHT = 56;

/** The client an LLM endpoint runs (`implementation`), shown by its logo. */
export type LlmVendor = "vllm" | "ollama";

const VENDORS: Record<LlmVendor, { name: string; src: string; className?: string }> = {
  vllm: { name: "vLLM", src: `${import.meta.env.BASE_URL}providers/vllm.png` },
  // A black mark: inverted on a dark background.
  ollama: { name: "Ollama", src: `${import.meta.env.BASE_URL}providers/ollama.svg`, className: "dark:invert" },
};

/** The vendor's logo, or a chip icon when it isn't known (endpoints are admin-only). */
export function LlmVendorLogo({ vendor, className }: { vendor: LlmVendor | null | undefined; className?: string }) {
  const known = vendor ? VENDORS[vendor] : undefined;
  if (!known) return <Cpu className={cn("h-3.5 w-3.5 shrink-0 text-primary", className)} />;
  return (
    <img
      src={known.src}
      alt={known.name}
      title={known.name}
      className={cn("h-5 w-5 shrink-0 object-contain", known.className, className)}
    />
  );
}

/** An endpoint and its model, the endpoint cut first: it is often named after its model, then shown once. */
export function LlmName({ endpoint, model }: { endpoint: string | null; model: string | null }) {
  return (
    <>
      {endpoint && endpoint !== model && (
        <span className={cn("truncate text-muted-foreground", model && "max-w-[7rem] shrink-0")}>{endpoint}</span>
      )}
      {endpoint && model && endpoint !== model && <span className="shrink-0 text-muted-foreground/50">·</span>}
      {model && <span className="min-w-0 truncate font-mono text-[11px] font-medium">{model}</span>}
    </>
  );
}

function filterByName(_value: string, search: string, keywords?: string[]): number {
  return (keywords ?? []).join(" ").toLowerCase().includes(search.trim().toLowerCase()) ? 1 : 0;
}

/**
 * The answering model: a pill naming the endpoint and its model, opening a
 * searchable list of the models that endpoint serves. Picking one keeps the
 * endpoint (its URL and key) and swaps only the model name.
 */
export function ModelMenu({
  endpoint,
  models,
  defaultModel,
  value,
  onChange,
  detail,
  vendor,
  taken,
  hideEndpoint = false,
  "aria-label": ariaLabel = "Answering model",
}: {
  endpoint: string;
  vendor?: LlmVendor | null;
  /** Every model the endpoint serves, `defaultModel` included. */
  models: string[];
  /** The endpoint's own model, answered with unless another is picked. */
  defaultModel: string;
  value: string;
  onChange: (model: string) => void;
  detail: string;
  /** The model on the other side of a comparison: listed, but can't be picked here too. */
  taken?: string | null;
  /** Leave the endpoint out of the pill, when the one beside it already names it. */
  hideEndpoint?: boolean;
  "aria-label"?: string;
}) {
  const [open, setOpen] = useState(false);
  const sorted = [defaultModel, ...models.filter((m) => m !== defaultModel).sort((a, b) => a.localeCompare(b))];

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <button
          type="button"
          role="combobox"
          aria-expanded={open}
          aria-label={ariaLabel}
          title={`${detail}: ${endpoint}${vendor ? ` (${VENDORS[vendor].name})` : ""} · ${value}`}
          className="flex h-8 min-w-0 max-w-[18rem] items-center gap-1.5 rounded-full border bg-background px-2.5 text-xs text-foreground shadow-sm outline-none transition-colors hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring/40 data-[state=open]:bg-muted"
        >
          <LlmVendorLogo vendor={vendor} />
          {/* Named after its own model, the endpoint would read as a second model beside another pick. */}
          <LlmName endpoint={hideEndpoint || endpoint === defaultModel ? null : endpoint} model={value} />
          <ChevronDown className="h-3.5 w-3.5 shrink-0 opacity-60" />
        </button>
      </PopoverTrigger>
      <PopoverContent
        side="top"
        align="start"
        collisionPadding={{ top: HEADER_HEIGHT }}
        className="w-80 overflow-hidden rounded-xl p-0"
      >
        <Command defaultValue={value} filter={filterByName} className="[&_[data-slot=command-input-wrapper]]:h-11">
          <CommandInput placeholder="Search models" />
          <CommandList className="max-h-[min(320px,calc(var(--radix-popover-content-available-height,320px)-44px))] p-1">
            <CommandEmpty className="py-5 text-center text-sm text-muted-foreground">No model found.</CommandEmpty>
            <CommandGroup heading={`Models on ${endpoint}`} className="p-0 [&_[cmdk-group-heading]]:px-2.5">
              {sorted.map((model) => (
                <CommandItem
                  key={model}
                  value={model}
                  keywords={[model]}
                  disabled={model === taken}
                  onSelect={() => {
                    if (model !== value) onChange(model);
                    setOpen(false);
                  }}
                  className="items-start rounded-lg px-2.5 py-2"
                >
                  <span className="min-w-0 break-all font-mono text-xs leading-5">
                    {model}
                    {model === defaultModel && <span className="ml-1.5 font-sans text-muted-foreground">(default)</span>}
                    {model === taken && <span className="ml-1.5 font-sans text-muted-foreground">(already compared)</span>}
                  </span>
                  <Check className={cn("ml-auto mt-0.5 shrink-0", model === value ? "opacity-100" : "opacity-0")} />
                </CommandItem>
              ))}
            </CommandGroup>
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  );
}
