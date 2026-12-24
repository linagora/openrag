import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createMemoryRouter, RouterProvider } from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";
import { AdminLayout } from "./admin-layout";

const api = vi.hoisted(() => ({ listChatModels: vi.fn() }));
const chat = vi.hoisted(() => ({ broken: false }));

vi.mock("@/lib/api/chat", async (original) => ({ ...(await original<object>()), listChatModels: api.listChatModels }));
vi.mock("@/lib/auth", () => ({ useAuth: () => ({ user: { id: 7, display_name: "Ada" }, isAdmin: false }) }));
vi.mock("@/lib/permissions", () => ({ usePermissions: () => ({ isAdmin: false }) }));
vi.mock("@/lib/jobs-queries", () => ({ useActiveJobsCount: () => 0 }));
vi.mock("@/components/shared/new-badge", () => ({ NewBadge: () => null }));
vi.mock("./header", () => ({ Header: () => null }));
vi.mock("./super-admin-mode-indicator", () => ({ SuperAdminModeIndicator: () => null }));
vi.mock("@/lib/chat-history", async (original) => {
  const actual = await original<typeof import("@/lib/chat-history")>();
  return {
    ...actual,
    loadConversations: (...args: Parameters<typeof actual.loadConversations>) => {
      if (chat.broken) throw new Error("broken");
      return actual.loadConversations(...args);
    },
  };
});

function renderAt(path: string) {
  const router = createMemoryRouter(
    [
      {
        path: "/",
        element: <AdminLayout />,
        children: [
          { path: "documents", element: <h1>The documents</h1> },
          { path: "chat", element: null },
        ],
      },
    ],
    { initialEntries: [path] },
  );
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return router;
}

beforeEach(() => {
  chat.broken = false;
  localStorage.clear();
  api.listChatModels.mockReset().mockResolvedValue(["openrag-all", "openrag-docs"]);
  window.matchMedia = vi.fn().mockImplementation(() => ({
    matches: false,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  }));
});

it("offers New chat on the other pages, and asks the server nothing for it until the chat opens", async () => {
  const router = renderAt("/documents");
  const newChat = await screen.findByRole("button", { name: "New chat" }, { timeout: 10_000 });
  expect(screen.getByRole("region", { name: "Chats" })).toBeTruthy();
  expect(api.listChatModels).not.toHaveBeenCalled();

  await userEvent.click(newChat);
  expect(router.state.location.pathname).toBe("/chat");
  await waitFor(() => expect(document.activeElement).toBe(screen.getByRole("textbox", { name: "Message" })));
  expect(api.listChatModels).toHaveBeenCalled();
});

it("keeps the other pages when the chat fails", async () => {
  chat.broken = true;
  const quiet = vi.spyOn(console, "error").mockImplementation(() => undefined);
  renderAt("/documents");
  expect(await screen.findByText(/chat could not be loaded/i, undefined, { timeout: 10_000 })).toBeTruthy();
  expect(screen.getByRole("heading", { name: "The documents" })).toBeTruthy();
  quiet.mockRestore();
});

it("resizes the sidebar, keeps its width, and resets it on a double-click", async () => {
  renderAt("/documents");
  const handle = screen.getByRole("separator", { name: "Resize the sidebar" });
  const width = () =>
    handle.closest<HTMLElement>("[data-slot=sidebar-wrapper]")!.style.getPropertyValue("--sidebar-width");
  const initial = width();

  // Nothing has a size in jsdom: the first step lands on the minimum.
  fireEvent.keyDown(handle, { key: "ArrowRight" });
  fireEvent.keyDown(handle, { key: "ArrowRight" });
  expect(localStorage.getItem("openrag_sidebar_width")).toBe("240");
  expect(width()).toBe("min(240px, 50vw)");

  fireEvent.doubleClick(handle);
  expect(localStorage.getItem("openrag_sidebar_width")).toBeNull();
  expect(width()).toBe(initial);
});
