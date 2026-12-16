import { lazy, Suspense, useState } from "react";
import { Outlet, useLocation } from "react-router-dom";
import { SidebarProvider, SidebarInset } from "@/components/ui/sidebar";
import { AppSidebar } from "./sidebar";
import { Header } from "./header";
import { SuperAdminModeIndicator } from "./super-admin-mode-indicator";

const ChatPage = lazy(() => import("@/pages/app/chat"));

export function AdminLayout() {
  const { pathname } = useLocation();
  const onChat = /^\/chat\/?$/.test(pathname);
  // Once opened, the chat stays mounted, hidden on the other pages, so an
  // answer keeps streaming while the user looks elsewhere.
  const [chatOpened, setChatOpened] = useState(onChat);
  if (onChat && !chatOpened) setChatOpened(true);

  return (
    <SidebarProvider>
      <AppSidebar />
      <SidebarInset>
        <Header />
        <SuperAdminModeIndicator />
        <main className="flex-1 overflow-auto p-6">
          <Outlet />
          {chatOpened && (
            <div className={onChat ? "contents" : "hidden"}>
              <Suspense fallback={<div className="p-6">Loading...</div>}>
                <ChatPage visible={onChat} />
              </Suspense>
            </div>
          )}
        </main>
      </SidebarInset>
    </SidebarProvider>
  );
}
