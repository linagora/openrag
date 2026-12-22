import { useState } from "react";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";

import type { Conversation } from "@/lib/chat-history";
import { ChatSidebar } from "./chat-sidebar";

vi.mock("@/components/shared/new-badge", () => ({ NewBadge: () => null }));

const chat = (id: string, title: string, content: string): Conversation => ({
  id,
  title,
  model: "openrag-all",
  workspace: "",
  messages: [{ id: `${id}-q`, role: "user", content }],
  createdAt: Date.now(),
  updatedAt: Date.now(),
});
const chats = [chat("a", "Invoices", "How many invoices?"), chat("b", "Holidays", "When is the office closed?")];

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
  Element.prototype.scrollIntoView = vi.fn();
});

function Harness({ onSelect = vi.fn(), onFound = vi.fn(), onNew = vi.fn(), onChatPage = true }) {
  const [top, setTop] = useState<HTMLElement | null>(null);
  const [history, setHistory] = useState<HTMLElement | null>(null);
  return (
    <>
      <div ref={setTop} data-testid="top" />
      <div ref={setHistory} data-testid="history" />
      <ChatSidebar
        slots={{ top, history }}
        onChatPage={onChatPage}
        conversations={chats}
        activeId="a"
        onNew={onNew}
        onSelect={onSelect}
        onFound={onFound}
        onDelete={vi.fn()}
      />
    </>
  );
}

it("puts New chat in the top slot and the chats in the history slot", async () => {
  const onNew = vi.fn();
  const onSelect = vi.fn();
  render(<Harness onNew={onNew} onSelect={onSelect} />);

  await userEvent.click(within(screen.getByTestId("top")).getByRole("button", { name: "New chat" }));
  expect(onNew).toHaveBeenCalledOnce();

  const history = within(screen.getByTestId("history"));
  expect(history.getByRole("button", { name: "Invoices" }).getAttribute("aria-current")).toBe("true");
  await userEvent.click(history.getByRole("button", { name: "Holidays" }));
  expect(onSelect.mock.calls[0][0]).toBe("b");
});

it("lists the chats on the other pages, none marked as open", () => {
  render(<Harness onChatPage={false} />);
  expect(screen.getByRole("button", { name: "New chat" })).toBeTruthy();
  expect(screen.getByRole("button", { name: "Invoices" }).getAttribute("aria-current")).toBeNull();
});

it("says where the chats are kept on hover, next to the title", async () => {
  render(<Harness />);
  const note = screen.getByRole("button", { name: /Kept only in this browser/ });
  expect(note.parentElement).toBe(screen.getByRole("heading", { name: "Chats" }).parentElement);
  expect(screen.queryByRole("tooltip")).toBeNull();
  await userEvent.hover(note);
  expect((await screen.findByRole("tooltip")).textContent).toMatch(/50 most recent, deleted when you sign out/);
});

it("searches the titles and the messages in a dialog", async () => {
  const onFound = vi.fn();
  render(<Harness onFound={onFound} />);
  const open = () => userEvent.click(screen.getByRole("button", { name: "Search chats" }));
  const titles = () => screen.queryAllByRole("option").map((option) => option.textContent);

  await open();
  expect(titles()).toEqual(["Invoices", "Holidays"]);
  await userEvent.type(screen.getByRole("combobox"), "office");
  expect(titles()).toEqual(["HolidaysWhen is the office closed?"]);
  await userEvent.keyboard("{Enter}");
  expect(onFound).toHaveBeenCalledWith("b");
  expect(screen.queryByRole("dialog")).toBeNull();

  // The next search starts empty.
  await open();
  expect(titles()).toHaveLength(2);
  await userEvent.type(screen.getByRole("combobox"), "nowhere");
  expect(screen.getByText("No chat matches your search.")).toBeTruthy();
  await userEvent.keyboard("{Escape}");
  await waitFor(() => expect(document.activeElement).toBe(screen.getByRole("button", { name: "Search chats" })));
});

it("renders nothing while the sidebar is closed", () => {
  const { container } = render(
    <ChatSidebar
      slots={{ top: null, history: null }}
      onChatPage
      conversations={chats}
      activeId={null}
      onNew={vi.fn()}
      onSelect={vi.fn()}
      onFound={vi.fn()}
      onDelete={vi.fn()}
    />,
  );
  expect(container.innerHTML).toBe("");
  expect(screen.queryByRole("button")).toBeNull();
});
