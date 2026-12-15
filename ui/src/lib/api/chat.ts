import { ApiError, apiUrl, request, TOKEN_KEY } from "./client";

// Every chat model is a partition, prefixed: `openrag-<partition>`, plus `openrag-all`.
export const PARTITION_PREFIX = "openrag-";
export const ALL_PARTITIONS_MODEL = `${PARTITION_PREFIX}all`;

export interface ChatTurn {
  role: "user" | "assistant";
  content: string;
}

/** Generation settings the user can tune; sent with every request. */
export interface ChatSettings {
  temperature: number;
  topP: number;
  frequencyPenalty: number;
  /** Output cap; null leaves it to the answering endpoint's default. */
  maxTokens: number | null;
}

export const DEFAULT_CHAT_SETTINGS: ChatSettings = {
  temperature: 0.2,
  topP: 1,
  frequencyPenalty: 0.4,
  maxTokens: null,
};

function clamp(value: unknown, min: number, max: number, fallback: number): number {
  const n = typeof value === "number" ? value : Number(value);
  return Number.isFinite(n) ? Math.min(max, Math.max(min, n)) : fallback;
}

/** Settings from storage or a form, every field in range, unknown keys dropped. */
export function normalizeChatSettings(raw: unknown): ChatSettings {
  const s = raw && typeof raw === "object" ? (raw as Record<string, unknown>) : {};
  const d = DEFAULT_CHAT_SETTINGS;
  const maxTokens = s.maxTokens === null || s.maxTokens === undefined || s.maxTokens === "" ? null : Number(s.maxTokens);
  return {
    temperature: clamp(s.temperature, 0, 2, d.temperature),
    topP: clamp(s.topP, 0, 1, d.topP),
    frequencyPenalty: clamp(s.frequencyPenalty, -2, 2, d.frequencyPenalty),
    maxTokens: maxTokens !== null && Number.isInteger(maxTokens) && maxTokens >= 1 ? maxTokens : null,
  };
}

export interface ChatCompletionRequest {
  model: string;
  messages: ChatTurn[];
  /** Workspace id inside the model's partition; the model must then name that partition. */
  workspace?: string;
  settings?: ChatSettings;
  /** Another model on the answering endpoint (`metadata.llm_override`); unset, the endpoint's own. */
  llmModel?: string;
  /** file_ids to answer from (`metadata.attachments`), all in the partition `model` names. */
  attachments?: string[];
}

export interface DocumentSource {
  kind: "document";
  filename: string;
  page: string | null;
  /** Same-origin API path of the chunk text (`/extract/<id>`). */
  chunkPath: string | null;
  /** Same-origin API path of the original file (`/static/<id>`), absent when the server keeps none. */
  filePath: string | null;
}

export interface WebSource {
  kind: "web";
  url: string;
  title: string;
  snippet: string;
}

export type ChatSource = DocumentSource | WebSource;

export interface StreamResult {
  content: string;
  sources: ChatSource[];
  /** The server cut the answer off (the upstream LLM failed mid-answer). */
  truncated: boolean;
  /** The attachments the server searched (`extra.attachments`); null when none were sent. */
  attachments: string[] | null;
}

/** List the chat models (partitions) the current user can query. */
export async function listChatModels(): Promise<string[]> {
  const body = await request<{ data?: unknown }>("/v1/models");
  const models = Array.isArray(body?.data) ? body.data : [];
  return models
    .map((model) => (model && typeof model === "object" ? (model as { id?: unknown }).id : undefined))
    .filter((id): id is string => typeof id === "string" && id.startsWith(PARTITION_PREFIX));
}

export function partitionOfModel(model: string): string {
  return model.startsWith(PARTITION_PREFIX) ? model.slice(PARTITION_PREFIX.length) : model;
}

export function buildChatPayload({
  model,
  messages,
  workspace,
  settings = DEFAULT_CHAT_SETTINGS,
  llmModel,
  attachments,
}: ChatCompletionRequest) {
  const metadata: Record<string, unknown> = {};
  if (workspace) metadata.workspace = workspace;
  // The server keeps the endpoint's URL and key and swaps only the model name.
  if (llmModel) metadata.llm_override = { model: llmModel };
  if (attachments?.length) metadata.attachments = attachments.map((id) => ({ id }));
  return {
    model,
    messages,
    temperature: settings.temperature,
    top_p: settings.topP,
    frequency_penalty: settings.frequencyPenalty,
    // Unset, the server fills it from the answering endpoint's budget.
    ...(settings.maxTokens ? { max_tokens: settings.maxTokens } : {}),
    stream: true,
    metadata,
  };
}

/**
 * Reduce an absolute or relative API URL to a same-origin path for `apiUrl`.
 * The server builds source URLs from the Host it was reached through, which is
 * not always the one the browser uses (a proxy, the dev server), so only the
 * path is trusted.
 */
export function apiPathOf(url: unknown): string | null {
  if (typeof url !== "string" || !url.trim()) return null;
  try {
    const parsed = new URL(url, "http://openrag.invalid");
    return `${parsed.pathname}${parsed.search}`;
  } catch {
    return null;
  }
}

/** An http(s) URL safe to render as a link, or null. */
export function safeWebUrl(url: unknown): string | null {
  if (typeof url !== "string") return null;
  try {
    const parsed = new URL(url.trim());
    return parsed.protocol === "http:" || parsed.protocol === "https:" ? parsed.href : null;
  } catch {
    return null;
  }
}

// A chunk's metadata is nested under `chunk`; older servers spread it across the entry.
function chunkField(source: Record<string, unknown>, key: string): unknown {
  const chunk = source.chunk;
  if (chunk && typeof chunk === "object" && key in (chunk as Record<string, unknown>)) {
    return (chunk as Record<string, unknown>)[key];
  }
  return source[key];
}

/** Normalize `extra.cited_sources` into typed sources, dropping entries the UI cannot show. */
export function parseSources(raw: unknown): ChatSource[] {
  if (!Array.isArray(raw)) return [];
  const sources: ChatSource[] = [];
  for (const entry of raw) {
    if (!entry || typeof entry !== "object") continue;
    const s = entry as Record<string, unknown>;
    if (s.source_type === "web") {
      const url = safeWebUrl(s.url);
      if (!url) continue;
      sources.push({
        kind: "web",
        url,
        title: typeof s.title === "string" ? s.title.trim() : "",
        snippet: typeof s.snippet === "string" ? s.snippet.trim() : "",
      });
      continue;
    }
    const filename = chunkField(s, "filename");
    if (typeof filename !== "string" || !filename.trim()) continue;
    const page = chunkField(s, "page");
    const pageLabel = page === null || page === undefined ? "" : String(page).trim();
    const chunkPath = apiPathOf(s.chunk_url);
    const filePath = apiPathOf(s.file_url);
    if (!chunkPath && !filePath) continue;
    sources.push({ kind: "document", filename: filename.trim(), page: pageLabel || null, chunkPath, filePath });
  }
  return sources;
}

const PAGED_SUFFIXES = new Set([".pdf", ".pptx", ".docx", ".doc", ".odp", ".odt"]);

export function fileSuffix(filename: string): string {
  const dot = filename.lastIndexOf(".");
  return dot > 0 ? filename.slice(dot).toLowerCase() : "";
}

export function sourceLabel(source: ChatSource): string {
  if (source.kind === "web") return source.title || source.url;
  const paged = PAGED_SUFFIXES.has(fileSuffix(source.filename)) && source.page;
  return paged ? `${source.filename} (page ${source.page})` : source.filename;
}

export type SourceViewer = "pdf" | "image" | "video" | "audio" | "text" | "web";

/** How the side panel shows a source: the original file when the server keeps one, else its passage. */
export function sourceViewer(source: ChatSource): SourceViewer {
  if (source.kind === "web") return "web";
  if (!source.filePath) return "text";
  switch (fileSuffix(source.filename)) {
    case ".pdf":
      return "pdf";
    case ".png":
    case ".jpg":
    case ".jpeg":
      return "image";
    case ".mp4":
      return "video";
    case ".mp3":
      return "audio";
    default:
      return "text";
  }
}

const VIEWER_MIME: Partial<Record<SourceViewer, Record<string, string>>> = {
  pdf: { ".pdf": "application/pdf" },
  image: { ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg" },
  video: { ".mp4": "video/mp4" },
  audio: { ".mp3": "audio/mpeg" },
};

function authHeaders(): Record<string, string> {
  const token = localStorage.getItem(TOKEN_KEY);
  return token ? { Authorization: `Bearer ${token}` } : {};
}

/** The passage of a chunk, from `/extract/<id>`. */
export async function fetchChunkText(chunkPath: string): Promise<string> {
  const body = await request<{ page_content?: unknown }>(chunkPath);
  return typeof body?.page_content === "string" ? body.page_content : "";
}

/**
 * Fetch an original file and return an object URL; the caller revokes it.
 * `/static` reads a bearer token only from `?token=` (an OIDC session uses its
 * cookie instead). The token goes on this one fetch only: the viewer loads the
 * object URL, so it never reaches the page's history or an iframe's address.
 */
export async function fetchSourceObjectUrl(source: DocumentSource, signal?: AbortSignal): Promise<string> {
  if (!source.filePath) throw new Error("This source has no original file.");
  const token = localStorage.getItem(TOKEN_KEY);
  let path = source.filePath;
  if (token) {
    const url = new URL(path, "http://openrag.invalid");
    url.searchParams.set("token", token);
    path = `${url.pathname}${url.search}`;
  }
  const res = await fetch(apiUrl(path), { credentials: "include", signal });
  if (!res.ok) {
    let body: unknown;
    try {
      body = await res.json();
    } catch {
      body = { detail: res.statusText };
    }
    throw new ApiError(res.status, body);
  }
  const blob = await res.blob();
  const viewer = sourceViewer(source);
  // The server may answer application/octet-stream: the browser would then
  // download a PDF instead of showing it.
  const type = VIEWER_MIME[viewer]?.[fileSuffix(source.filename)] ?? blob.type;
  return URL.createObjectURL(new Blob([blob], { type }));
}

/** Split an SSE buffer into complete `data:` payloads and the unfinished rest. */
export function takeSseEvents(buffer: string): { events: string[]; rest: string } {
  const normalized = buffer.replace(/\r\n/g, "\n");
  const blocks = normalized.split("\n\n");
  const rest = blocks.pop() ?? "";
  const events: string[] = [];
  for (const block of blocks) {
    const data = block
      .split("\n")
      .filter((line) => line.startsWith("data:"))
      .map((line) => line.slice(5).replace(/^ /, ""))
      .join("\n");
    if (data) events.push(data);
  }
  return { events, rest };
}

function extraOf(chunk: Record<string, unknown>): Record<string, unknown> | null {
  let extra = chunk.extra;
  // `extra` is an object; servers up to v2.2.2 sent it as a JSON string.
  if (typeof extra === "string") {
    try {
      extra = JSON.parse(extra);
    } catch {
      return null;
    }
  }
  return extra && typeof extra === "object" ? (extra as Record<string, unknown>) : null;
}

/**
 * Stream a chat completion. Calls `onToken` with each piece of the answer and
 * `onSources` with the cited sources as they arrive (a stopped answer keeps
 * them), and resolves with the full answer and its cited sources.
 */
export async function streamChatCompletion(
  req: ChatCompletionRequest,
  onToken: (token: string) => void,
  signal?: AbortSignal,
  onSources?: (sources: ChatSource[]) => void,
): Promise<StreamResult> {
  const res = await fetch(apiUrl("/v1/chat/completions"), {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "text/event-stream", ...authHeaders() },
    credentials: "include",
    body: JSON.stringify(buildChatPayload(req)),
    signal,
  });
  if (!res.ok || !res.body) {
    let body: unknown;
    try {
      body = await res.json();
    } catch {
      body = { detail: res.statusText };
    }
    throw new ApiError(res.status, body);
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let content = "";
  let sources: ChatSource[] = [];
  let truncated = false;
  let attachments: string[] | null = null;
  let done = false;

  const handle = (data: string) => {
    if (data === "[DONE]") {
      done = true;
      return;
    }
    let chunk: Record<string, unknown>;
    try {
      chunk = JSON.parse(data);
    } catch {
      return;
    }
    if (chunk.error && typeof chunk.error === "object") {
      throw new ApiError(500, { error: chunk.error });
    }
    const extra = extraOf(chunk);
    if (extra && "cited_sources" in extra) {
      sources = parseSources(extra.cited_sources);
      onSources?.(sources);
    }
    if (extra?.truncated === true) truncated = true;
    if (Array.isArray(extra?.attachments)) attachments = extra.attachments.filter((id): id is string => typeof id === "string");
    const choices = Array.isArray(chunk.choices) ? chunk.choices : [];
    const delta = (choices[0] as { delta?: { content?: unknown } } | undefined)?.delta?.content;
    if (typeof delta === "string" && delta) {
      content += delta;
      onToken(delta);
    }
  };

  let ended = false;
  try {
    while (!done) {
      const { value, done: streamDone } = await reader.read();
      if (value) buffer += decoder.decode(value, { stream: true });
      const { events, rest } = takeSseEvents(streamDone ? `${buffer}\n\n` : buffer);
      buffer = rest;
      for (const event of events) {
        handle(event);
        if (done) break;
      }
      if (streamDone) ended = true;
      if (ended) break;
    }
  } finally {
    // Stopped reading before the end ([DONE], an error event): release the response.
    if (!ended) await reader.cancel().catch(() => undefined);
    reader.releaseLock();
  }
  // Closed before [DONE]: whatever arrived is only part of the answer.
  if (!done && !content) throw new ApiError(502, { detail: "The answer was interrupted." });
  if (!done) truncated = true;
  return { content, sources, truncated, attachments };
}
