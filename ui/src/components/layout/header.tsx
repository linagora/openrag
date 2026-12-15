import { useAuth } from "@/lib/auth";
import { apiUrl, request, TOKEN_KEY } from "@/lib/api/client";
import { useNavigate } from "react-router-dom";
import { LogOut, MessageSquare, MessagesSquare } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { NewBadge } from "@/components/shared/new-badge";
import { SidebarTrigger } from "@/components/ui/sidebar";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { toast } from "sonner";

const CHAT_HANDOFF_TIMEOUT_MS = 3000;

// Waits for a Chat session request, but never longer than CHAT_HANDOFF_TIMEOUT_MS.
async function settleChatSessionRequest(pending: Promise<unknown>): Promise<"ready" | "failed" | "timeout"> {
  let timer: number | undefined;
  try {
    return await Promise.race([
      pending.then(
        () => "ready" as const,
        () => "failed" as const,
      ),
      new Promise<"timeout">((resolve) => {
        timer = window.setTimeout(() => resolve("timeout"), CHAT_HANDOFF_TIMEOUT_MS);
      }),
    ]);
  } finally {
    window.clearTimeout(timer);
  }
}

export function Header() {
  const { user, logout } = useAuth();
  const navigate = useNavigate();
  const chatHref = apiUrl("/chainlit/");

  const handleOpenChat = async () => {
    const chatWindow = window.open("about:blank", "_blank");
    if (chatWindow) {
      chatWindow.opener = null;
    }

    const result = await settleChatSessionRequest(request("/auth/chainlit-session", { method: "POST" }));
    if (result !== "ready") {
      // Keep the previous fallback behavior: if the handoff cannot be prepared,
      // still let Chainlit handle its own login flow.
      toast.error("Could not prepare Chat session. Opening Chat login instead.");
    }

    if (chatWindow) {
      chatWindow.location.href = chatHref;
    } else {
      window.location.assign(chatHref);
    }
  };

  const handleLogout = async () => {
    if (localStorage.getItem(TOKEN_KEY) !== null) {
      // Clear the Chat cookies before logging out locally, not alongside it:
      // logout() swaps this page for the login screen, and closing the tab from
      // there would abort a cleanup still in flight. A failed cleanup still ends
      // in a local logout; a stalled one does once the timeout expires.
      await settleChatSessionRequest(request("/auth/chainlit-session", { method: "DELETE" }));
    }

    const wasOidcSession = logout();
    if (wasOidcSession) {
      // Full-page navigation to the backend's RP-initiated logout: it revokes
      // the server session, clears the cookie, and redirects on to the IdP.
      window.location.assign("/auth/logout");
    } else {
      navigate("/login");
    }
  };

  return (
    <header className="flex h-14 items-center gap-4 border-b bg-card px-4 shadow-sm">
      <SidebarTrigger className="text-muted-foreground hover:text-foreground" />
      <div className="h-5 w-px bg-border" />
      <div className="flex-1" />
      {user && (
        // Narrow screens: icons only, so Log out stays in view.
        <div className="flex min-w-0 items-center gap-2 sm:gap-5">
          <Button variant="outline" size="sm" onClick={() => navigate("/chat")} aria-label="Open Chat v2 (Beta)">
            <MessagesSquare className="h-4 w-4" />
            <span className="hidden sm:inline">Chat v2</span>
            <span className="hidden rounded bg-primary/10 px-1 py-px text-[10px] font-semibold uppercase text-primary sm:inline">
              Beta
            </span>
            <span className="hidden sm:inline-flex">
              <NewBadge feature="header.chat_v2" />
            </span>
          </Button>
          {user.chainlit_enabled === true && (
            <TooltipProvider>
              <Tooltip>
                <TooltipTrigger asChild>
                  <Button variant="outline" size="sm" onClick={handleOpenChat} aria-label="Open Chat in a new tab">
                    <MessageSquare className="h-4 w-4" />
                    <span className="hidden sm:inline">Chat</span>
                  </Button>
                </TooltipTrigger>
                <TooltipContent>Open Chat in a new tab</TooltipContent>
              </Tooltip>
            </TooltipProvider>
          )}
          <div className="flex items-center gap-3">
            <span className="hidden text-sm text-muted-foreground sm:inline">
              {user.display_name || user.email || `User #${user.id}`}
            </span>
            <Badge className="bg-primary/10 text-primary border-primary/20 hover:bg-primary/15">
              {user.is_admin ? "Admin" : "User"}
            </Badge>
            <Button
              variant="ghost"
              size="icon"
              onClick={handleLogout}
              className="text-muted-foreground hover:text-destructive"
              aria-label="Log out"
            >
              <LogOut className="h-4 w-4" />
            </Button>
          </div>
        </div>
      )}
    </header>
  );
}
