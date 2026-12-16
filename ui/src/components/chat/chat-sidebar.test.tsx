import { useState } from "react";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";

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

function Harness({ onSelect = vi.fn(), onNew = vi.fn(), onChatPage = true }) {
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

it("searches the titles and the messages", async () => {
  render(<Harness />);
  await userEvent.type(screen.getByRole("textbox", { name: "Search chats" }), "office");
  expect(screen.queryByRole("button", { name: "Invoices" })).toBeNull();
  expect(screen.getByRole("button", { name: "Holidays" })).toBeTruthy();

  await userEvent.type(screen.getByRole("textbox", { name: "Search chats" }), " nowhere");
  expect(screen.getByText("No chat matches your search.")).toBeTruthy();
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
      onDelete={vi.fn()}
    />,
  );
  expect(container.innerHTML).toBe("");
  expect(screen.queryByRole("button")).toBeNull();
});
