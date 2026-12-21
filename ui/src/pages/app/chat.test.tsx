import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";
import { SidebarProvider } from "@/components/ui/sidebar";
import ChatPage from "./chat";

vi.mock("@/lib/auth", () => ({ useAuth: () => ({ user: { id: 7, display_name: "Ada" }, isAdmin: false }) }));
vi.mock("@/lib/api/chat", async (original) => ({
  ...(await original<object>()),
  listChatModels: () => Promise.resolve(["openrag-all", "openrag-docs"]),
}));
vi.mock("@/lib/api/workspaces", async (original) => ({
  ...(await original<object>()),
  listWorkspaces: () => Promise.resolve({ workspaces: [] }),
}));
vi.mock("@/lib/api/partitions", async (original) => ({
  ...(await original<object>()),
  listPartitionFiles: () =>
    Promise.resolve({
      files: [
        { file_id: "1", filename: "invoice.pdf" },
        { file_id: "2", filename: "report.pdf" },
      ],
    }),
}));

const message = () => screen.getByRole("textbox", { name: "Message" }) as HTMLTextAreaElement;
const search = () => screen.queryByPlaceholderText("Search documents");

beforeEach(async () => {
  localStorage.clear();
  window.matchMedia = vi.fn().mockImplementation(() => ({
    matches: false,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  }));
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
  Element.prototype.scrollIntoView = vi.fn();
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter>
        <SidebarProvider>
          <ChatPage />
        </SidebarProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await screen.findByPlaceholderText(/@ to add a document/);
});

it("attaches a document picked with @, and goes back to the message", async () => {
  await userEvent.type(message(), "Summarise @");
  await screen.findByRole("option", { name: "report.pdf" });
  await userEvent.type(search()!, "rep{Enter}");

  expect(await screen.findByRole("button", { name: "Remove report.pdf" })).toBeTruthy();
  expect(message().value).toBe("Summarise ");
  await waitFor(() => expect(document.activeElement).toBe(message()));
  expect(search()).toBeNull();
});

it("keeps the @ on Escape, and erases it with Backspace", async () => {
  await userEvent.type(message(), "@");
  await screen.findByRole("option", { name: "report.pdf" });
  await userEvent.keyboard("{Escape}");
  await waitFor(() => expect(document.activeElement).toBe(message()));
  expect(message().value).toBe("@");

  await userEvent.clear(message());
  await userEvent.type(message(), "@");
  await screen.findByRole("option", { name: "report.pdf" });
  await userEvent.type(search()!, "{Backspace}");
  await waitFor(() => expect(document.activeElement).toBe(message()));
  expect(message().value).toBe("");
});

it("leaves an email address alone", async () => {
  await userEvent.type(message(), "Write to ada@example.com");
  expect(message().value).toBe("Write to ada@example.com");
  expect(search()).toBeNull();
});

it("lists what the chat will connect to, none of it usable yet", async () => {
  await userEvent.click(screen.getByRole("button", { name: "Connect" }));
  const items = await screen.findAllByRole("menuitem");
  expect(items.map((item) => item.textContent)).toEqual(["MCP serverUpcoming", "DriveUpcoming"]);
  expect(items.every((item) => item.getAttribute("aria-disabled") === "true")).toBe(true);
});

it("shows no LLM to a user who can't read which one answers", () => {
  expect(screen.queryByText(/default llm/i)).toBeNull();
});

it("leaves the new chat shortcut to an open dialog", () => {
  const shortcut = () =>
    new KeyboardEvent("keydown", { key: "O", ctrlKey: true, shiftKey: true, bubbles: true, cancelable: true });
  const dialog = document.body.appendChild(document.createElement("div"));
  dialog.setAttribute("role", "dialog");
  const field = dialog.appendChild(document.createElement("input"));

  const inside = shortcut();
  field.dispatchEvent(inside);
  expect(inside.defaultPrevented).toBe(false);

  dialog.remove();
  const outside = shortcut();
  document.body.dispatchEvent(outside);
  expect(outside.defaultPrevented).toBe(true);
});
