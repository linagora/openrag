import { Component, lazy, Suspense, useState, type ReactNode } from "react";
import { Outlet, useLocation } from "react-router-dom";
import { SidebarProvider, SidebarInset } from "@/components/ui/sidebar";
import { AppSidebar } from "./sidebar";
import { Header } from "./header";
import { SuperAdminModeIndicator } from "./super-admin-mode-indicator";

const ChatPage = lazy(() => import("@/pages/app/chat"));

/** The chat is mounted on every page: if it fails, the other pages must not go with it. */
class ChatBoundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  render() {
    return this.state.failed ? <p role="alert">The chat could not be loaded. Reload the page to try again.</p> : this.props.children;
  }
}

export function AdminLayout() {
  const { pathname } = useLocation();
  const onChat = /^\/chat\/?$/.test(pathname);

  // The chat renders its "New chat" and its past chats in the sidebar.
  const [sidebarTop, setSidebarTop] = useState<HTMLElement | null>(null);
  const [sidebarHistory, setSidebarHistory] = useState<HTMLElement | null>(null);

  return (
    <SidebarProvider>
      <AppSidebar topRef={setSidebarTop} historyRef={setSidebarHistory} />
      <SidebarInset>
        <Header />
        <SuperAdminModeIndicator />
        <main className="flex-1 overflow-auto p-6">
          <Outlet />
          {/* Hidden on the other pages, not unmounted: its chats stay in the
              sidebar, and an answer keeps streaming while the user looks elsewhere. */}
          <div className={onChat ? "contents" : "hidden"}>
            <ChatBoundary>
              <Suspense fallback={<div className="p-6">Loading...</div>}>
                <ChatPage visible={onChat} sidebarTop={sidebarTop} sidebarHistory={sidebarHistory} />
              </Suspense>
            </ChatBoundary>
          </div>
        </main>
      </SidebarInset>
    </SidebarProvider>
  );
}
