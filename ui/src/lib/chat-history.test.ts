import { describe, expect, it } from "vitest";

import {
  ANSWERING_STALE_MS,
  CHAT_HISTORY_CLEARED_KEY,
  MAX_CONVERSATIONS,
  TAB_ID,
  askedText,
  chatHistoryEpoch,
  clearChatHistory,
  groupByDate,
  historyKey,
  answersAfter,
  historyOf,
  isAnswering,
  loadConversations,
  loadDeleted,
  markAnswering,
  mergeConversations,
  promptOf,
  saveConversations,
  saveDeleted,
  searchConversations,
  syncBaseOf,
  titleFrom,
  type ChatMessage,
  type Conversation,
} from "./chat-history";

function memoryStorage(initial: Record<string, string> = {}, quota = Infinity) {
  const data = new Map(Object.entries(initial));
  return {
    data,
    getItem: (key: string) => data.get(key) ?? null,
    setItem: (key: string, value: string) => {
      if (value.length > quota) throw new DOMException("full", "QuotaExceededError");
      data.set(key, value);
    },
  };
}

function conversation(id: string, updatedAt: number, messages: ChatMessage[] = []): Conversation {
  return { id, title: id, model: "openrag-all", workspace: "__none__", messages, createdAt: updatedAt, updatedAt };
}

describe("titleFrom", () => {
  it("flattens whitespace and caps the length", () => {
    expect(titleFrom("  What is\n\nthe  plan? ")).toBe("What is the plan?");
    const long = titleFrom("a".repeat(100));
    expect(long).toHaveLength(60);
    expect(long.endsWith("…")).toBe(true);
    expect(titleFrom("   ")).toBe("New chat");
  });
});

describe("loadConversations", () => {
  it("returns [] for missing or malformed data", () => {
    expect(loadConversations(memoryStorage(), "k")).toEqual([]);
    expect(loadConversations(memoryStorage({ k: "{not json" }), "k")).toEqual([]);
    expect(loadConversations(memoryStorage({ k: '{"a":1}' }), "k")).toEqual([]);
  });

  it("drops invalid entries, sorts newest first and settles interrupted turns", () => {
    const saved = [
      conversation("old", 1, [{ id: "m1", role: "assistant", content: "partial", status: "streaming" }]),
      { id: "broken" },
      conversation("new", 2, [{ id: "m2", role: "assistant", content: "", status: "streaming" }]),
    ];
    const loaded = loadConversations(memoryStorage({ k: JSON.stringify(saved) }), "k");
    expect(loaded.map((c) => c.id)).toEqual(["new", "old"]);
    expect(loaded[0].messages[0]).toMatchObject({ status: "error", error: "Interrupted." });
    expect(loaded[1].messages[0]).toMatchObject({ status: "stopped", content: "partial" });
  });
});

describe("answers streamed in another tab", () => {
  const streamingIn = (tab: string): ChatMessage => ({
    id: "m",
    role: "assistant",
    content: "So far",
    status: "streaming",
    tab,
  });
  const saved = (tab: string) => JSON.stringify([conversation("a", 2, [streamingIn(tab)])]);

  it("tells a tab still answering a chat from one gone quiet or done with it, never counting this one", () => {
    const storage = memoryStorage({ "openrag_chat_v2.answering:other": JSON.stringify({ at: 1000, chats: ["a"] }) });
    expect(isAnswering("other", "a", storage, 1000 + ANSWERING_STALE_MS - 1)).toBe(true);
    expect(isAnswering("other", "a", storage, 1000 + ANSWERING_STALE_MS)).toBe(false);
    expect(isAnswering("other", "b", storage, 1000)).toBe(false);
    expect(isAnswering("unknown", "a", storage, 1000)).toBe(false);
    markAnswering(["a"], storage, 1000);
    expect(isAnswering(TAB_ID, "a", storage, 1000)).toBe(false);
  });

  it("stays answering in a tab opened mid-stream, and is settled once that tab is gone", () => {
    const storage = memoryStorage({ k: saved("other") });
    const live = loadConversations(storage, "k", (tab, chat) => tab === "other" && chat === "a");
    expect(live[0].messages[0]).toMatchObject({ status: "streaming", tab: "other" });
    const gone = loadConversations(storage, "k", () => false);
    expect(gone[0].messages[0]).toEqual({ id: "m", role: "assistant", content: "So far", status: "stopped" });
  });

  it("reaches a tab already open as answering, then as the finished answer", () => {
    const before = conversation("a", 1);
    let base = syncBaseOf([before]);
    let local = [before];
    // The other tab saves mid-answer.
    let stored = loadConversations(memoryStorage({ k: saved("other") }), "k", () => true);
    local = mergeConversations(stored, local, base);
    base = syncBaseOf(stored);
    expect(local[0].messages[0]).toMatchObject({ status: "streaming", tab: "other" });
    // It finishes.
    const done = conversation("a", 3, [{ id: "m", role: "assistant", content: "Done.", status: "done" }]);
    stored = loadConversations(memoryStorage({ k: JSON.stringify([done]) }), "k", () => true);
    local = mergeConversations(stored, local, base);
    expect(local).toEqual([done]);
  });
});

describe("saveConversations", () => {
  it("keeps the newest MAX_CONVERSATIONS", () => {
    const storage = memoryStorage();
    const all = Array.from({ length: MAX_CONVERSATIONS + 5 }, (_, i) => conversation(`c${i}`, i));
    expect(saveConversations(storage, "k", all)).toHaveLength(MAX_CONVERSATIONS);
    const loaded = loadConversations(storage, "k");
    expect(loaded).toHaveLength(MAX_CONVERSATIONS);
    expect(loaded[0].id).toBe(`c${MAX_CONVERSATIONS + 4}`);
  });

  it("drops the oldest until the history fits a full storage", () => {
    const all = Array.from({ length: 8 }, (_, i) => conversation(`c${i}`, i));
    const oneSize = JSON.stringify([all[0]]).length;
    const storage = memoryStorage({}, oneSize * 3);
    const kept = saveConversations(storage, "k", all)!;
    expect(kept.length).toBeGreaterThan(0);
    expect(kept.length).toBeLessThan(8);
    expect(loadConversations(storage, "k")[0].id).toBe("c7");
  });

  it("keeps the largest set of newest chats that fits, not half of it", () => {
    const all = Array.from({ length: 8 }, (_, i) => conversation(`c${i}`, i));
    // Room for the seven newest, not for the eighth.
    const storage = memoryStorage({}, JSON.stringify(all.slice(1).reverse()).length);
    expect(saveConversations(storage, "k", all)).toHaveLength(7);
    expect(loadConversations(storage, "k").map((c) => c.id)).toEqual(["c7", "c6", "c5", "c4", "c3", "c2", "c1"]);
  });

  it("tells a failed write from a saved empty history", () => {
    const blocked = memoryStorage({ k: JSON.stringify([conversation("kept", 1)]) }, 0);
    expect(saveConversations(blocked, "k", [conversation("a", 2)])).toBeNull();
    expect(saveConversations(blocked, "k", [])).toBeNull();
    // Storage still holds what it held.
    expect(loadConversations(blocked, "k").map((c) => c.id)).toEqual(["kept"]);

    const storage = memoryStorage({ k: JSON.stringify([conversation("gone", 1)]) });
    expect(saveConversations(storage, "k", [])).toEqual([]);
    expect(loadConversations(storage, "k")).toEqual([]);
  });

  it("passes over a chat too big to fit and saves the older ones, deletions included", () => {
    const big = conversation("big", 3, [{ id: "m", role: "user", content: "x".repeat(500) }]);
    const older = conversation("older", 1);
    // Storage held [deleted, older]; "deleted" was deleted here and "big" is new.
    const storage = memoryStorage({ k: JSON.stringify([conversation("deleted", 2), older]) }, 300);
    expect(saveConversations(storage, "k", [big, older])).toEqual([older]);
    expect(loadConversations(storage, "k").map((c) => c.id)).toEqual(["older"]);

    // Nothing fits but the empty list: the deletion is still saved.
    const tight = memoryStorage({ k: JSON.stringify([conversation("deleted", 2)]) }, 2);
    expect(saveConversations(tight, "k", [big])).toEqual([]);
    expect(loadConversations(tight, "k")).toEqual([]);
  });
});

describe("deleted chats", () => {
  it("are recorded beside the history", () => {
    const storage = memoryStorage();
    expect(loadDeleted(storage, "openrag_chat_v2.history:1")).toEqual(new Set());
    saveDeleted(storage, "openrag_chat_v2.history:1", ["a", "b"]);
    expect(storage.data.get("openrag_chat_v2.deleted:1")).toBe('["a","b"]');
    expect(loadDeleted(storage, "openrag_chat_v2.history:1")).toEqual(new Set(["a", "b"]));
  });
});

describe("clearChatHistory", () => {
  it("removes every user's history, keeps other keys and bumps the epoch", () => {
    localStorage.setItem(historyKey(1), "[]");
    localStorage.setItem(historyKey(2), "[]");
    localStorage.setItem("openrag_chat_v2.deleted:1", '["a"]');
    localStorage.setItem("openrag_chat_v2.answering:tab", "1");
    localStorage.setItem("openrag_chat_v2.panel", "open");
    localStorage.setItem("openrag_token", "or-abc");
    const before = chatHistoryEpoch();

    clearChatHistory();

    expect(localStorage.getItem(historyKey(1))).toBeNull();
    expect(localStorage.getItem(historyKey(2))).toBeNull();
    expect(localStorage.getItem("openrag_chat_v2.deleted:1")).toBeNull();
    expect(localStorage.getItem("openrag_chat_v2.answering:tab")).toBeNull();
    expect(localStorage.getItem("openrag_chat_v2.panel")).toBe("open");
    expect(localStorage.getItem("openrag_token")).toBe("or-abc");
    expect(chatHistoryEpoch()).not.toBe(before);
    localStorage.clear();
  });

  it("changes the epoch another tab reads, through the shared marker", () => {
    const shared = new Map<string, string>();
    const otherTab = { getItem: (key: string) => shared.get(key) ?? null };
    const storage = {
      get length() {
        return shared.size;
      },
      key: (i: number) => [...shared.keys()][i] ?? null,
      removeItem: (key: string) => void shared.delete(key),
      setItem: (key: string, value: string) => void shared.set(key, value),
    };
    shared.set(historyKey(1), "[]");
    const before = chatHistoryEpoch(otherTab);
    const marker = shared.get(CHAT_HISTORY_CLEARED_KEY);

    clearChatHistory(storage);

    expect(shared.has(historyKey(1))).toBe(false);
    // Another tab has its own counter: only the shared marker tells it.
    expect(shared.get(CHAT_HISTORY_CLEARED_KEY)).toBeTruthy();
    expect(shared.get(CHAT_HISTORY_CLEARED_KEY)).not.toBe(marker);
    expect(chatHistoryEpoch(otherTab)).not.toBe(before);
  });

  it("writes the shared marker even when storage is full", () => {
    const shared = new Map<string, string>([[historyKey(1), "[]"]]);
    const storage = {
      get length() {
        return shared.size;
      },
      key: (i: number) => [...shared.keys()][i] ?? null,
      removeItem: (key: string) => void shared.delete(key),
      // Full while a chat is stored.
      setItem: (key: string, value: string) => {
        if (shared.has(historyKey(1))) throw new DOMException("full", "QuotaExceededError");
        shared.set(key, value);
      },
    };

    clearChatHistory(storage);

    expect(shared.has(historyKey(1))).toBe(false);
    expect(shared.get(CHAT_HISTORY_CLEARED_KEY)).toBeTruthy();
  });
});

describe("historyOf", () => {
  it("keeps only exchanges that produced an answer", () => {
    const messages: ChatMessage[] = [
      { id: "1", role: "user", content: "q1" },
      { id: "2", role: "assistant", content: "a1", status: "done" },
      { id: "3", role: "user", content: "q2" },
      { id: "4", role: "assistant", content: "", status: "error" },
      { id: "5", role: "user", content: "q3" },
      { id: "6", role: "assistant", content: "a3", status: "stopped" },
    ];
    expect(historyOf(messages)).toEqual([
      { role: "user", content: "q1" },
      { role: "assistant", content: "a1" },
      { role: "user", content: "q3" },
      { role: "assistant", content: "a3" },
    ]);
  });

  it("follows each compared model's own thread", () => {
    const messages: ChatMessage[] = [
      { id: "1", role: "user", content: "q1" },
      { id: "2", role: "assistant", content: "from a", status: "done", llmModel: "a" },
      { id: "3", role: "assistant", content: "from b", status: "done", llmModel: "b" },
      { id: "4", role: "user", content: "q2" },
      { id: "5", role: "assistant", content: "", status: "error", llmModel: "a" },
      { id: "6", role: "assistant", content: "b again", status: "done", llmModel: "b" },
    ];
    expect(answersAfter(messages, 0).map((m) => m.id)).toEqual(["2", "3"]);
    expect(historyOf(messages, "b")).toEqual([
      { role: "user", content: "q1" },
      { role: "assistant", content: "from b" },
      { role: "user", content: "q2" },
      { role: "assistant", content: "b again" },
    ]);
    // Model a failed on q2: its thread takes the answer that exists.
    expect(historyOf(messages, "a").map((t) => t.content)).toEqual(["q1", "from a", "q2", "b again"]);
    expect(historyOf(messages).map((t) => t.content)).toEqual(["q1", "from a", "q2", "b again"]);
  });
});

describe("questions about quoted passages", () => {
  const quote = (text: string, question = "") => ({ messageId: "a", text, question });

  it("puts each passage, as a Markdown quote, before what is asked about it", () => {
    const message = { content: "And overall?", quotes: [quote("One\n\ntwo", "Why?"), quote("Three")] };
    expect(promptOf(message)).toBe("> One\n>\n> two\n\nWhy?\n\n> Three\n\nAnd overall?");
    expect(askedText(message)).toBe("Why?\n\nAnd overall?");
    expect(promptOf({ content: "Plain" })).toBe("Plain");
  });

  it("keeps the passages in the history, and finds a chat by what was asked about them", () => {
    const messages: ChatMessage[] = [
      { id: "q", role: "user", content: "", quotes: [quote("One", "Why this?"), quote("Two", "And that?")] },
      { id: "r", role: "assistant", content: "Because.", status: "done" },
    ];
    expect(historyOf(messages)[0]).toEqual({ role: "user", content: "> One\n\nWhy this?\n\n> Two\n\nAnd that?" });
    expect(searchConversations([conversation("c", 1, messages)], "why this")).toHaveLength(1);
  });
});

describe("groupByDate", () => {
  it("buckets by recency", () => {
    const now = new Date(2026, 11, 15, 12);
    const day = 24 * 60 * 60 * 1000;
    const groups = groupByDate(
      [
        conversation("today", now.getTime() - 60_000),
        conversation("yesterday", now.getTime() - day),
        conversation("week", now.getTime() - 4 * day),
        conversation("month", now.getTime() - 20 * day),
        conversation("older", new Date(2026, 5, 3).getTime()),
        conversation("last-year", new Date(2025, 2, 3).getTime()),
      ],
      now,
    );
    expect(groups.map((g) => [g.label, g.items.map((c) => c.id)])).toEqual([
      ["Today", ["today"]],
      ["Yesterday", ["yesterday"]],
      ["Previous 7 days", ["week"]],
      ["Previous 30 days", ["month"]],
      ["June", ["older"]],
      ["March 2025", ["last-year"]],
    ]);
  });
});

describe("groupByDate by calendar day", () => {
  it("puts any time after yesterday's local midnight in Yesterday", () => {
    const now = new Date(2026, 10, 2, 12, 0);
    const justAfterMidnight = new Date(2026, 10, 1, 0, 30).getTime();
    expect(groupByDate([conversation("a", justAfterMidnight)], now)[0].label).toBe("Yesterday");
    const eightDaysAgo = new Date(2026, 9, 25, 23, 0).getTime();
    expect(groupByDate([conversation("b", eightDaysAgo)], now)[0].label).toBe("Previous 30 days");
  });
});

describe("mergeConversations", () => {
  const ask = (id: string, content: string): ChatMessage => ({ id, role: "user", content });

  it("keeps chats another tab saved when this tab has nothing new", () => {
    const a = conversation("a", 1);
    const base = syncBaseOf([a]);
    const theirs = conversation("a", 5, [ask("m", "later")]);
    const fresh = conversation("b", 6);
    expect(mergeConversations([theirs, fresh], [a], base)).toEqual([fresh, theirs]);
  });

  it("keeps this tab's changes and deletions", () => {
    const a = conversation("a", 1);
    const b = conversation("b", 2);
    const base = syncBaseOf([a, b]);
    const mine = conversation("a", 3, [ask("m", "mine")]);
    // b deleted here, a changed here; storage still has both as they were.
    expect(mergeConversations([a, b], [mine], base)).toEqual([mine]);
  });

  it("drops a chat another tab deleted unless this tab changed it", () => {
    const a = conversation("a", 1);
    const b = conversation("b", 2);
    const base = syncBaseOf([a, b]);
    const mineB = conversation("b", 4, [ask("m", "still here")]);
    expect(mergeConversations([], [a, mineB], base, new Set(), new Set(["a", "b"]))).toEqual([mineB]);
  });

  it("keeps a chat another tab wrote over without having seen it", () => {
    // Tabs A and B both read an empty history, then each saves its own chat: B's write drops A's.
    const mine = conversation("a", 1, [ask("m", "from A")]);
    const theirs = conversation("b", 2, [ask("n", "from B")]);
    const base = syncBaseOf([mine]);
    expect(mergeConversations([theirs], [mine], base)).toEqual([theirs, mine]);
  });

  it("doesn't bring back a deleted chat that a stale write saved again", () => {
    const stale = conversation("c", 1);
    expect(mergeConversations([stale], [], syncBaseOf([]), new Set(), new Set(["c"]))).toEqual([]);
  });

  it("lets a chat answering here give way to another tab's later edit or deletion, not to a stale copy", () => {
    const asked = conversation("a", 1, [ask("q", "question")]);
    const base = syncBaseOf([asked]);
    const answering = { ...asked, messages: [...asked.messages, { id: "r", role: "assistant" as const, content: "Par", status: "streaming" as const }] };
    const pinned = new Set(["a"]);
    // Edited in another tab (later updatedAt): its copy wins.
    const edited = conversation("a", 5, [ask("q2", "edited")]);
    expect(mergeConversations([edited], [answering], base, pinned)).toEqual([edited]);
    // A stale write of an older copy: this tab keeps answering.
    const stale = conversation("a", 1, []);
    expect(mergeConversations([stale], [answering], base, pinned)).toEqual([answering]);
    // Deleted there: gone here too.
    expect(mergeConversations([], [answering], base, pinned, new Set(["a"]))).toEqual([]);
    // Written over by a tab that never saw it: kept.
    expect(mergeConversations([], [answering], base, pinned)).toEqual([answering]);
  });

  it("takes the most recent copy when both tabs changed a chat, and this tab's while it answers unless edited later", () => {
    const a = conversation("a", 1);
    const base = syncBaseOf([a]);
    const mine = conversation("a", 3, [ask("m", "mine")]);
    const theirs = conversation("a", 4, [ask("t", "theirs")]);
    expect(mergeConversations([theirs], [mine], base)).toEqual([theirs]);
    const older = conversation("a", 2, [ask("t", "theirs")]);
    expect(mergeConversations([older], [mine], base, new Set(["a"]))).toEqual([mine]);
  });
});

describe("searchConversations", () => {
  const ask = (id: string, content: string): ChatMessage => ({ id, role: "user", content });
  const found = (search: string, ...messages: string[]) =>
    searchConversations([conversation("a", 1, messages.map((text, i) => ask(`${i}`, text)))], search);

  it("finds a message and cuts its text around the match", () => {
    const [{ excerpt }] = found("the OFFICE", "Hello", `${"x".repeat(50)} is the\n\noffice closed?`);
    expect(excerpt).toEqual({ before: "…is ", match: "the office", after: " closed?" });
  });

  it("gives no excerpt when the title matches", () => {
    const titled = { ...conversation("a", 1, [ask("q", "Budget (2026)")]), title: "Budget (2026)" };
    expect(searchConversations([titled], "(2026)")).toEqual([{ conversation: titled, excerpt: null }]);
  });

  it("finds nothing for blank text, and reads the search literally", () => {
    expect(found("  ", "Hello")).toEqual([]);
    expect(found(".*", "Hello")).toEqual([]);
  });
});
