import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  DEFAULT_CHAT_SETTINGS,
  normalizeChatSettings,
  apiPathOf,
  buildChatPayload,
  fetchSourceObjectUrl,
  parseSources,
  safeWebUrl,
  sourceLabel,
  sourceViewer,
  streamChatCompletion,
  takeSseEvents,
  type DocumentSource,
} from "./chat";
import { TOKEN_KEY } from "./client";

function sseResponse(parts: string[]): Response {
  const encoder = new TextEncoder();
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const part of parts) controller.enqueue(encoder.encode(part));
      controller.close();
    },
  });
  return new Response(body, { status: 200, headers: { "content-type": "text/event-stream" } });
}

const doc = (over: Partial<DocumentSource> = {}): DocumentSource => ({
  kind: "document",
  filename: "report.pdf",
  page: "3",
  chunkPath: "/extract/c1",
  filePath: "/static/c1",
  ...over,
});

describe("chat API helpers", () => {
  it("sends the workspace only when one is chosen", () => {
    const messages = [{ role: "user" as const, content: "hi" }];
    expect(buildChatPayload({ model: "openrag-all", messages }).metadata).toEqual({});
    expect(buildChatPayload({ model: "openrag-p", messages, workspace: "ws" })).toMatchObject({
      model: "openrag-p",
      stream: true,
      metadata: { workspace: "ws" },
    });
  });

  it("asks for another model on the answering endpoint only when one is chosen", () => {
    const messages = [{ role: "user" as const, content: "hi" }];
    expect(buildChatPayload({ model: "openrag-all", messages, llmModel: "glm-5.3" }).metadata).toEqual({
      llm_override: { model: "glm-5.3" },
    });
    expect(buildChatPayload({ model: "openrag-all", messages, llmModel: undefined }).metadata).toEqual({});
  });

  it("limits the question to the attached files, if any", () => {
    const messages = [{ role: "user" as const, content: "hi" }];
    expect(buildChatPayload({ model: "openrag-p", messages, attachments: ["a.pdf", "b.md"] }).metadata).toEqual({
      attachments: [{ id: "a.pdf" }, { id: "b.md" }],
    });
    expect(buildChatPayload({ model: "openrag-p", messages, attachments: [] }).metadata).toEqual({});
  });

  it("sends the tuned settings, and max_tokens only when set", () => {
    const messages = [{ role: "user" as const, content: "hi" }];
    const defaults = buildChatPayload({ model: "openrag-all", messages });
    expect(defaults).toMatchObject({ temperature: 0.2, top_p: 1, frequency_penalty: 0.4 });
    expect(defaults).not.toHaveProperty("max_tokens");
    const tuned = buildChatPayload({
      model: "openrag-all",
      messages,
      settings: { temperature: 0.8, topP: 0.9, frequencyPenalty: 0, maxTokens: 512 },
    });
    expect(tuned).toMatchObject({ temperature: 0.8, top_p: 0.9, frequency_penalty: 0, max_tokens: 512 });
  });

  it("normalizes stored settings into range", () => {
    expect(normalizeChatSettings(null)).toEqual(DEFAULT_CHAT_SETTINGS);
    expect(normalizeChatSettings({ temperature: 9, topP: -1, frequencyPenalty: "x", maxTokens: 0, extra: 1 })).toEqual({
      temperature: 2,
      topP: 0,
      frequencyPenalty: DEFAULT_CHAT_SETTINGS.frequencyPenalty,
      maxTokens: null,
    });
    expect(normalizeChatSettings({ maxTokens: "256" }).maxTokens).toBe(256);
    expect(normalizeChatSettings({ maxTokens: 2.5 }).maxTokens).toBeNull();
  });

  it("keeps only the path of a server-built URL", () => {
    expect(apiPathOf("http://internal:8080/extract/abc?x=1")).toBe("/extract/abc?x=1");
    expect(apiPathOf("/static/abc")).toBe("/static/abc");
    expect(apiPathOf("")).toBeNull();
    expect(apiPathOf(42)).toBeNull();
  });

  it("only links http(s) web URLs", () => {
    expect(safeWebUrl("https://example.com/a")).toBe("https://example.com/a");
    expect(safeWebUrl("javascript:alert(1)")).toBeNull();
    expect(safeWebUrl("not a url")).toBeNull();
  });

  it("reads nested and legacy flat source shapes and drops unusable entries", () => {
    const sources = parseSources([
      { source_type: "document", chunk: { filename: "a.pdf", page: 2 }, chunk_url: "http://h/extract/1", file_url: "http://h/static/1" },
      { filename: "b.txt", chunk_url: "http://h/extract/2" },
      { source_type: "web", url: "https://w.example/x", title: " Title ", snippet: "snip" },
      { source_type: "web", url: "ftp://nope" },
      { source_type: "document", chunk: { filename: "" }, chunk_url: "http://h/extract/3" },
      { source_type: "document", chunk: { filename: "c.pdf" } },
      "garbage",
    ]);
    expect(sources).toEqual([
      { kind: "document", filename: "a.pdf", page: "2", chunkPath: "/extract/1", filePath: "/static/1" },
      { kind: "document", filename: "b.txt", page: null, chunkPath: "/extract/2", filePath: null },
      { kind: "web", url: "https://w.example/x", title: "Title", snippet: "snip" },
    ]);
    expect(parseSources(null)).toEqual([]);
  });

  it("labels pages only for paged formats", () => {
    expect(sourceLabel(doc())).toBe("report.pdf (page 3)");
    expect(sourceLabel(doc({ filename: "notes.md" }))).toBe("notes.md");
    expect(sourceLabel({ kind: "web", url: "https://x.example/", title: "", snippet: "" })).toBe("https://x.example/");
  });

  it("shows the original when kept, else the passage", () => {
    expect(sourceViewer(doc())).toBe("pdf");
    expect(sourceViewer(doc({ filename: "pic.JPG" }))).toBe("image");
    expect(sourceViewer(doc({ filename: "a.mp3" }))).toBe("audio");
    expect(sourceViewer(doc({ filename: "a.mp4" }))).toBe("video");
    expect(sourceViewer(doc({ filename: "a.docx" }))).toBe("text");
    expect(sourceViewer(doc({ filePath: null }))).toBe("text");
  });

  it("splits SSE data events and keeps the unfinished tail", () => {
    const { events, rest } = takeSseEvents('data: {"a":1}\n\ndata: [DONE]\r\n\r\ndata: {"b"');
    expect(events).toEqual(['{"a":1}', "[DONE]"]);
    expect(rest).toBe('data: {"b"');
  });
});

describe("network calls", () => {
  const fetchMock = vi.fn();

  beforeEach(() => {
    vi.stubEnv("VITE_API_BASE_URL", "");
    vi.stubGlobal("fetch", fetchMock);
    fetchMock.mockReset();
    localStorage.clear();
  });

  afterEach(() => {
    vi.unstubAllEnvs();
    vi.unstubAllGlobals();
  });

  it("streams tokens split across reads and returns the cited sources", async () => {
    localStorage.setItem(TOKEN_KEY, "or-tok");
    const chunk = (content: string) => `data: ${JSON.stringify({ choices: [{ delta: { content } }] })}\n\n`;
    const final = `data: ${JSON.stringify({
      choices: [{ delta: {} }],
      extra: { cited_sources: [{ source_type: "document", chunk: { filename: "a.pdf", page: 1 }, chunk_url: "http://h/extract/1" }] },
    })}\n\n`;
    const whole = chunk("Hel") + chunk("lo") + final + "data: [DONE]\n\n";
    fetchMock.mockResolvedValue(sseResponse([whole.slice(0, 20), whole.slice(20, 55), whole.slice(55)]));

    const tokens: string[] = [];
    const result = await streamChatCompletion(
      { model: "openrag-all", messages: [{ role: "user", content: "q" }] },
      (t) => tokens.push(t),
    );

    expect(tokens.join("")).toBe("Hello");
    expect(result.content).toBe("Hello");
    expect(result.sources).toEqual([
      { kind: "document", filename: "a.pdf", page: "1", chunkPath: "/extract/1", filePath: null },
    ]);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("/v1/chat/completions");
    expect(init.headers.Authorization).toBe("Bearer or-tok");
    expect(result.truncated).toBe(false);
  });

  it("reports an answer the server cut off, with its text and sources", async () => {
    const chunk = `data: ${JSON.stringify({ choices: [{ delta: { content: "Part" } }] })}\n\n`;
    const final = `data: ${JSON.stringify({
      choices: [{ delta: {} }],
      extra: { cited_sources: [{ source_type: "web", url: "https://a.example/" }], truncated: true },
    })}\n\ndata: [DONE]\n\n`;
    fetchMock.mockResolvedValue(sseResponse([chunk + final]));
    const result = await streamChatCompletion({ model: "m", messages: [] }, () => undefined);
    expect(result).toMatchObject({ content: "Part", truncated: true, attachments: null });
    expect(result.sources).toHaveLength(1);
  });

  it("marks an answer incomplete when the stream closes before [DONE]", async () => {
    const chunk = `data: ${JSON.stringify({ choices: [{ delta: { content: "Half" } }] })}\n\n`;
    fetchMock.mockResolvedValue(sseResponse([chunk]));
    const result = await streamChatCompletion({ model: "m", messages: [] }, () => undefined);
    expect(result).toMatchObject({ content: "Half", truncated: true });

    fetchMock.mockResolvedValue(sseResponse([": keep-alive\n\n"]));
    await expect(streamChatCompletion({ model: "m", messages: [] }, () => undefined)).rejects.toThrow("interrupted");
  });

  it("reports which attached files the server searched", async () => {
    const final = `data: ${JSON.stringify({ choices: [], extra: { attachments: ["a.pdf", 3] } })}\n\ndata: [DONE]\n\n`;
    fetchMock.mockResolvedValue(sseResponse([final]));
    const result = await streamChatCompletion({ model: "m", messages: [] }, () => undefined);
    expect(result.attachments).toEqual(["a.pdf"]);
  });

  it("accepts extra sent as a JSON string by older servers", async () => {
    const final = `data: ${JSON.stringify({ choices: [], extra: JSON.stringify({ cited_sources: [{ source_type: "web", url: "https://a.example/" }] }) })}\n\ndata: [DONE]\n\n`;
    fetchMock.mockResolvedValue(sseResponse([final]));
    const result = await streamChatCompletion({ model: "m", messages: [] }, () => undefined);
    expect(result.sources).toEqual([{ kind: "web", url: "https://a.example/", title: "", snippet: "" }]);
  });

  it("raises an error the server sends mid-stream", async () => {
    const err = `data: ${JSON.stringify({ error: { message: "LLM down", code: "LLM_ERROR" } })}\n\ndata: [DONE]\n\n`;
    fetchMock.mockResolvedValue(sseResponse([err]));
    await expect(streamChatCompletion({ model: "m", messages: [] }, () => undefined)).rejects.toThrow("LLM down");
  });

  it("hands over the cited sources as they arrive, before the stream ends", async () => {
    const cited = `data: ${JSON.stringify({
      choices: [{ delta: { content: "Hi" } }],
      extra: { cited_sources: [{ source_type: "web", url: "https://a.example/" }] },
    })}\n\n`;
    const err = `data: ${JSON.stringify({ error: { message: "cut" } })}\n\n`;
    fetchMock.mockResolvedValue(sseResponse([cited, err]));
    const seen: unknown[] = [];
    const done = streamChatCompletion({ model: "m", messages: [] }, () => undefined, undefined, (s) => seen.push(s));
    await expect(done).rejects.toThrow("cut");
    expect(seen).toEqual([[{ kind: "web", url: "https://a.example/", title: "", snippet: "" }]]);
  });

  it("stops reading a stream that sends an error and stays open", async () => {
    const err = `data: ${JSON.stringify({ error: { message: "LLM down" } })}\n\n`;
    const cancel = vi.fn();
    const body = new ReadableStream<Uint8Array>({
      start: (controller) => controller.enqueue(new TextEncoder().encode(err)),
      cancel,
    });
    fetchMock.mockResolvedValue(new Response(body, { status: 200 }));
    await expect(streamChatCompletion({ model: "m", messages: [] }, () => undefined)).rejects.toThrow("LLM down");
    expect(cancel).toHaveBeenCalledTimes(1);
    expect(body.locked).toBe(false);
  });

  it("raises the HTTP error of a refused request", async () => {
    fetchMock.mockResolvedValue(new Response(JSON.stringify({ detail: "Partition not found" }), { status: 404 }));
    await expect(streamChatCompletion({ model: "m", messages: [] }, () => undefined)).rejects.toThrow(
      "Partition not found",
    );
  });

  it("fetches an original with the token on the request only and types it for the viewer", async () => {
    localStorage.setItem(TOKEN_KEY, "or-tok");
    fetchMock.mockResolvedValue({
      ok: true,
      status: 200,
      blob: async () => new Blob(["%PDF"], { type: "application/octet-stream" }),
    });
    const created = vi.fn((_blob: Blob) => "blob:x");
    const original = URL.createObjectURL;
    URL.createObjectURL = created;
    try {
      await expect(fetchSourceObjectUrl(doc())).resolves.toBe("blob:x");
    } finally {
      URL.createObjectURL = original;
    }

    expect(fetchMock.mock.calls[0][0]).toBe("/static/c1?token=or-tok");
    expect(created.mock.calls[0][0].type).toBe("application/pdf");
  });
});
