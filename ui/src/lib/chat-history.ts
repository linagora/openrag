import type { ChatSource, ChatTurn } from "@/lib/api/chat";

/** A document a question asks about: searched alone, in its partition. */
export interface ChatAttachment {
  partition: string;
  fileId: string;
  filename: string;
}

/** A passage of an answer a question is about. */
export interface ChatQuote {
  /** The answer it was selected in. */
  messageId: string;
  text: string;
  /** Asked about this passage; empty when the message itself asks. */
  question: string;
}

export interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  content: string;
  sources?: ChatSource[];
  status?: "streaming" | "done" | "stopped" | "error";
  /** While streaming: the tab answering it (TAB_ID), which other tabs leave alone. */
  tab?: string;
  error?: string;
  /** The server cut the answer off before the model finished it. */
  truncated?: boolean;
  /** Assistant turns: the chat model that answered (`openrag-<partition>`) and its LLM endpoint. */
  model?: string;
  llm?: string;
  /** The model behind that endpoint, when the user may read it (admins). */
  llmModel?: string;
  /** User turns: the documents the question is limited to. */
  attachments?: ChatAttachment[];
  /** User turns: the passages of the answers it asks about. */
  quotes?: ChatQuote[];
  /** Assistant turns: attached documents the server did not search (not indexed there). */
  unsearched?: string[];
}

export interface Conversation {
  id: string;
  title: string;
  /** Chat model (`openrag-<partition>` or `openrag-all`), fixed once the conversation starts. */
  model: string;
  /** Serialized `[partition, workspaceId]`, or NO_WORKSPACE. */
  workspace: string;
  /**
   * The workspace's `created_at` when the chat started: a workspace deleted and
   * created again under the same id is another one. Absent on older chats.
   */
  workspaceCreatedAt?: string | null;
  messages: ChatMessage[];
  createdAt: number;
  updatedAt: number;
}

export const NO_WORKSPACE = "__none__";
const HISTORY_PREFIX = "openrag_chat_v2.history:";
/** Beside each history: the ids of the chats deleted from it, so other tabs drop them too. */
const DELETED_PREFIX = "openrag_chat_v2.deleted:";
const MAX_DELETED = 200;
/** Oldest conversations are dropped past this many. */
export const MAX_CONVERSATIONS = 50;
const TITLE_LENGTH = 60;

/** Written by clearChatHistory, so every open tab can tell a sign-out happened. */
export const CHAT_HISTORY_CLEARED_KEY = "openrag_chat_v2.cleared";

let historyEpoch = 0;

/**
 * Changes on every clearChatHistory, in this tab or another one: a chat page
 * opened before it must not save its chats back.
 */
export function chatHistoryEpoch(storage: Pick<Storage, "getItem"> = localStorage): string {
  let shared: string | null = null;
  try {
    shared = storage.getItem(CHAT_HISTORY_CLEARED_KEY);
  } catch {
    // Unreadable storage: the same-tab counter still guards this tab.
  }
  return `${historyEpoch}:${shared ?? ""}`;
}

/**
 * Forget every saved chat on this browser, for every user: called on sign-out,
 * so the next person on a shared machine can't read them.
 */
export function clearChatHistory(
  storage: Pick<Storage, "length" | "key" | "removeItem" | "setItem"> = localStorage,
): void {
  historyEpoch++;
  const marker = newId();
  let marked = false;
  try {
    storage.setItem(CHAT_HISTORY_CLEARED_KEY, marker);
    marked = true;
  } catch {
    // Storage full: removing the chats below makes room for the marker.
  }
  const keys: string[] = [];
  for (let i = 0; i < storage.length; i++) {
    const key = storage.key(i);
    if ([HISTORY_PREFIX, DELETED_PREFIX, ANSWERING_PREFIX].some((prefix) => key?.startsWith(prefix))) keys.push(key!);
  }
  for (const key of keys) storage.removeItem(key);
  if (!marked) {
    try {
      storage.setItem(CHAT_HISTORY_CLEARED_KEY, marker);
    } catch {
      // Blocked storage: no other tab can save either.
    }
  }
}

/** This page load: tells the answers it streams from another tab's. */
export const TAB_ID = newId();
const ANSWERING_PREFIX = "openrag_chat_v2.answering:";
/** A tab answering rewrites its mark this often; one older than ANSWERING_STALE_MS is gone. */
export const ANSWERING_HEARTBEAT_MS = 3_000;
export const ANSWERING_STALE_MS = 12_000;

/** Mark this tab as answering `chats`, for the other tabs: call every ANSWERING_HEARTBEAT_MS while it is. */
export function markAnswering(
  chats: string[],
  storage: Pick<Storage, "setItem"> = localStorage,
  now: number = Date.now(),
): void {
  try {
    storage.setItem(`${ANSWERING_PREFIX}${TAB_ID}`, JSON.stringify({ at: now, chats }));
  } catch {
    // Storage full or blocked: other tabs see the answer as interrupted once saved.
  }
}

export function unmarkAnswering(storage: Pick<Storage, "removeItem"> = localStorage): void {
  try {
    storage.removeItem(`${ANSWERING_PREFIX}${TAB_ID}`);
  } catch {
    // Blocked storage: the mark goes stale.
  }
}

/** Whether `tab`, another tab, is still answering in `chat`: its mark is recent and names it. */
export function isAnswering(
  tab: string,
  chat: string,
  storage: Pick<Storage, "getItem"> = localStorage,
  now: number = Date.now(),
): boolean {
  if (tab === TAB_ID) return false;
  try {
    const mark: unknown = JSON.parse(storage.getItem(`${ANSWERING_PREFIX}${tab}`) ?? "null");
    if (!mark || typeof mark !== "object") return false;
    const { at, chats } = mark as { at?: unknown; chats?: unknown };
    return (
      typeof at === "number" && now - at < ANSWERING_STALE_MS && Array.isArray(chats) && chats.includes(chat)
    );
  } catch {
    return false;
  }
}

export function historyKey(userId: number | string | undefined | null): string {
  return `${HISTORY_PREFIX}${userId ?? "anon"}`;
}

export function newId(): string {
  return typeof crypto !== "undefined" && "randomUUID" in crypto
    ? crypto.randomUUID()
    : `${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

export function titleFrom(text: string): string {
  const flat = text.replace(/\s+/g, " ").trim();
  if (!flat) return "New chat";
  return flat.length > TITLE_LENGTH ? `${flat.slice(0, TITLE_LENGTH - 1).trimEnd()}…` : flat;
}

/** A question as the user typed it: about each passage quoted, then the message. */
export function askedText(message: Pick<ChatMessage, "content" | "quotes">): string {
  return [...(message.quotes ?? []).map((q) => q.question), message.content].filter(Boolean).join("\n\n");
}

/** A question as the model reads it: each passage as a Markdown quote, before what is asked about it. */
export function promptOf(message: Pick<ChatMessage, "content" | "quotes">): string {
  const parts = (message.quotes ?? []).flatMap((q) => [q.text.replace(/^/gm, "> ").replace(/ +$/gm, ""), q.question]);
  return [...parts, message.content].filter(Boolean).join("\n\n");
}

function isMessage(value: unknown): value is ChatMessage {
  if (!value || typeof value !== "object") return false;
  const m = value as Record<string, unknown>;
  return typeof m.id === "string" && (m.role === "user" || m.role === "assistant") && typeof m.content === "string";
}

function isConversation(value: unknown): value is Conversation {
  if (!value || typeof value !== "object") return false;
  const c = value as Record<string, unknown>;
  return (
    typeof c.id === "string" &&
    typeof c.model === "string" &&
    typeof c.workspace === "string" &&
    Array.isArray(c.messages) &&
    typeof c.updatedAt === "number"
  );
}

/**
 * Read the saved conversations, newest first. A turn another tab is still
 * answering (`answering(tab, chat)`) stays streaming; any other was left
 * mid-answer and can't resume.
 */
export function loadConversations(
  storage: Pick<Storage, "getItem">,
  key: string,
  answering: (tab: string, chat: string) => boolean = () => false,
): Conversation[] {
  let parsed: unknown;
  try {
    const raw = storage.getItem(key);
    if (!raw) return [];
    parsed = JSON.parse(raw);
  } catch {
    return [];
  }
  if (!Array.isArray(parsed)) return [];
  return parsed
    .filter(isConversation)
    .map((c) => ({
      ...c,
      title: typeof c.title === "string" && c.title ? c.title : "New chat",
      createdAt: typeof c.createdAt === "number" ? c.createdAt : c.updatedAt,
      messages: c.messages.filter(isMessage).map((m) => {
        if (m.status !== "streaming") return m;
        if (typeof m.tab === "string" && answering(m.tab, c.id)) return m;
        const { tab: _tab, ...rest } = m;
        return m.content
          ? { ...rest, status: "stopped" as const }
          : { ...rest, status: "error" as const, error: "Interrupted." };
      }),
    }))
    .sort((a, b) => b.updatedAt - a.updatedAt);
}

function deletedKey(key: string): string {
  return key.startsWith(HISTORY_PREFIX) ? `${DELETED_PREFIX}${key.slice(HISTORY_PREFIX.length)}` : `${key}.deleted`;
}

/** The ids of the chats deleted from the history at `key`, in any tab. */
export function loadDeleted(storage: Pick<Storage, "getItem">, key: string): Set<string> {
  try {
    const parsed: unknown = JSON.parse(storage.getItem(deletedKey(key)) ?? "[]");
    return new Set(Array.isArray(parsed) ? parsed.filter((id): id is string => typeof id === "string") : []);
  } catch {
    return new Set();
  }
}

/** Record the deleted ids, the most recent MAX_DELETED. */
export function saveDeleted(storage: Pick<Storage, "setItem">, key: string, ids: Iterable<string>): void {
  try {
    storage.setItem(deletedKey(key), JSON.stringify([...ids].slice(-MAX_DELETED)));
  } catch {
    // Storage full: a tab holding a deleted chat unchanged may save it back.
  }
}

/** What a tab last read from or wrote to storage, per conversation id: the base of a three-way merge. */
export type SyncBase = Map<string, string>;

export function syncBaseOf(conversations: Conversation[]): SyncBase {
  return new Map(conversations.map((c) => [c.id, JSON.stringify(c)]));
}

export function sameSyncBase(a: SyncBase, b: SyncBase): boolean {
  if (a.size !== b.size) return false;
  for (const [id, json] of a) if (b.get(id) !== json) return false;
  return true;
}

/**
 * Merge this tab's conversations into the ones saved by every tab, so a tab
 * never overwrites what another saved since it last synced. Against `base`:
 * a conversation changed on one side only takes that side; changed on both,
 * the most recently updated (this tab on a tie). `pinned` ones (answering in
 * this tab) keep this tab's copy, unless another tab changed or deleted them
 * since: that tab's edit wins, and the caller stops the answer. A deletion on
 * either side wins over an unchanged copy on the other; this tab's deletions
 * always win. A chat missing from storage was deleted only when `deleted`
 * says so: otherwise a tab that never saw it wrote over it, and it is kept.
 */
export function mergeConversations(
  stored: Conversation[],
  local: Conversation[],
  base: SyncBase,
  pinned: ReadonlySet<string> = new Set(),
  deleted: ReadonlySet<string> = new Set(),
): Conversation[] {
  const storedById = new Map(stored.map((c) => [c.id, c]));
  const merged: Conversation[] = [];
  for (const mine of local) {
    const theirs = storedById.get(mine.id);
    const known = base.get(mine.id);
    const mineChanged = JSON.stringify(mine) !== known;
    if (pinned.has(mine.id)) {
      if (!theirs) {
        if (!deleted.has(mine.id)) merged.push(mine);
      } else {
        // Changed there after this tab's copy (an edit, a regenerate), not a stale write of it.
        const edited = known !== undefined && JSON.stringify(theirs) !== known && theirs.updatedAt > mine.updatedAt;
        merged.push(edited ? theirs : mine);
      }
    } else if (!theirs) {
      // Unchanged here and deleted in another tab: gone.
      if (mineChanged || !deleted.has(mine.id)) merged.push(mine);
    } else if (!mineChanged) merged.push(theirs);
    else merged.push(JSON.stringify(theirs) !== known && theirs.updatedAt > mine.updatedAt ? theirs : mine);
  }
  const localIds = new Set(local.map((c) => c.id));
  // Not here but known: deleted in this tab. Unknown: started in another tab,
  // unless a stale write brought back one deleted there.
  for (const theirs of stored)
    if (!localIds.has(theirs.id) && !base.has(theirs.id) && !deleted.has(theirs.id)) merged.push(theirs);
  return merged.sort((a, b) => b.updatedAt - a.updatedAt);
}

/**
 * Save the conversations, newest first, capped at MAX_CONVERSATIONS. When the
 * storage is full the newest that fit are saved, passing over one too big for
 * the room left; returns the conversations saved, or null when nothing could be
 * written (storage still holds what it held).
 */
export function saveConversations(
  storage: Pick<Storage, "setItem">,
  key: string,
  conversations: Conversation[],
): Conversation[] | null {
  const newest = [...conversations].sort((a, b) => b.updatedAt - a.updatedAt).slice(0, MAX_CONVERSATIONS);
  const write = (list: Conversation[]) => {
    try {
      storage.setItem(key, JSON.stringify(list));
      return true;
    } catch {
      return false;
    }
  };
  if (write(newest)) return newest;
  // Full. Each write that fits holds more than the one before, so storage ends
  // with the last one that fit: `kept`.
  let kept: Conversation[] = [];
  let written = false;
  let rest = newest;
  let high = rest.length - 1;
  while (rest.length) {
    // The longest run of `rest` that fits after `kept`.
    let low = 0;
    while (low < high) {
      const middle = Math.ceil((low + high) / 2);
      if (write([...kept, ...rest.slice(0, middle)])) {
        low = middle;
        written = true;
      } else high = middle - 1;
    }
    kept = [...kept, ...rest.slice(0, low)];
    // rest[low] does not fit after them: it stays on this page only. Try the older ones.
    rest = rest.slice(low + 1);
    high = rest.length;
  }
  // Nothing fit: an empty history still records the deletions.
  if (!written) written = write(kept);
  return written ? kept : null;
}

/** The answers that follow the question at `index`: one, or one per model compared. */
export function answersAfter(messages: ChatMessage[], index: number): ChatMessage[] {
  const answers: ChatMessage[] = [];
  for (let i = index + 1; i < messages.length && messages[i].role === "assistant"; i++) answers.push(messages[i]);
  return answers;
}

/**
 * The turns the model sees: only exchanges that produced an answer. Where
 * models were compared, each follows its own thread: `llmModel` picks that
 * model's answer. Where that model failed, it gets the answer the user read
 * instead, the first usable one: the next question was asked after reading it.
 */
export function historyOf(messages: ChatMessage[], llmModel?: string): ChatTurn[] {
  const turns: ChatTurn[] = [];
  messages.forEach((user, index) => {
    if (user.role !== "user") return;
    const usable = answersAfter(messages, index).filter((a) => a.content && a.status !== "error");
    const answer = usable.find((a) => llmModel && a.llmModel === llmModel) ?? usable[0];
    if (answer) turns.push({ role: "user", content: promptOf(user) }, { role: "assistant", content: answer.content });
  });
  return turns;
}

export interface ConversationMatch {
  conversation: Conversation;
  /** Text of the first message that matches, cut around the match; null when the title shows it already. */
  excerpt: { before: string; match: string; after: string } | null;
}

/** Text shown on each side of a match. */
const EXCERPT_BEFORE = 30;
const EXCERPT_AFTER = 100;

/** The conversations whose title or messages contain `search`, in the order given. */
export function searchConversations(conversations: Conversation[], search: string): ConversationMatch[] {
  const words = search.trim().split(/\s+/);
  if (!words[0]) return [];
  // A space in the search matches any run of spaces or line breaks.
  const pattern = new RegExp(words.map((word) => word.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("\\s+"), "i");
  const matches: ConversationMatch[] = [];
  for (const conversation of conversations) {
    if (pattern.test(conversation.title)) {
      matches.push({ conversation, excerpt: null });
      continue;
    }
    for (const message of conversation.messages) {
      const content = askedText(message);
      const found = pattern.exec(content);
      if (!found) continue;
      const start = Math.max(0, found.index - EXCERPT_BEFORE);
      const end = found.index + found[0].length;
      const flat = (text: string) => text.replace(/\s+/g, " ");
      const before = flat(content.slice(start, found.index));
      const excerpt = {
        // Cut mid-text: start at a whole word.
        before: start > 0 ? `…${before.replace(/^\S*\s/, "")}` : before,
        match: flat(found[0]),
        after: flat(content.slice(end, end + EXCERPT_AFTER)),
      };
      matches.push({ conversation, excerpt });
      break;
    }
  }
  return matches;
}

export interface ConversationGroup {
  label: string;
  items: Conversation[];
}

/** Group conversations (newest first) the way chat apps list them: Today, Yesterday, Previous 7 days... */
export function groupByDate(conversations: Conversation[], now: Date = new Date()): ConversationGroup[] {
  // Local midnights by calendar date: a day is not always 24 hours (daylight saving).
  const midnight = (daysAgo: number) => new Date(now.getFullYear(), now.getMonth(), now.getDate() - daysAgo).getTime();
  const [today, yesterday, week, month] = [midnight(0), midnight(1), midnight(7), midnight(30)];
  const bucket = (t: number): string => {
    if (t >= today) return "Today";
    if (t >= yesterday) return "Yesterday";
    if (t >= week) return "Previous 7 days";
    if (t >= month) return "Previous 30 days";
    const d = new Date(t);
    return d.getFullYear() === now.getFullYear()
      ? d.toLocaleString("en", { month: "long" })
      : d.toLocaleString("en", { month: "long", year: "numeric" });
  };
  const groups: ConversationGroup[] = [];
  for (const c of [...conversations].sort((a, b) => b.updatedAt - a.updatedAt)) {
    const label = bucket(c.updatedAt);
    const last = groups[groups.length - 1];
    if (last?.label === label) last.items.push(c);
    else groups.push({ label, items: [c] });
  }
  return groups;
}
