import { cn } from "@/lib/utils";

/** Marks an entry shown ahead of its feature: it does nothing yet. */
export function UpcomingTag({ className }: { className?: string }) {
  return (
    <span className={cn("shrink-0 rounded bg-muted px-1 py-px text-[10px] font-semibold uppercase text-muted-foreground", className)}>
      Upcoming
    </span>
  );
}
