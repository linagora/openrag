import type { ReactNode, Ref } from "react";
import { Link, useLocation } from "react-router-dom";
import {
  LayoutDashboard,
  Database,
  FileText,
  Clock,
  Cpu,
  Settings,
  MessageSquareText,
  Users,
  Activity,
  UserCog,
  Plug,
} from "lucide-react";
import {
  Sidebar,
  SidebarContent,
  SidebarGroup,
  SidebarGroupContent,
  SidebarMenu,
  SidebarMenuItem,
  SidebarHeader,
  SidebarFooter,
} from "@/components/ui/sidebar";
import { UpcomingTag } from "@/components/shared/upcoming-tag";
import { Badge } from "@/components/ui/badge";
import { APP_NAME } from "@/lib/brand";
import { useActiveJobsCount } from "@/lib/jobs-queries";
import { usePermissions, type Permissions } from "@/lib/permissions";
import { ReleaseNotes } from "./release-notes";
import { sidebarItemClassName, sidebarItemInactiveClassName } from "./sidebar-item";

interface NavItem {
  title: string;
  href: string;
  icon: React.ComponentType<{ className?: string }>;
  // Visible to everyone if absent; otherwise only when the capability passes.
  requires?: (p: Permissions) => boolean;
}

// Management nav. Partition members see the resource pages (server-scoped to
// their memberships); platform-admin-only sections are gated by capability.
const navItems: NavItem[] = [
  { title: "Overview", href: "/", icon: LayoutDashboard },
  { title: "Partitions", href: "/partitions", icon: Database },
  { title: "Documents", href: "/documents", icon: FileText },
  { title: "Jobs", href: "/jobs", icon: Clock },
  { title: "Models", href: "/models", icon: Cpu, requires: (p) => p.canManageModels },
  { title: "Presets", href: "/presets", icon: Settings, requires: (p) => p.canManagePresets },
  { title: "Prompts", href: "/prompts", icon: MessageSquareText, requires: (p) => p.canManagePrompts },
  { title: "Users", href: "/users", icon: Users, requires: (p) => p.canManageUsers },
  { title: "System", href: "/system", icon: Activity, requires: (p) => p.canViewSystem },
];

const settingsItem: NavItem = { title: "Settings", href: "/settings", icon: UserCog };

export function AppSidebar({
  topRef,
  historyRef,
  resizeHandle,
}: {
  /** Where the chat renders "New chat", above the navigation. */
  topRef?: Ref<HTMLDivElement>;
  /** Where the chat renders the past chats, below the navigation. */
  historyRef?: Ref<HTMLDivElement>;
  /** The handle on its right edge. */
  resizeHandle?: ReactNode;
}) {
  const location = useLocation();
  const perms = usePermissions();
  const activeJobs = useActiveJobsCount();
  const visibleItems = navItems.filter((item) => !item.requires || item.requires(perms));

  const isActive = (href: string) => {
    if (href === "/") return location.pathname === "/";
    return location.pathname.startsWith(href);
  };

  const renderItem = (item: NavItem) => {
    const active = isActive(item.href);
    // The badge and the active dot share the right edge, so only one shows.
    const isJobsItem = item.href === "/jobs";
    const badgeCount = isJobsItem ? activeJobs : 0;
    const hasActiveJobs = typeof badgeCount === "number" && badgeCount > 0;
    const jobsCountUnavailable = isJobsItem && badgeCount === null;
    return (
      <SidebarMenuItem key={item.href}>
        <Link
          to={item.href}
          title={item.title}
          // Collapsed, the label is display:none and drops out of the
          // accessible name, so the count is spelled out on the link itself.
          aria-label={
            hasActiveJobs
              ? `${item.title}, ${badgeCount} active job${badgeCount === 1 ? "" : "s"}`
              : jobsCountUnavailable
                ? "Jobs, active job count unavailable"
                : undefined
          }
          className={`${sidebarItemClassName} ${
            hasActiveJobs || jobsCountUnavailable
              ? "pr-11 group-data-[collapsible=icon]:pr-0"
              : ""
          } ${
            active
              ? "bg-sidebar-accent text-sidebar-accent-foreground shadow-sm"
              : sidebarItemInactiveClassName
          }`}
        >
          <item.icon className="h-4.5 w-4.5 shrink-0" />
          <span className="truncate group-data-[collapsible=icon]:hidden">{item.title}</span>
          {(hasActiveJobs || jobsCountUnavailable) && (
            <Badge
              variant={jobsCountUnavailable ? "outline" : "destructive"}
              aria-hidden="true"
              data-slot="jobs-badge"
              title={jobsCountUnavailable ? "Active job count unavailable" : undefined}
              className="pointer-events-none absolute right-2 top-1/2 h-5 min-w-5 -translate-y-1/2 px-1.5 text-[10px] leading-none font-bold tabular-nums group-data-[collapsible=icon]:right-0 group-data-[collapsible=icon]:top-0 group-data-[collapsible=icon]:h-4 group-data-[collapsible=icon]:min-w-4 group-data-[collapsible=icon]:translate-y-0 group-data-[collapsible=icon]:px-1 group-data-[collapsible=icon]:text-[9px]"
            >
              {jobsCountUnavailable
                ? "!"
                : typeof badgeCount === "number" && badgeCount > 99
                  ? "99+"
                  : badgeCount}
            </Badge>
          )}
          {active && !hasActiveJobs && !jobsCountUnavailable && (
            <span className="absolute right-3 h-1.5 w-1.5 rounded-full bg-sidebar-primary shrink-0 group-data-[collapsible=icon]:hidden" />
          )}
        </Link>
      </SidebarMenuItem>
    );
  };

  return (
    <Sidebar collapsible="icon">
      <SidebarHeader className="px-5 py-5 border-b border-sidebar-border group-data-[collapsible=icon]:px-2 group-data-[collapsible=icon]:py-3">
        <Link to="/" className="flex flex-col items-center gap-1.5 group-data-[collapsible=icon]:items-center">
          <img
            src={`${import.meta.env.BASE_URL}openrag-title-white.svg`}
            alt={APP_NAME}
            className="h-7 w-auto object-contain group-data-[collapsible=icon]:h-7 group-data-[collapsible=icon]:w-7 group-data-[collapsible=icon]:object-cover group-data-[collapsible=icon]:object-left"
          />
          <span className="text-[0.6rem] font-semibold uppercase tracking-[0.18em] text-center text-sidebar-foreground/60 group-data-[collapsible=icon]:hidden">
            {perms.isAdmin ? "Admin Console" : "Console"}
          </span>
        </Link>
      </SidebarHeader>
      {/* The height of "New chat" and "Search chats": the navigation doesn't move when the chat loads. */}
      <div ref={topRef} className="min-h-22 shrink-0" />
      <SidebarContent className="px-3 py-3 overflow-x-hidden group-data-[collapsible=icon]:px-1.5">
        <SidebarGroup>
          <SidebarGroupContent>
            <SidebarMenu>
              <SidebarMenuItem>
                <button
                  type="button"
                  disabled
                  title="Plug-ins (upcoming)"
                  className={`${sidebarItemClassName} w-full cursor-not-allowed text-sidebar-foreground/70`}
                >
                  <Plug className="h-4.5 w-4.5 shrink-0 rotate-45" />
                  <span className="truncate group-data-[collapsible=icon]:hidden">Plug-ins</span>
                  <UpcomingTag className="ml-auto bg-sidebar-foreground/15 text-sidebar-foreground group-data-[collapsible=icon]:hidden" />
                </button>
              </SidebarMenuItem>
              {visibleItems.map(renderItem)}
            </SidebarMenu>
          </SidebarGroupContent>
        </SidebarGroup>
        <div ref={historyRef} />
      </SidebarContent>
      {perms.isAdmin && (
        <div
          data-slot="sidebar-release-notes"
          className="shrink-0 px-3 pb-3 group-data-[collapsible=icon]:hidden"
        >
          <ReleaseNotes />
        </div>
      )}
      <SidebarFooter className="px-3 py-3 border-t border-sidebar-border group-data-[collapsible=icon]:px-1.5">
        <SidebarMenu>{renderItem(settingsItem)}</SidebarMenu>
      </SidebarFooter>
      {resizeHandle}
    </Sidebar>
  );
}
