import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";
import { SidebarProvider } from "@/components/ui/sidebar";
import type { ChatCompletionRequest } from "@/lib/api/chat";
import ChatPage from "./chat";

const asked = vi.hoisted(() => [] as ChatCompletionRequest[]);

vi.mock("@/lib/auth", () => ({ useAuth: () => ({ user: { id: 7, display_name: "Ada" }, isAdmin: false }) }));
vi.mock("@/lib/api/chat", async (original) => ({
  ...(await original<object>()),
  listChatModels: () => Promise.resolve(["openrag-all", "openrag-docs"]),
  streamChatCompletion: (request: ChatCompletionRequest) => {
    asked.push(request);
    return Promise.resolve({ content: "The sky is blue. Grass is green.", sources: [], truncated: false });
  },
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
  asked.length = 0;
  window.matchMedia = vi.fn().mockImplementation(() => ({
    matches: false,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  }));
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
  Element.prototype.scrollIntoView = vi.fn();
  Range.prototype.getBoundingClientRect = () => new DOMRect();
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

/** Get an answer, and select `passage` in the last one. */
async function selectInAnswer(passage: string) {
  const answers = await screen.findAllByText(/The sky is blue/);
  const text = answers[answers.length - 1].firstChild!;
  const start = text.textContent!.indexOf(passage);
  document.getSelection()!.setBaseAndExtent(text, start, text, start + passage.length);
  return (await screen.findByRole("textbox", { name: "Question about the quote" })) as HTMLTextAreaElement;
}
const lastAsked = () => asked[asked.length - 1].messages.at(-1)!.content;

it("asks about a selected passage right away, leaving the message box as it is", async () => {
  await userEvent.type(message(), "Colours?{Enter}");
  await screen.findByText(/The sky is blue/);
  await userEvent.type(message(), "A draft");

  const box = await selectInAnswer("Grass is green.");
  await userEvent.type(box, "Why?{Enter}");

  await waitFor(() => expect(asked).toHaveLength(2));
  expect(lastAsked()).toBe("> Grass is green.\n\nWhy?");
  expect(message().value).toBe("A draft");
  await waitFor(() => expect(screen.queryByRole("textbox", { name: "Question about the quote" })).toBeNull());
});

it("adds passages to the next message, and sends them with it", async () => {
  await userEvent.type(message(), "Colours?{Enter}");
  await userEvent.type(await selectInAnswer("The sky is blue."), "Always?");
  await userEvent.click(screen.getByRole("button", { name: "Add to message" }));
  expect(await screen.findByRole("button", { name: "Quote: Always?" })).toBeTruthy();
  await waitFor(() => expect(document.activeElement).toBe(message()));

  await selectInAnswer("Grass is green.");
  await userEvent.click(screen.getByRole("button", { name: "Add to message" }));
  expect(await screen.findByRole("button", { name: "Quote: Grass is green." })).toBeTruthy();
  expect(asked).toHaveLength(1);

  await userEvent.type(message(), "And this?{Enter}");
  await waitFor(() => expect(asked).toHaveLength(2));
  expect(lastAsked()).toBe("> The sky is blue.\n\nAlways?\n\n> Grass is green.\n\nAnd this?");
  await waitFor(() => expect(screen.queryByRole("button", { name: /^Quote:/ })).toBeNull());
});

it("sends a passage only once something is asked about it", async () => {
  await userEvent.type(message(), "Colours?{Enter}");
  await selectInAnswer("Grass is green.");
  expect(screen.getByRole("button", { name: "Send question" }).hasAttribute("disabled")).toBe(true);
  await userEvent.click(screen.getByRole("button", { name: "Add to message" }));
  await userEvent.click(await screen.findByRole("button", { name: "Quote: Grass is green." }));
  expect(screen.getByRole("button", { name: "Send", hidden: true }).hasAttribute("disabled")).toBe(true);
  await userEvent.click(screen.getByRole("button", { name: "Remove" }));
  await waitFor(() => expect(screen.queryByRole("button", { name: /^Quote:/ })).toBeNull());
  expect(asked).toHaveLength(1);
});
