import { HardDrive, Plug, Plus } from "lucide-react";

import { UpcomingTag } from "@/components/shared/upcoming-tag";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";

const CONNECTIONS = [
  { label: "MCP server", icon: Plug },
  { label: "Drive", icon: HardDrive },
];

/** What the chat will connect to. Nothing can be picked yet: left out on a phone, short of room. */
export function ConnectMenu() {
  return (
    <DropdownMenu>
      <Tooltip>
        <TooltipTrigger asChild>
          <DropdownMenuTrigger asChild>
            <button
              type="button"
              aria-label="Connect"
              className="hidden h-8 w-8 items-center justify-center rounded-full text-muted-foreground transition-colors hover:bg-muted hover:text-foreground data-[state=open]:bg-muted data-[state=open]:text-foreground sm:flex"
            >
              <Plus className="h-[18px] w-[18px]" />
            </button>
          </DropdownMenuTrigger>
        </TooltipTrigger>
        <TooltipContent>Connect a tool or a source</TooltipContent>
      </Tooltip>
      <DropdownMenuContent side="top" align="start" className="w-60 rounded-xl">
        <DropdownMenuLabel className="text-xs text-muted-foreground">Connect to</DropdownMenuLabel>
        {CONNECTIONS.map(({ label, icon: Icon }) => (
          <DropdownMenuItem key={label} disabled className="rounded-lg data-[disabled]:opacity-75">
            <Icon />
            {label}
            <UpcomingTag className="ml-auto" />
          </DropdownMenuItem>
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
