import {
  useCallback,
  useEffect,
  useEffectEvent,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type FormEvent,
  type KeyboardEvent,
  type RefObject,
} from "react";
import { useQuery } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import {
  ArrowDown,
  ArrowUp,
  Check,
  Columns2,
  Copy,
  Database,
  FileText,
  FolderOpen,
  Globe,
  Lock,
  PanelLeft,
  Pencil,
  RotateCcw,
  Search,
  SlidersHorizontal,
  SquarePen,
  Square,
  Trash2,
  TriangleAlert,
  X,
} from "lucide-react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { useSidebar } from "@/components/ui/sidebar";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { Markdown, StreamingMarkdown } from "@/components/chat/markdown";
import { AttachMenu, AttachmentChips } from "@/components/chat/attach-menu";
import { LlmVendorLogo, ModelMenu, type LlmVendor } from "@/components/chat/model-menu";
import { ScopeMenu } from "@/components/chat/scope-menu";
import { ErrorNote, SourcePanel, errorMessage } from "@/components/chat/source-panel";
import { ApiError } from "@/lib/api/client";
import {
  ALL_PARTITIONS_MODEL,
  DEFAULT_CHAT_SETTINGS,
  PARTITION_PREFIX,
  normalizeChatSettings,
  listChatModels,
  partitionOfModel,
  sourceLabel,
  streamChatCompletion,
  type ChatCompletionRequest,
  type ChatSettings,
  type ChatSource,
} from "@/lib/api/chat";
import { IMPLEMENTATION_KEY, listModelEndpoints, validateStoredModelEndpoint } from "@/lib/api/models";
import { getPartitionConfig } from "@/lib/api/partitions";
import { listWorkspaces } from "@/lib/api/workspaces";
import { useAuth } from "@/lib/auth";
import {
  ANSWERING_HEARTBEAT_MS,
  CHAT_HISTORY_CLEARED_KEY,
  MAX_CONVERSATIONS,
  NO_WORKSPACE,
  TAB_ID,
  chatHistoryEpoch,
  groupByDate,
  historyKey,
  historyOf,
  isAnswering,
  loadConversations,
  loadDeleted,
  markAnswering,
  mergeConversations,
  newId,
  sameSyncBase,
  saveConversations,
  saveDeleted,
  syncBaseOf,
  titleFrom,
  unmarkAnswering,
  type ChatAttachment,
  type ChatMessage,
  type Conversation,
  type SyncBase,
} from "@/lib/chat-history";
import { cn } from "@/lib/utils";

const SETTINGS_KEY = "openrag_chat_v2.settings";
const SOURCE_WIDTH_KEY = "openrag_chat_v2.source_width";
const AVATAR_SRC = `${import.meta.env.BASE_URL}logo-openrag-crimson.svg`;
const SOURCES_SHOWN = 6;
const SAVE_DELAY_MS = 400;
const SAVE_MAX_WAIT_MS = 3_000;

interface WorkspaceOption {
  value: string;
  label: string;
  partition: string;
  workspaceId: string;
  createdAt: string | null;
}

function workspaceValue(partition: string, workspaceId: string): string {
  return JSON.stringify([partition, workspaceId]);
}

function scopeName(model: string): string {
  return model === ALL_PARTITIONS_MODEL ? "All partitions" : partitionOfModel(model);
}

function useMediaQuery(query: string): boolean {
  const [matches, setMatches] = useState(() => typeof window !== "undefined" && window.matchMedia(query).matches);
  useEffect(() => {
    const mql = window.matchMedia(query);
    const onChange = () => setMatches(mql.matches);
    onChange();
    mql.addEventListener("change", onChange);
    return () => mql.removeEventListener("change", onChange);
  }, [query]);
  return matches;
}

/** The workspaces of the chat's partitions; under all partitions, only once `wanted` (one request each). */
function useWorkspaceOptions(model: string, models: string[], wanted: boolean) {
  const partitions = useMemo(() => {
    if (!model) return [];
    if (model === ALL_PARTITIONS_MODEL) {
      return models.filter((m) => m !== ALL_PARTITIONS_MODEL).map(partitionOfModel);
    }
    return [partitionOfModel(model)];
  }, [model, models]);

  return useQuery({
    queryKey: ["chat-v2", "workspaces", partitions],
    enabled: partitions.length > 0 && (model !== ALL_PARTITIONS_MODEL || wanted),
    staleTime: 60_000,
    queryFn: async () => {
      const results = await Promise.allSettled(partitions.map((p) => listWorkspaces(p)));
      const options: WorkspaceOption[] = [];
      const failed: string[] = [];
      results.forEach((result, index) => {
        const partition = partitions[index];
        if (result.status === "rejected") {
          // A partition named before names were restricted can't hold workspaces: its routes answer 400.
          if (!(result.reason instanceof ApiError && result.reason.status === 400)) failed.push(partition);
          return;
        }
        for (const ws of result.value.workspaces ?? []) {
          if (!ws?.workspace_id) continue;
          const name = (ws.display_name ?? "").replace(/\s+/g, " ").trim() || ws.workspace_id;
          options.push({
            value: workspaceValue(partition, ws.workspace_id),
            label: model === ALL_PARTITIONS_MODEL ? `${name} — ${partition}` : name,
            partition,
            workspaceId: ws.workspace_id,
            createdAt: ws.created_at ?? null,
          });
        }
      });
      options.sort((a, b) => a.label.localeCompare(b.label));
      return { options, failed };
    },
  });
}

function loadSettings(): ChatSettings {
  try {
    return normalizeChatSettings(JSON.parse(localStorage.getItem(SETTINGS_KEY) ?? "null"));
  } catch {
    return DEFAULT_CHAT_SETTINGS;
  }
}

function loadSourceWidth(): number | null {
  try {
    const n = Number(localStorage.getItem(SOURCE_WIDTH_KEY));
    return Number.isFinite(n) && n > 0 ? n : null;
  } catch {
    return null;
  }
}

/** Remember a preference; when storage is full or blocked it only lasts this visit. */
function persist(key: string, value: string | null) {
  try {
    if (value === null) localStorage.removeItem(key);
    else localStorage.setItem(key, value);
  } catch {
    // Kept in memory only.
  }
}

interface AnsweringLlm {
  /** Endpoint (preset) name. */
  name: string;
  /** Model served behind it; null when unknown (endpoints are admin-only). */
  model: string | null;
  detail: string;
  /** Not resolved: nothing to record on the answer. */
  unknown?: boolean;
  /** Its client sends another model when asked (`llm_override`): native Ollama does not. */
  overridable?: boolean;
  /** Its client (`implementation`), when the endpoint is known (admins). */
  vendor?: LlmVendor | null;
}

/**
 * The LLM endpoint the server will answer with, resolved as ChatService does:
 * the partition's own `chat_llm` when the request names one partition that
 * sets it, else the default endpoint. Endpoint names are admin-only: others
 * see "Default LLM" for the default.
 */
function useAnsweringLlm(model: string, workspacePartition: string | null, isAdmin: boolean): AnsweringLlm | null {
  const partition = workspacePartition ?? (model && model !== ALL_PARTITIONS_MODEL ? partitionOfModel(model) : null);
  const configQuery = useQuery({
    queryKey: ["chat-v2", "partition-config", partition],
    enabled: !!partition,
    staleTime: 60_000,
    retry: false,
    queryFn: () => getPartitionConfig(partition!),
  });
  const endpointsQuery = useQuery({
    queryKey: ["chat-v2", "llm-endpoints"],
    enabled: isAdmin,
    staleTime: 60_000,
    retry: false,
    queryFn: () => listModelEndpoints("llm"),
  });
  if (!model || (partition && configQuery.isLoading)) return null;
  // Unreadable partition config: its chat_llm may name another endpoint, so don't claim the default.
  if (partition && configQuery.isError)
    return { name: "Unknown LLM", model: null, detail: `Could not read the LLM endpoint of partition ${partition}`, unknown: true };
  // The cache outlives a sign-out: an admin's endpoints must not reach the next, non-admin user.
  const endpoints = isAdmin ? (endpointsQuery.data ?? []) : [];
  const named = configQuery.data?.chat_llm ?? null;
  const endpoint = named ? endpoints.find((e) => e.name === named) : endpoints.find((e) => e.is_default);
  const served = endpoint?.model_name || null;
  const implementation = endpoint?.extra?.[IMPLEMENTATION_KEY];
  // No `implementation`: the server's default LLM client, vLLM's OpenAI-compatible one.
  const vendor: LlmVendor | null = !endpoint ? null : implementation === "ollama" ? "ollama" : !implementation || implementation === "vllm" ? "vllm" : null;
  const overridable = !!endpoint && implementation !== "ollama";
  if (named) return { name: named, model: served, detail: `LLM endpoint set on partition ${partition}`, overridable, vendor };
  if (endpoint) return { name: endpoint.name, model: served, detail: "Default LLM endpoint", overridable, vendor };
  return { name: "Default LLM", model: null, detail: "The default LLM endpoint answers" };
}

/**
 * The models the answering endpoint serves, and the one picked among them.
 * Admins only: listing them probes the endpoint, an admin route. A pick holds
 * for the endpoint it was made on; another endpoint answers with its own model.
 */
function useLlmModelChoice(llm: AnsweringLlm | null, isAdmin: boolean) {
  const [choice, setChoice] = useState<{ endpoint: string; model: string } | null>(null);
  const [compareChoice, setCompareChoice] = useState<{ endpoint: string; model: string } | null>(null);
  // Only an endpoint whose client honours the override offers other models.
  const endpoint = llm?.model && llm.overridable ? llm.name : null;
  const servedQuery = useQuery({
    queryKey: ["chat-v2", "llm-served", endpoint],
    enabled: isAdmin && !!endpoint,
    staleTime: 5 * 60_000,
    retry: false,
    queryFn: () => validateStoredModelEndpoint("llm", endpoint!),
  });
  const own = isAdmin ? (llm?.model ?? null) : null;
  const served = servedQuery.data?.models_served;
  const models = useMemo(() => (own ? [own, ...(served ?? []).filter((m) => m !== own)] : []), [own, served]);
  const valid = (c: { endpoint: string; model: string } | null) =>
    c && c.endpoint === endpoint && models.includes(c.model) ? c.model : null;
  const picked = valid(choice);
  const chosen = picked !== own ? picked : null;
  // A second model answers beside the first; never the same one twice.
  const compared = valid(compareChoice);
  const compare = compared !== (picked ?? own) ? compared : null;
  const choose = useCallback((model: string) => endpoint && setChoice({ endpoint, model }), [endpoint]);
  const setCompare = useCallback(
    (model: string | null) => setCompareChoice(model && endpoint ? { endpoint, model } : null),
    [endpoint],
  );
  return { models, chosen, choose, compare, setCompare };
}

/** The chat page; it stays mounted on the other pages (`visible` false), so its answers keep streaming. */
export default function ChatPage({ visible = true }: { visible?: boolean }) {
  const { user, isAdmin } = useAuth();
  const storageKey = historyKey(user?.id);
  // Keyed by user: a different user never sees, or overwrites, another's history.
  return (
    <ChatView
      key={storageKey}
      storageKey={storageKey}
      userName={user?.display_name ?? null}
      isAdmin={isAdmin}
      visible={visible}
    />
  );
}

function ChatView({
  storageKey,
  userName,
  isAdmin,
  visible,
}: {
  storageKey: string;
  userName: string | null;
  isAdmin: boolean;
  visible: boolean;
}) {
  const navigate = useNavigate();
  // A chat another tab is answering stays "answering" here; one left mid-answer is settled.
  const [initialConversations] = useState<Conversation[]>(() =>
    loadConversations(localStorage, storageKey, (tab, chat) => isAnswering(tab, chat)),
  );
  const [conversations, setConversations] = useState<Conversation[]>(initialConversations);
  const [activeId, setActiveId] = useState<string | null>(null);
  const [draftModel, setDraftModel] = useState("");
  const [draftWorkspace, setDraftWorkspace] = useState(NO_WORKSPACE);
  const [input, setInput] = useState("");
  const [attachments, setAttachments] = useState<ChatAttachment[]>([]);
  const [openSource, setOpenSource] = useState<{ messageId: string; index: number } | null>(null);
  const [editing, setEditing] = useState<{ messageId: string; text: string } | null>(null);
  const [search, setSearch] = useState("");
  const [workspacesWanted, setWorkspacesWanted] = useState(false);
  const isWide = useMediaQuery("(min-width: 1024px)");
  // Room for the chat list, the conversation and an open source side by side.
  const roomy = useMediaQuery("(min-width: 1800px)");
  // Open on every visit where it fits beside the conversation; on a narrow screen it would cover it.
  const [historyOpen, setHistoryOpen] = useState(() => window.matchMedia("(min-width: 1024px)").matches);
  const [atBottom, setAtBottom] = useState(true);
  const [settings, setSettings] = useState<ChatSettings>(loadSettings);
  const [sourceWidth, setSourceWidth] = useState<number | null>(loadSourceWidth);

  const controllers = useRef(new Map<string, AbortController>());
  const scrollRef = useRef<HTMLDivElement>(null);
  const stickToBottom = useRef(true);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const latest = useRef(conversations);
  // Read by sync only, which runs after commit.
  useLayoutEffect(() => {
    latest.current = conversations;
  }, [conversations]);
  // Which chat is open, and whether the page is shown, when an answer finishes: read after the fact.
  const activeIdRef = useRef(activeId);
  const visibleRef = useRef(visible);
  useLayoutEffect(() => {
    activeIdRef.current = activeId;
    visibleRef.current = visible;
  }, [activeId, visible]);
  // Signing out clears the history while this page is still mounted: never write it back.
  const epoch = useRef(chatHistoryEpoch());
  const canSave = () => chatHistoryEpoch() === epoch.current;
  // What this tab last read from or wrote to storage; built on first use.
  const synced = useRef<SyncBase | null>(null);
  const warnedFull = useRef(false);
  const lastSave = useRef(0);
  // A send waiting on the workspace check: a second Enter must not send twice.
  const sending = useRef(false);

  /**
   * Merge this tab's chats with the ones other tabs saved meanwhile, show the
   * result and, with `write`, save it. A tab with nothing new writes nothing.
   */
  const sync = useEffectEvent((write: boolean) => {
    if (!canSave()) return;
    const base = (synced.current ??= syncBaseOf(initialConversations));
    if (write) lastSave.current = Date.now();
    const stored = loadConversations(localStorage, storageKey, (tab, chat) => isAnswering(tab, chat));
    const deleted = loadDeleted(localStorage, storageKey);
    const merged = mergeConversations(stored, latest.current, base, new Set(controllers.current.keys()), deleted);
    // Changed or deleted in another tab while answering here: that tab's version won, so this answer stops.
    const mine = new Map(latest.current.map((c) => [c.id, c]));
    const kept = new Map(merged.map((c) => [c.id, c]));
    for (const [id, controller] of controllers.current) if (kept.get(id) !== mine.get(id)) controller.abort();
    const mergedBase = syncBaseOf(merged);
    // The base is what storage holds: a change not written yet stays a change.
    let nextBase = syncBaseOf(stored);
    if (write && !sameSyncBase(mergedBase, nextBase)) {
      // Deleted here: recorded, so tabs still holding them drop them. One back (undo) is no longer deleted.
      const mergedIds = new Set(merged.map((c) => c.id));
      const localIds = new Set(latest.current.map((c) => c.id));
      const ids = [...deleted, ...[...base.keys()].filter((id) => !localIds.has(id) && !deleted.has(id))];
      const stillDeleted = ids.filter((id) => !mergedIds.has(id));
      if (stillDeleted.length !== deleted.size || stillDeleted.some((id) => !deleted.has(id)))
        saveDeleted(localStorage, storageKey, stillDeleted);
      const saved = saveConversations(localStorage, storageKey, merged);
      // Past the cap the oldest go on purpose; past the quota they stay on this page.
      const fits = Math.min(merged.length, MAX_CONVERSATIONS);
      // Nothing written: storage, hence the base, still holds what it held.
      if (saved !== null) nextBase = syncBaseOf(saved);
      if ((saved === null || saved.length < fits) && !warnedFull.current) {
        warnedFull.current = true;
        toast.error(
          saved === null
            ? "Your chats could not be saved: browser storage is full or blocked. They are kept on this page only, until it is closed."
            : "Browser storage is full: some chats are kept on this page only, until it is closed.",
        );
      }
    }
    synced.current = nextBase;
    if (!sameSyncBase(mergedBase, syncBaseOf(latest.current))) {
      latest.current = merged;
      setConversations(merged);
    }
  });

  const active = conversations.find((c) => c.id === activeId) ?? null;
  const messages = useMemo(() => active?.messages ?? [], [active]);
  const model = active?.model ?? draftModel;
  const workspace = active?.workspace ?? draftWorkspace;
  // As in Chainlit, the scope is fixed once the conversation starts.
  const locked = !!active;

  const modelsQuery = useQuery({ queryKey: ["chat-v2", "models"], queryFn: listChatModels, staleTime: 60_000 });
  const models = useMemo(() => modelsQuery.data ?? [], [modelsQuery.data]);
  const workspacesQuery = useWorkspaceOptions(model, models, workspacesWanted || workspace !== NO_WORKSPACE);
  const workspaceOptions = workspacesQuery.data?.options ?? [];
  // A started chat keeps its own workspace: one created again under the same id is not it.
  const selectedWorkspace =
    workspaceOptions.find(
      (o) => o.value === workspace && (active?.workspaceCreatedAt === undefined || o.createdAt === active.workspaceCreatedAt),
    ) ?? null;
  const streaming = messages.some((m) => m.status === "streaming");
  // Answered in another tab: this one leaves the chat alone until it is done.
  const elsewhere = messages.some((m) => m.status === "streaming" && m.tab !== TAB_ID);
  // The partitions the chat can search: the documents to attach come from them.
  const searchable = useMemo(
    () =>
      model === ALL_PARTITIONS_MODEL
        ? models.filter((m) => m !== ALL_PARTITIONS_MODEL).map(partitionOfModel)
        : model
          ? [partitionOfModel(model)]
          : [],
    [model, models],
  );
  // Attached documents query their own partition: its LLM endpoint answers.
  const attached = attachments.filter((a) => searchable.includes(a.partition));
  const answeringLlm = useAnsweringLlm(model, selectedWorkspace?.partition ?? attached[0]?.partition ?? null, isAdmin);
  const {
    models: llmModels,
    chosen: chosenLlmModel,
    choose: chooseLlmModel,
    compare: compareLlmModel,
    setCompare: setCompareLlmModel,
  } = useLlmModelChoice(answeringLlm, isAdmin);

  // Default a new chat to all partitions, as Chainlit's default profile does.
  useEffect(() => {
    if (!models.length) return;
    if (!draftModel || !models.includes(draftModel)) {
      setDraftModel(models.includes(ALL_PARTITIONS_MODEL) ? ALL_PARTITIONS_MODEL : models[0]);
    }
  }, [models, draftModel]);

  // Save shortly after the last change: streaming changes the history on every
  // token. During a long answer, still at least every SAVE_MAX_WAIT_MS.
  useEffect(() => {
    const delay = Math.min(SAVE_DELAY_MS, Math.max(0, lastSave.current + SAVE_MAX_WAIT_MS - Date.now()));
    const timer = window.setTimeout(() => sync(true), delay);
    return () => window.clearTimeout(timer);
  }, [storageKey, conversations]);

  // Closed, reloaded or sent to the background: save now, the timer may never fire.
  useEffect(() => {
    const save = () => sync(true);
    const onVisibility = () => {
      if (document.visibilityState === "hidden") save();
    };
    window.addEventListener("pagehide", save);
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      window.removeEventListener("pagehide", save);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, []);

  useEffect(() => {
    const running = controllers.current;
    return () => {
      for (const controller of running.values()) controller.abort();
      sync(true);
    };
  }, [storageKey]);

  // Another tab saved chats: show them. Signed out in another tab: drop the chats
  // this tab holds (the sign-out then unmounts this view).
  useEffect(() => {
    const onStorage = (event: StorageEvent) => {
      if (canSave()) {
        if (event.key === storageKey) sync(false);
      } else if (event.key === CHAT_HISTORY_CLEARED_KEY || event.key === null) {
        for (const controller of controllers.current.values()) controller.abort();
        setConversations([]);
        setActiveId(null);
        setOpenSource(null);
      }
    };
    window.addEventListener("storage", onStorage);
    return () => window.removeEventListener("storage", onStorage);
  }, [storageKey]);

  // While this tab answers, other tabs show those chats as answering, not stopped.
  const answeringHere = conversations
    .filter((c) => c.messages.some((m) => m.status === "streaming" && m.tab === TAB_ID))
    .map((c) => c.id)
    .join(" ");
  useEffect(() => {
    if (!answeringHere) return;
    const chats = answeringHere.split(" ");
    markAnswering(chats);
    const timer = window.setInterval(() => markAnswering(chats), ANSWERING_HEARTBEAT_MS);
    const onHide = () => unmarkAnswering();
    window.addEventListener("pagehide", onHide);
    return () => {
      window.clearInterval(timer);
      window.removeEventListener("pagehide", onHide);
      unmarkAnswering();
    };
  }, [answeringHere]);

  // Another tab is answering: once it stops marking (closed, crashed), its answer is settled here.
  const answeringElsewhere = conversations.some((c) =>
    c.messages.some((m) => m.status === "streaming" && m.tab !== TAB_ID),
  );
  useEffect(() => {
    if (!answeringElsewhere) return;
    const timer = window.setInterval(() => sync(false), ANSWERING_HEARTBEAT_MS);
    return () => window.clearInterval(timer);
  }, [answeringElsewhere]);

  useEffect(() => persist(SETTINGS_KEY, JSON.stringify(settings)), [settings]);

  useEffect(() => persist(SOURCE_WIDTH_KEY, sourceWidth === null ? null : String(sourceWidth)), [sourceWidth]);

  useLayoutEffect(() => {
    const el = scrollRef.current;
    if (el && stickToBottom.current) el.scrollTop = el.scrollHeight;
  }, [messages]);

  useEffect(() => {
    stickToBottom.current = true;
    setAtBottom(true);
    setOpenSource(null);
    setEditing(null);
  }, [activeId]);

  const onScroll = () => {
    const el = scrollRef.current;
    if (!el) return;
    const bottom = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
    stickToBottom.current = bottom;
    setAtBottom(bottom);
  };

  const scrollToBottom = () => {
    const el = scrollRef.current;
    if (!el) return;
    stickToBottom.current = true;
    el.scrollTo({ top: el.scrollHeight, behavior: "smooth" });
  };

  const patchMessage = useCallback(
    (conversationId: string, messageId: string, patch: (m: ChatMessage) => Partial<ChatMessage>) => {
      setConversations((prev) =>
        prev.map((c) =>
          c.id !== conversationId
            ? c
            : { ...c, messages: c.messages.map((m) => (m.id === messageId ? { ...m, ...patch(m) } : m)) },
        ),
      );
    },
    [],
  );

  /** Start a new chat; from the shortcut, the message being typed is kept. */
  // Overlays take focus when they open and give it back when they close.
  const sourceOpener = useRef<HTMLElement | null>(null);
  const historyToggle = useRef<HTMLButtonElement>(null);
  const historySearch = useRef<HTMLInputElement>(null);
  const refocusToggle = useRef(false);

  const openSourceAt = (messageId: string, index: number) => {
    if (!openSource) sourceOpener.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    setOpenSource({ messageId, index });
  };
  const closeSource = () => {
    setOpenSource(null);
    const opener = sourceOpener.current;
    sourceOpener.current = null;
    if (opener?.isConnected) window.setTimeout(() => opener.focus(), 0);
  };
  const closeHistory = () => {
    setHistoryOpen(false);
    refocusToggle.current = !isWide;
  };

  /**
   * Start a new chat, on the default scope. From the shortcut, the message
   * being typed moves to it with its scope and documents.
   */
  const newChat = useCallback(
    (keepDraft = false) => {
      setActiveId(null);
      if (keepDraft) {
        setDraftModel(model);
        setDraftWorkspace(workspace);
      } else {
        setInput("");
        setAttachments([]);
        setDraftModel(models.includes(ALL_PARTITIONS_MODEL) ? ALL_PARTITIONS_MODEL : (models[0] ?? ""));
        setDraftWorkspace(NO_WORKSPACE);
      }
      if (!isWide) setHistoryOpen(false);
      window.setTimeout(() => inputRef.current?.focus(), 0);
    },
    [isWide, models, model, workspace],
  );

  const onKey = useEffectEvent((event: globalThis.KeyboardEvent) => {
    if (!visible) return;
    if ((event.ctrlKey || event.metaKey) && event.shiftKey && event.key.toLowerCase() === "o") {
      // An edit under way stays, and the browser keeps the key; a message being typed moves to the new chat.
      if (editing) return;
      event.preventDefault();
      newChat(true);
      return;
    }
    if (event.key !== "Escape" || event.defaultPrevented) return;
    // Escape belongs to a menu, a field or the edit box first; the chat list's search closes the list.
    const target = event.target instanceof Element ? event.target : null;
    if (target?.closest("[data-radix-popper-content-wrapper], [role=dialog]")) return;
    if (historyOpen && !isWide && target?.closest("[data-chat-list]")) closeHistory();
    else if (target?.closest("input, textarea, select, [contenteditable]")) return;
    else if (openSource) closeSource();
    else if (historyOpen && !isWide) closeHistory();
  });
  useEffect(() => {
    const listener = (event: globalThis.KeyboardEvent) => onKey(event);
    window.addEventListener("keydown", listener);
    return () => window.removeEventListener("keydown", listener);
  }, []);

  /** Stream the answers of one turn side by side; one Stop aborts them all. */
  const streamAnswers = async (
    id: string,
    jobs: { answer: ChatMessage; request: ChatCompletionRequest; attached: ChatAttachment[] }[],
  ) => {
    const controller = new AbortController();
    controllers.current.set(id, controller);
    let failed = false;
    try {
      await Promise.all(
        jobs.map(async ({ answer, request, attached: files }) => {
          // Cited before a Stop: the stopped answer keeps them.
          let cited: ChatSource[] | null = null;
          try {
            const result = await streamChatCompletion(
              request,
              (token) => patchMessage(id, answer.id, (m) => ({ content: m.content + token })),
              controller.signal,
              (sources) => {
                cited = sources;
              },
            );
            const searched = result.attachments;
            const unsearched = searched ? files.filter((f) => !searched.includes(f.fileId)).map((f) => f.filename) : [];
            patchMessage(id, answer.id, () => ({
              content: result.content,
              sources: result.sources,
              status: "done",
              tab: undefined,
              truncated: result.truncated || undefined,
              unsearched: unsearched.length ? unsearched : undefined,
            }));
          } catch (error) {
            if (controller.signal.aborted)
              patchMessage(id, answer.id, () => ({ status: "stopped", tab: undefined, ...(cited ? { sources: cited } : {}) }));
            else {
              failed = true;
              patchMessage(id, answer.id, () => ({ status: "error", error: errorMessage(error), tab: undefined }));
            }
          }
        }),
      );
    } finally {
      if (controllers.current.get(id) === controller) controllers.current.delete(id);
      // Finished out of sight (another page, another chat): say so, with a way back.
      if (!controller.signal.aborted && !(visibleRef.current && activeIdRef.current === id)) {
        const title = latest.current.find((c) => c.id === id)?.title ?? "Chat";
        const open = {
          label: "Open",
          onClick: () => {
            setActiveId(id);
            navigate("/chat");
          },
        };
        if (failed) toast.error(`The answer failed: ${title}`, { action: open });
        else toast.success(`Answer ready: ${title}`, { action: open });
      }
      // Back to the box, unless the reader went elsewhere (another chat, an edit).
      const focused = document.activeElement;
      const composer = inputRef.current;
      if (
        visibleRef.current &&
        activeIdRef.current === id &&
        composer &&
        (!focused || focused === document.body || composer.form?.contains(focused))
      )
        composer.focus();
    }
  };

  /** Why the chat's workspace can't be searched now, or null when it can. */
  const workspaceProblem = (): string | null => {
    if (workspace === NO_WORKSPACE || selectedWorkspace) return null;
    return workspacesQuery.isLoading || workspacesQuery.isFetching
      ? "The chat's workspace is still loading. Try again in a moment."
      : workspacesQuery.isError
        ? "The chat's workspace could not be loaded. Try again in a moment."
        : "The selected workspace is no longer available. Start a new chat.";
  };

  /**
   * The chat's workspace, checked against the server just before a question:
   * the list may be up to a minute old, and one deleted and created again
   * under the same id since is another workspace. A check that fails lets the
   * question go (the server still refuses a workspace that is gone).
   */
  const confirmWorkspace = async (): Promise<string | null> => {
    const problem = workspaceProblem();
    if (problem || !selectedWorkspace) return problem;
    const expected = active && active.workspaceCreatedAt !== undefined ? active.workspaceCreatedAt : selectedWorkspace.createdAt;
    try {
      const { workspaces } = await listWorkspaces(selectedWorkspace.partition);
      const current = (workspaces ?? []).find((w) => w?.workspace_id === selectedWorkspace.workspaceId);
      if (current && (current.created_at ?? null) === expected) return null;
    } catch {
      return null;
    }
    void workspacesQuery.refetch();
    return "The selected workspace is no longer available. Start a new chat.";
  };

  /**
   * Ask `raw`, about the `files` attached; with `fromIndex`, replace the
   * conversation from that message on (edit, regenerate). With a model to
   * compare, each model answers, side by side.
   */
  const submit = async (raw: string, fromIndex?: number, files: ChatAttachment[] = attached) => {
    const text = raw.trim();
    if (!text || streaming || !model || sending.current) return;
    sending.current = true;
    let problem: string | null;
    try {
      problem = await confirmWorkspace();
    } finally {
      sending.current = false;
    }
    if (problem) {
      toast.error(problem);
      return;
    }

    const prior = fromIndex === undefined ? messages : messages.slice(0, fromIndex);
    const userMessage: ChatMessage = {
      id: newId(),
      role: "user",
      content: text,
      ...(files.length ? { attachments: files } : {}),
    };
    // A workspace id, like a file id, is unique only within its partition: query that partition.
    const partition = selectedWorkspace?.partition ?? files[0]?.partition;
    const effectiveModel = partition ? `${PARTITION_PREFIX}${partition}` : model;
    // The picks were made for the endpoint the composer resolved, from its scope and
    // draft files; a question edited with its own files may go to another one.
    const pickedFor = selectedWorkspace?.partition ?? attached[0]?.partition;
    const sameEndpoint = partition === pickedFor;
    const own = sameEndpoint ? (answeringLlm?.model ?? undefined) : undefined;
    const picks = !sameEndpoint
      ? [undefined]
      : compareLlmModel
        ? [chosenLlmModel ?? own, compareLlmModel]
        : [chosenLlmModel ?? own];
    const answers: ChatMessage[] = picks.map((llmModel) => ({
      id: newId(),
      role: "assistant",
      content: "",
      status: "streaming",
      tab: TAB_ID,
      model: effectiveModel,
      llm: answeringLlm?.unknown || !sameEndpoint ? undefined : answeringLlm?.name,
      llmModel,
    }));
    const now = Date.now();
    let conversationId = active?.id;
    if (!conversationId) {
      conversationId = newId();
      const conversation: Conversation = {
        id: conversationId,
        title: titleFrom(text),
        model,
        workspace,
        ...(selectedWorkspace ? { workspaceCreatedAt: selectedWorkspace.createdAt } : {}),
        messages: [userMessage, ...answers],
        createdAt: now,
        updatedAt: now,
      };
      setConversations((prev) => [conversation, ...prev]);
      setActiveId(conversationId);
    } else {
      const id = conversationId;
      setConversations((prev) =>
        prev.map((c) =>
          c.id === id
            ? {
                ...c,
                title: fromIndex === 0 ? titleFrom(text) : c.title,
                messages: [...prior, userMessage, ...answers],
                updatedAt: now,
              }
            : c,
        ),
      );
    }
    if (fromIndex === undefined) {
      setInput("");
      setAttachments([]);
    }
    setEditing(null);
    stickToBottom.current = true;

    await streamAnswers(
      conversationId,
      answers.map((answer) => ({
        answer,
        attached: files,
        request: {
          model: effectiveModel,
          // Compared models each follow their own thread.
          messages: [...historyOf(prior, answer.llmModel), { role: "user", content: text }],
          workspace: selectedWorkspace?.workspaceId,
          settings,
          llmModel: answer.llmModel && answer.llmModel !== own ? answer.llmModel : undefined,
          attachments: files.map((f) => f.fileId),
        },
      })),
    );
  };

  const stop = () => {
    if (active) controllers.current.get(active.id)?.abort();
  };

  /**
   * Ask again for this answer, in place: the model that gave it answers, in the
   * chat's scope and about the same documents. Compared answers beside it stay.
   */
  const regenerate = async (answerIndex: number) => {
    let questionIndex = answerIndex - 1;
    while (questionIndex >= 0 && messages[questionIndex].role !== "user") questionIndex--;
    const question = messages[questionIndex];
    if (!question || !active || streaming || sending.current) return;
    sending.current = true;
    let problem: string | null;
    try {
      problem = await confirmWorkspace();
    } finally {
      sending.current = false;
    }
    if (problem) {
      toast.error(problem);
      return;
    }
    const files = question.attachments ?? [];
    const answer: ChatMessage = {
      ...messages[answerIndex],
      content: "",
      status: "streaming",
      tab: TAB_ID,
      sources: undefined,
      error: undefined,
      truncated: undefined,
      unsearched: undefined,
    };
    const id = active.id;
    setConversations((prev) =>
      prev.map((c) =>
        c.id === id
          ? { ...c, messages: c.messages.map((m) => (m.id === answer.id ? answer : m)), updatedAt: Date.now() }
          : c,
      ),
    );
    stickToBottom.current = true;
    void streamAnswers(id, [
      {
        answer,
        attached: files,
        request: {
          model: answer.model ?? model,
          messages: [...historyOf(messages.slice(0, questionIndex), answer.llmModel), { role: "user", content: question.content }],
          workspace: selectedWorkspace?.workspaceId,
          settings,
          llmModel: answer.llmModel,
          attachments: files.map((f) => f.fileId),
        },
      },
    ]);
  };

  const deleteConversation = (conversation: Conversation) => {
    controllers.current.get(conversation.id)?.abort();
    setConversations((prev) => prev.filter((c) => c.id !== conversation.id));
    if (conversation.id === activeId) setActiveId(null);
    // Restored as it is then: an answer another tab is still giving keeps streaming.
    const restore = () => {
      const restored: Conversation = {
        ...conversation,
        messages: conversation.messages.map((m) =>
          m.status === "streaming" && !(m.tab && isAnswering(m.tab, conversation.id))
            ? { ...m, status: "stopped", tab: undefined }
            : m,
        ),
      };
      setConversations((prev) => [restored, ...prev.filter((c) => c.id !== restored.id)]);
    };
    toast("Chat deleted", { action: { label: "Undo", onClick: restore } });
  };

  /** Open a chat; picked with the keyboard on a narrow screen, focus goes on to its message box. */
  const selectConversation = (id: string, byKeyboard = false) => {
    if (id !== activeId) setAttachments([]);
    setActiveId(id);
    if (!isWide) {
      setHistoryOpen(false);
      if (byKeyboard) window.setTimeout(() => inputRef.current?.focus(), 0);
    }
  };

  const activeSource = useMemo(() => {
    if (!openSource) return null;
    const message = messages.find((m) => m.id === openSource.messageId);
    const source = message?.sources?.[openSource.index];
    return source ? { source, index: openSource.index } : null;
  }, [openSource, messages]);

  const scopeDescription = selectedWorkspace
    ? `Answers come only from the workspace "${selectedWorkspace.label}" in ${selectedWorkspace.partition}.`
    : model === ALL_PARTITIONS_MODEL
      ? "Answers come from all the partitions you can access."
      : model
        ? `Answers come only from the partition ${partitionOfModel(model)}.`
        : "";

  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase();
    if (!q) return conversations;
    return conversations.filter(
      (c) => c.title.toLowerCase().includes(q) || c.messages.some((m) => m.content.toLowerCase().includes(q)),
    );
  }, [conversations, search]);
  const groups = useMemo(() => groupByDate(filtered), [filtered]);
  const busyIds = useMemo(
    () => new Set(conversations.filter((c) => c.messages.some((m) => m.status === "streaming")).map((c) => c.id)),
    [conversations],
  );

  const firstName = (userName ?? "").trim().split(/\s+/)[0];
  // A question, then its answers: one, or one per model compared.
  const turns = useMemo(() => {
    const out: (
      | { role: "user"; message: ChatMessage; index: number }
      | { role: "assistant"; answers: { message: ChatMessage; index: number }[] }
    )[] = [];
    messages.forEach((message, index) => {
      const last = out[out.length - 1];
      if (message.role === "user") out.push({ role: "user", message, index });
      else if (last?.role === "assistant") last.answers.push({ message, index });
      else out.push({ role: "assistant", answers: [{ message, index }] });
    });
    return out;
  }, [messages]);
  let lastQuestionIndex = messages.length - 1;
  while (lastQuestionIndex >= 0 && messages[lastQuestionIndex].role !== "user") lastQuestionIndex--;
  // Compared answers sit side by side: the conversation takes more room.
  const comparing = messages.some((m, i) => m.role === "assistant" && messages[i - 1]?.role === "assistant");

  const composer = (
    <Composer
      inputRef={inputRef}
      value={input}
      onChange={setInput}
      onSubmit={() => void submit(input)}
      onStop={stop}
      streaming={streaming && !elsewhere}
      disabled={!model}
      busyElsewhere={elsewhere}
      settings={settings}
      onSettingsChange={setSettings}
      llm={answeringLlm}
      llmModels={llmModels}
      llmModel={chosenLlmModel ?? answeringLlm?.model ?? null}
      onLlmModelChange={chooseLlmModel}
      compareModel={compareLlmModel}
      onCompareModelChange={setCompareLlmModel}
      attachments={attached}
      onAttachmentsChange={setAttachments}
      attachPartitions={searchable}
      attachWorkspace={selectedWorkspace}
      onAttachWorkspaceGone={() => void workspacesQuery.refetch()}
    />
  );

  const showHistory = historyOpen && (roomy || !activeSource);

  // A source open: the app's navigation folds to icons, to leave the room to
  // the chat and the source; it comes back when the source closes or the page is left.
  const { open: navOpen, setOpen: setNavOpen, isMobile } = useSidebar();
  const navFolded = useRef(false);
  const sourceShown = visible && !!activeSource && !isMobile;
  const foldNav = useEffectEvent((fold: boolean) => {
    if (fold && navOpen) {
      navFolded.current = true;
      setNavOpen(false);
    } else if (!fold && navFolded.current) {
      navFolded.current = false;
      setNavOpen(true);
    }
  });
  useEffect(() => {
    foldNav(sourceShown);
  }, [sourceShown]);
  useEffect(() => () => foldNav(false), []);
  // On a narrow screen the chat list and the source panel cover the conversation.
  const covered = !isWide && (showHistory || !!activeSource);
  useEffect(() => {
    if (showHistory && !isWide) historySearch.current?.focus();
    else if (!showHistory && refocusToggle.current) {
      refocusToggle.current = false;
      historyToggle.current?.focus();
    }
  }, [showHistory, isWide]);

  return (
    <TooltipProvider delayDuration={300}>
      <div className="relative -m-6 flex h-[calc(100svh-3.5rem)] min-h-[480px] overflow-hidden bg-background">
        {/* Conversation history */}
        {showHistory && (
          <>
            {!isWide && (
              <button
                type="button"
                aria-label="Close chat list"
                className="absolute inset-0 z-30 bg-black/20"
                onClick={closeHistory}
              />
            )}
            <aside
              data-chat-list
              className={cn(
                "flex w-[264px] shrink-0 flex-col border-r bg-muted/40",
                !isWide && "absolute inset-y-0 left-0 z-40 bg-card shadow-xl",
              )}
            >
              <div className="flex h-12 shrink-0 items-center gap-1 px-2">
                <IconButton label="Close chat list" onClick={closeHistory}>
                  <PanelLeft className="h-[18px] w-[18px]" />
                </IconButton>
                <div className="flex-1" />
                <IconButton label="New chat (Ctrl+Shift+O)" onClick={() => newChat()}>
                  <SquarePen className="h-[18px] w-[18px]" />
                </IconButton>
              </div>
              <div className="px-3 pb-2">
                <button
                  type="button"
                  onClick={() => newChat()}
                  className="flex w-full items-center gap-2.5 rounded-xl px-2.5 py-2 text-sm font-medium transition-colors hover:bg-muted"
                >
                  <img src={AVATAR_SRC} alt="" className="h-6 w-6 rounded-full" />
                  New chat
                </button>
                <div className="relative mt-1.5">
                  <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground" />
                  <input
                    ref={historySearch}
                    value={search}
                    onChange={(e) => setSearch(e.target.value)}
                    placeholder="Search chats"
                    aria-label="Search chats"
                    className="h-8 w-full rounded-lg bg-transparent pl-8 pr-2 text-sm outline-none transition-colors placeholder:text-muted-foreground/80 hover:bg-muted/70 focus:bg-card focus:ring-1 focus:ring-border"
                  />
                </div>
              </div>
              <nav className="min-h-0 flex-1 overflow-y-auto px-3 pb-3" aria-label="Chats">
                {groups.length === 0 && (
                  <p className="px-2.5 py-6 text-center text-xs text-muted-foreground">
                    {search ? "No chat matches your search." : "Your chats will appear here."}
                  </p>
                )}
                {groups.map((group) => (
                  <div key={group.label} className="mt-3 first:mt-1">
                    <div className="px-2.5 pb-1 text-[11px] font-medium text-muted-foreground">{group.label}</div>
                    {group.items.map((c) => (
                      <div key={c.id} className="group/item relative">
                        <button
                          type="button"
                          onClick={(event) => selectConversation(c.id, event.detail === 0)}
                          className={cn(
                            "flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 pr-8 text-left text-sm transition-colors",
                            c.id === activeId ? "bg-muted font-medium text-foreground" : "text-foreground/80 hover:bg-muted/70",
                          )}
                          title={c.title}
                        >
                          <span className="truncate">{c.title}</span>
                          {busyIds.has(c.id) && (
                            <span className="ml-auto h-1.5 w-1.5 shrink-0 animate-pulse rounded-full bg-primary" aria-label="Answering" />
                          )}
                        </button>
                        <button
                          type="button"
                          onClick={() => deleteConversation(c)}
                          aria-label={`Delete chat ${c.title}`}
                          className="absolute right-1 top-1/2 flex h-6 w-6 -translate-y-1/2 items-center justify-center rounded-md text-muted-foreground opacity-0 transition hover:bg-background hover:text-destructive focus:opacity-100 group-hover/item:opacity-100 [@media(hover:none)]:opacity-100"
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </button>
                      </div>
                    ))}
                  </div>
                ))}
              </nav>
              <div className="shrink-0 p-3">
                <div
                  role="note"
                  className="flex gap-2.5 rounded-xl border border-amber-300/70 bg-amber-50 px-3 py-2.5 text-xs leading-5 text-amber-900 dark:border-amber-500/30 dark:bg-amber-500/10 dark:text-amber-200"
                >
                  <TriangleAlert className="mt-0.5 h-4 w-4 shrink-0 text-amber-600" />
                  <p>
                    <span className="font-semibold">Chats are not kept forever.</span> They are stored only in this
                    browser: the {MAX_CONVERSATIONS} most recent, deleted when you sign out.
                  </p>
                </div>
              </div>
            </aside>
          </>
        )}

        {/* Main column: out of reach while an overlay covers it */}
        <div className="relative flex min-w-0 flex-1 flex-col" inert={covered}>
          <div className="flex h-12 shrink-0 items-center gap-1 px-2">
            {!showHistory && (
              <>
                <IconButton
                  label="Open chat list"
                  buttonRef={historyToggle}
                  onClick={() => {
                    setHistoryOpen(true);
                    if (!roomy) setOpenSource(null);
                  }}
                >
                  <PanelLeft className="h-[18px] w-[18px]" />
                </IconButton>
                <IconButton label="New chat (Ctrl+Shift+O)" onClick={() => newChat()}>
                  <SquarePen className="h-[18px] w-[18px]" />
                </IconButton>
              </>
            )}
            <ScopePicker
              locked={locked}
              model={model}
              models={models}
              loading={modelsQuery.isLoading}
              onModelChange={(m) => {
                setDraftModel(m);
                setDraftWorkspace(NO_WORKSPACE);
                setAttachments([]);
              }}
              workspace={workspace}
              workspaceOptions={workspaceOptions}
              // Under all partitions they load when the menu opens: until then, whether there are any is unknown.
              workspacesKnown={model !== ALL_PARTITIONS_MODEL || !!workspacesQuery.data}
              workspacesLoading={workspacesQuery.isLoading}
              onWorkspacesOpen={() => setWorkspacesWanted(true)}
              selectedWorkspace={selectedWorkspace}
              onWorkspaceChange={(w) => {
                setDraftWorkspace(w);
                // Picked under another scope: the workspace may not hold them.
                setAttachments([]);
              }}
            />
            {workspacesQuery.data?.failed.length ? (
              <span className="truncate text-xs text-amber-600">
                Workspaces unavailable for {workspacesQuery.data.failed.join(", ")}
              </span>
            ) : null}
          </div>

          {messages.length === 0 ? (
            <div className="flex min-h-0 flex-1 flex-col items-center justify-center overflow-y-auto px-4 pb-[10vh]">
              <div className="w-full max-w-3xl">
                {modelsQuery.isError && (
                  <div className="mb-6">
                    <ErrorNote>Could not load your partitions: {errorMessage(modelsQuery.error)}</ErrorNote>
                  </div>
                )}
                <div className="mb-8 flex flex-col items-center text-center">
                  <img src={AVATAR_SRC} alt="" className="mb-4 h-14 w-14 rounded-full shadow-sm" />
                  <h1 className="text-3xl font-semibold tracking-tight">
                    {firstName ? (
                      <>
                        Hello,{" "}
                        <span className="bg-gradient-to-r from-brand-600 to-brand-400 bg-clip-text text-transparent">{firstName}</span>
                      </>
                    ) : (
                      "Hello"
                    )}
                  </h1>
                  <p className="mt-1.5 text-lg text-muted-foreground">How can I help you today?</p>
                </div>
                {composer}
                <p className="mt-2.5 text-center text-xs text-muted-foreground">{scopeDescription}</p>
              </div>
            </div>
          ) : (
            <>
              <div
                aria-hidden
                className="pointer-events-none absolute inset-x-0 top-12 z-10 h-6 bg-gradient-to-b from-background to-transparent"
              />
              <div ref={scrollRef} onScroll={onScroll} className="min-h-0 flex-1 overflow-y-auto">
                <div
                  className={cn(
                    "mx-auto flex flex-col gap-8 px-4 pb-10 pt-4",
                    comparing ? "max-w-6xl" : "max-w-3xl",
                  )}
                >
                  {turns.map((turn) =>
                    turn.role === "user" ? (
                      <UserMessage
                        key={turn.message.id}
                        message={turn.message}
                        editing={editing?.messageId === turn.message.id ? editing.text : null}
                        canEdit={!streaming}
                        onEdit={() => setEditing({ messageId: turn.message.id, text: turn.message.content })}
                        onEditChange={(text) => setEditing({ messageId: turn.message.id, text })}
                        onEditCancel={() => setEditing(null)}
                        onEditSubmit={() =>
                          editing && void submit(editing.text, turn.index, turn.message.attachments ?? [])
                        }
                      />
                    ) : (
                      <div
                        key={turn.answers[0].message.id}
                        className={turn.answers.length > 1 ? "grid gap-4 md:grid-cols-2" : "contents"}
                      >
                        {turn.answers.map(({ message: answer, index: at }) => (
                          <div
                            key={answer.id}
                            className={turn.answers.length > 1 ? "min-w-0 rounded-2xl border bg-card/60 p-4" : "contents"}
                          >
                            <AssistantMessage
                              message={answer}
                              fallbackModel={model}
                              isAdmin={isAdmin}
                              compared={turn.answers.length > 1}
                              isLast={at > lastQuestionIndex}
                              canRegenerate={!streaming && at > lastQuestionIndex}
                              onRegenerate={() => void regenerate(at)}
                              activeIndex={openSource?.messageId === answer.id ? openSource.index : null}
                              onOpenSource={(i) => openSourceAt(answer.id, i)}
                            />
                          </div>
                        ))}
                      </div>
                    ),
                  )}
                </div>
              </div>
              {!atBottom && (
                <button
                  type="button"
                  onClick={scrollToBottom}
                  aria-label="Scroll to the latest message"
                  className="absolute bottom-36 left-1/2 z-10 flex h-8 w-8 -translate-x-1/2 items-center justify-center rounded-full border bg-card text-muted-foreground shadow-md transition hover:text-foreground"
                >
                  <ArrowDown className="h-4 w-4" />
                </button>
              )}
              <div className="shrink-0 px-4 pb-3">
                <div className="mx-auto max-w-3xl">
                  {composer}
                  <p className="mt-2 text-center text-[11px] text-muted-foreground">
                    Answers come from your documents and can contain mistakes. Check the cited sources.
                  </p>
                </div>
              </div>
            </>
          )}
        </div>

        {activeSource && (
          <SourcePanel
            source={activeSource.source}
            index={activeSource.index}
            onClose={closeSource}
            resizable={isWide}
            width={sourceWidth}
            onResize={setSourceWidth}
          />
        )}
      </div>
    </TooltipProvider>
  );
}

function IconButton({
  label,
  onClick,
  buttonRef,
  children,
}: {
  label: string;
  onClick: () => void;
  buttonRef?: RefObject<HTMLButtonElement | null>;
  children: React.ReactNode;
}) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <button
          ref={buttonRef}
          type="button"
          onClick={onClick}
          aria-label={label}
          className="flex h-9 w-9 items-center justify-center rounded-lg text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
        >
          {children}
        </button>
      </TooltipTrigger>
      <TooltipContent>{label}</TooltipContent>
    </Tooltip>
  );
}

function ScopePicker({
  locked,
  model,
  models,
  loading,
  onModelChange,
  workspace,
  workspaceOptions,
  workspacesKnown,
  workspacesLoading,
  onWorkspacesOpen,
  selectedWorkspace,
  onWorkspaceChange,
}: {
  locked: boolean;
  model: string;
  models: string[];
  loading: boolean;
  onModelChange: (model: string) => void;
  workspace: string;
  workspaceOptions: WorkspaceOption[];
  workspacesKnown: boolean;
  workspacesLoading: boolean;
  onWorkspacesOpen: () => void;
  selectedWorkspace: WorkspaceOption | null;
  onWorkspaceChange: (workspace: string) => void;
}) {
  if (locked) {
    return (
      <Tooltip>
        <TooltipTrigger asChild>
          <div className="flex min-w-0 items-center gap-2 px-2.5 text-[15px] font-medium text-muted-foreground" tabIndex={0}>
            <Database className="h-4 w-4 shrink-0" />
            <span className="truncate">{scopeName(model)}</span>
            {workspace !== NO_WORKSPACE && (
              <>
                <span className="text-muted-foreground/60">/</span>
                <FolderOpen className="h-4 w-4 shrink-0" />
                <span className="truncate">{selectedWorkspace?.label ?? "Unavailable workspace"}</span>
              </>
            )}
            <Lock className="h-3.5 w-3.5 shrink-0" />
          </div>
        </TooltipTrigger>
        <TooltipContent>The scope is fixed for this conversation. Start a new chat to change it.</TooltipContent>
      </Tooltip>
    );
  }
  const partitionOptions = models.filter((m) => m !== ALL_PARTITIONS_MODEL).map((m) => ({ value: m, label: scopeName(m) }));
  return (
    <div className="flex min-w-0 items-center">
      <ScopeMenu
        aria-label="Partition"
        icon={<Database className="h-4 w-4 shrink-0" />}
        value={model}
        triggerLabel={model ? scopeName(model) : loading ? "Loading partitions…" : "No partition"}
        pinned={models.includes(ALL_PARTITIONS_MODEL) ? { value: ALL_PARTITIONS_MODEL, label: scopeName(ALL_PARTITIONS_MODEL) } : null}
        options={partitionOptions}
        heading="Partitions"
        searchPlaceholder="Search partitions"
        emptyText="No partition found."
        onChange={onModelChange}
        disabled={!models.length}
        className="text-[15px] font-medium"
      />
      {(workspaceOptions.length > 0 || workspace !== NO_WORKSPACE || (!!model && !workspacesKnown)) && (
        <>
          <span className="text-muted-foreground/50">/</span>
          <ScopeMenu
            aria-label="Workspace"
            icon={<FolderOpen className="h-4 w-4 shrink-0" />}
            value={workspace}
            triggerLabel={
              workspace === NO_WORKSPACE ? "All documents" : (selectedWorkspace?.label ?? "Unavailable workspace")
            }
            pinned={{ value: NO_WORKSPACE, label: "All documents" }}
            options={workspaceOptions.map((o) => ({ value: o.value, label: o.label }))}
            heading="Workspaces"
            searchPlaceholder="Search workspaces"
            emptyText="No workspace found."
            onChange={onWorkspaceChange}
            loading={workspacesLoading}
            onOpenChange={(open) => open && onWorkspacesOpen()}
            className="text-sm"
          />
        </>
      )}
    </div>
  );
}

function Composer({
  inputRef,
  value,
  onChange,
  onSubmit,
  onStop,
  streaming,
  disabled,
  busyElsewhere,
  settings,
  onSettingsChange,
  llm,
  llmModels,
  llmModel,
  onLlmModelChange,
  compareModel,
  onCompareModelChange,
  attachments,
  onAttachmentsChange,
  attachPartitions,
  attachWorkspace,
  onAttachWorkspaceGone,
}: {
  inputRef: RefObject<HTMLTextAreaElement | null>;
  value: string;
  onChange: (value: string) => void;
  onSubmit: () => void;
  onStop: () => void;
  streaming: boolean;
  disabled: boolean;
  /** Another tab is answering in this chat: it takes no question until it is done. */
  busyElsewhere: boolean;
  settings: ChatSettings;
  onSettingsChange: (settings: ChatSettings) => void;
  llm: AnsweringLlm | null;
  llmModels: string[];
  llmModel: string | null;
  onLlmModelChange: (model: string) => void;
  compareModel: string | null;
  onCompareModelChange: (model: string | null) => void;
  attachments: ChatAttachment[];
  onAttachmentsChange: (attachments: ChatAttachment[]) => void;
  attachPartitions: string[];
  attachWorkspace: { partition: string; workspaceId: string; createdAt: string | null } | null;
  onAttachWorkspaceGone: () => void;
}) {
  // Grow with the text up to a cap; `field-sizing` isn't supported everywhere (Firefox).
  useLayoutEffect(() => {
    const el = inputRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 240)}px`;
  }, [value, inputRef]);

  const onKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
      event.preventDefault();
      if (!streaming && !busyElsewhere) onSubmit();
    }
  };

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault();
    if (streaming) onStop();
    else if (!busyElsewhere) onSubmit();
  };

  return (
    <form
      onSubmit={handleSubmit}
      className="rounded-3xl border bg-card shadow-[0_2px_16px_-6px_rgba(15,23,42,0.12)] transition-[border-color,box-shadow] focus-within:border-foreground/20 focus-within:shadow-[0_4px_20px_-6px_rgba(15,23,42,0.18)]"
    >
      <AttachmentChips
        attachments={attachments}
        onRemove={(file) => onAttachmentsChange(attachments.filter((a) => a !== file))}
        className="px-4 pt-3"
      />
      <textarea
        ref={inputRef}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        onKeyDown={onKeyDown}
        rows={1}
        placeholder={busyElsewhere ? "Answering in another tab…" : "Send a message"}
        aria-label="Message"
        autoFocus
        className="block max-h-[240px] w-full resize-none bg-transparent px-5 pb-1 pt-4 text-[15px] leading-6 outline-none placeholder:text-muted-foreground/70"
      />
      <div className="flex min-w-0 flex-wrap items-center gap-1 px-3 pb-3 pt-1">
        <AttachMenu
          partitions={attachPartitions}
          workspace={attachWorkspace}
          value={attachments}
          onChange={onAttachmentsChange}
          onWorkspaceGone={onAttachWorkspaceGone}
        />
        {llm && llm.model && llmModel && llmModels.length > 1 ? (
          <>
            <ModelMenu
              endpoint={llm.name}
              models={llmModels}
              defaultModel={llm.model}
              value={llmModel}
              onChange={onLlmModelChange}
              detail={llm.detail}
              vendor={llm.vendor}
            />
            {compareModel ? (
              <span className="flex min-w-0 items-center gap-1">
                <span className="px-0.5 text-xs text-muted-foreground">vs</span>
                <ModelMenu
                  endpoint={llm.name}
                  models={llmModels}
                  defaultModel={llm.model}
                  value={compareModel}
                  onChange={onCompareModelChange}
                  detail="Compared with"
                  vendor={llm.vendor}
                  aria-label="Model to compare"
                />
                <ActionButton label="Stop comparing" onClick={() => onCompareModelChange(null)}>
                  <X className="h-3.5 w-3.5" />
                </ActionButton>
              </span>
            ) : (
              <ActionButton
                label="Compare with another model"
                onClick={() => onCompareModelChange(llmModels.find((m) => m !== llmModel) ?? null)}
              >
                <Columns2 className="h-4 w-4" />
              </ActionButton>
            )}
          </>
        ) : (
          llm && (
          <Tooltip>
            <TooltipTrigger asChild>
              <span
                tabIndex={0}
                className="flex min-w-0 items-center gap-1.5 rounded-full px-2.5 py-1 text-xs text-muted-foreground outline-none hover:bg-muted focus-visible:bg-muted"
              >
                <LlmVendorLogo vendor={llm.vendor} className={llm.vendor ? undefined : "text-muted-foreground"} />
                <span className="shrink-0">{llm.name}</span>
                {llm.model && (
                  <>
                    <span className="text-muted-foreground/50">·</span>
                    <span className="truncate font-mono text-[11px] text-foreground/70">{llm.model}</span>
                  </>
                )}
              </span>
            </TooltipTrigger>
            <TooltipContent>{llm.detail}</TooltipContent>
          </Tooltip>
          )
        )}
        <div className="flex-1" />
        <SettingsButton settings={settings} onChange={onSettingsChange} />
        {streaming ? (
          <button
            type="submit"
            aria-label="Stop"
            className="flex h-9 w-9 items-center justify-center rounded-full bg-foreground text-background transition hover:opacity-85"
          >
            <Square className="h-3.5 w-3.5 fill-current" />
          </button>
        ) : (
          <button
            type="submit"
            aria-label="Send"
            disabled={!value.trim() || disabled || busyElsewhere}
            className="flex h-9 w-9 items-center justify-center rounded-full bg-primary text-primary-foreground transition hover:bg-brand-600 disabled:bg-muted disabled:text-muted-foreground"
          >
            <ArrowUp className="h-[18px] w-[18px]" />
          </button>
        )}
      </div>
    </form>
  );
}

const SLIDERS: { key: "temperature" | "topP" | "frequencyPenalty"; label: string; hint: string; min: number; max: number; step: number }[] = [
  { key: "temperature", label: "Temperature", hint: "Lower is more focused, higher more varied.", min: 0, max: 2, step: 0.05 },
  { key: "topP", label: "Top P", hint: "Samples only from the most likely words that add up to P.", min: 0, max: 1, step: 0.05 },
  {
    key: "frequencyPenalty",
    label: "Frequency penalty",
    hint: "Discourages repeating the same words.",
    min: -2,
    max: 2,
    step: 0.1,
  },
];

function SettingsButton({ settings, onChange }: { settings: ChatSettings; onChange: (settings: ChatSettings) => void }) {
  const tuned = JSON.stringify(settings) !== JSON.stringify(DEFAULT_CHAT_SETTINGS);
  const set = (patch: Partial<ChatSettings>) => onChange(normalizeChatSettings({ ...settings, ...patch }));
  return (
    <Popover>
      <Tooltip>
        <TooltipTrigger asChild>
          <PopoverTrigger asChild>
            <button
              type="button"
              aria-label="Answer settings"
              className="relative flex h-8 w-8 items-center justify-center rounded-full text-muted-foreground transition-colors hover:bg-muted hover:text-foreground data-[state=open]:bg-muted data-[state=open]:text-foreground"
            >
              <SlidersHorizontal className="h-4 w-4" />
              {tuned && <span className="absolute right-1.5 top-1.5 h-1.5 w-1.5 rounded-full bg-primary" aria-hidden />}
            </button>
          </PopoverTrigger>
        </TooltipTrigger>
        <TooltipContent>Answer settings</TooltipContent>
      </Tooltip>
      <PopoverContent side="top" align="end" className="w-80 rounded-2xl p-4">
        <div className="mb-3 flex items-center justify-between">
          <div className="text-sm font-semibold">Answer settings</div>
          <button
            type="button"
            onClick={() => onChange(DEFAULT_CHAT_SETTINGS)}
            disabled={!tuned}
            className="rounded-md px-2 py-0.5 text-xs text-muted-foreground transition-colors hover:bg-muted hover:text-foreground disabled:opacity-40"
          >
            Reset
          </button>
        </div>
        <div className="space-y-4">
          {SLIDERS.map((s) => (
            <label key={s.key} className="block">
              <div className="flex items-baseline justify-between text-xs">
                <span className="font-medium">{s.label}</span>
                <span className="font-mono text-muted-foreground">{settings[s.key].toFixed(2)}</span>
              </div>
              <input
                type="range"
                min={s.min}
                max={s.max}
                step={s.step}
                value={settings[s.key]}
                onChange={(e) => set({ [s.key]: Number(e.target.value) })}
                className="mt-1.5 w-full accent-primary"
              />
              <div className="text-[11px] text-muted-foreground">{s.hint}</div>
            </label>
          ))}
          <label className="block">
            <div className="text-xs font-medium">Max output tokens</div>
            <input
              type="number"
              min={1}
              step={1}
              inputMode="numeric"
              placeholder="Endpoint default"
              value={settings.maxTokens ?? ""}
              onChange={(e) => set({ maxTokens: e.target.value === "" ? null : Number(e.target.value) })}
              className="mt-1.5 h-8 w-full rounded-lg border bg-transparent px-2.5 text-sm outline-none focus:ring-1 focus:ring-ring"
            />
            <div className="mt-0.5 text-[11px] text-muted-foreground">Empty uses the answering endpoint's default.</div>
          </label>
        </div>
        <p className="mt-4 border-t pt-3 text-[11px] text-muted-foreground">Applies to your next messages, in every chat.</p>
      </PopoverContent>
    </Popover>
  );
}

function useCopy() {
  const [copied, setCopied] = useState(false);
  const copy = async (text: string) => {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    } catch {
      toast.error("Could not copy to the clipboard.");
    }
  };
  return { copied, copy };
}

function ActionButton({ label, onClick, children }: { label: string; onClick: () => void; children: React.ReactNode }) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <button
          type="button"
          onClick={onClick}
          aria-label={label}
          className="flex h-7 w-7 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
        >
          {children}
        </button>
      </TooltipTrigger>
      <TooltipContent>{label}</TooltipContent>
    </Tooltip>
  );
}

function UserMessage({
  message,
  editing,
  canEdit,
  onEdit,
  onEditChange,
  onEditCancel,
  onEditSubmit,
}: {
  message: ChatMessage;
  editing: string | null;
  canEdit: boolean;
  onEdit: () => void;
  onEditChange: (text: string) => void;
  onEditCancel: () => void;
  onEditSubmit: () => void;
}) {
  const { copied, copy } = useCopy();

  if (editing !== null) {
    return (
      <div className="flex justify-end">
        <div className="w-full max-w-[85%] rounded-3xl bg-muted p-3">
          <textarea
            value={editing}
            onChange={(e) => onEditChange(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                e.preventDefault();
                onEditSubmit();
              } else if (e.key === "Escape") {
                onEditCancel();
              }
            }}
            autoFocus
            rows={3}
            aria-label="Edit message"
            className="block w-full resize-none bg-transparent px-2 py-1 text-sm leading-6 outline-none"
          />
          <div className="mt-2 flex justify-end gap-2">
            <Button variant="ghost" size="sm" className="rounded-full" onClick={onEditCancel}>
              Cancel
            </Button>
            <Button size="sm" className="rounded-full" onClick={onEditSubmit} disabled={!editing.trim()}>
              Send
            </Button>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="group flex flex-col items-end gap-1">
      <div className="max-w-[85%] whitespace-pre-wrap break-words rounded-3xl rounded-br-lg bg-muted px-4 py-2.5 text-sm leading-6">
        {message.content}
      </div>
      <AttachmentChips attachments={message.attachments ?? []} className="max-w-[85%] justify-end" />
      <div className="flex opacity-0 transition-opacity focus-within:opacity-100 group-hover:opacity-100 [@media(hover:none)]:opacity-100">
        {canEdit && (
          <ActionButton label="Edit" onClick={onEdit}>
            <Pencil className="h-3.5 w-3.5" />
          </ActionButton>
        )}
        <ActionButton label={copied ? "Copied" : "Copy"} onClick={() => void copy(message.content)}>
          {copied ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
        </ActionButton>
      </div>
    </div>
  );
}

function Thinking() {
  return (
    <div className="flex items-center gap-2 py-1 text-sm text-muted-foreground">
      <span className="flex gap-1" aria-hidden>
        {[0, 150, 300].map((delay) => (
          <span
            key={delay}
            className="h-1.5 w-1.5 animate-bounce rounded-full bg-muted-foreground/60"
            style={{ animationDelay: `${delay}ms` }}
          />
        ))}
      </span>
      <span className="animate-pulse">Searching your documents</span>
    </div>
  );
}

function AssistantMessage({
  message,
  fallbackModel,
  isAdmin,
  compared = false,
  isLast,
  canRegenerate,
  onRegenerate,
  activeIndex,
  onOpenSource,
}: {
  message: ChatMessage;
  fallbackModel: string;
  isAdmin: boolean;
  /** One of the answers compared side by side: its model names it. */
  compared?: boolean;
  isLast: boolean;
  canRegenerate: boolean;
  onRegenerate: () => void;
  activeIndex: number | null;
  onOpenSource: (index: number) => void;
}) {
  const { copied, copy } = useCopy();
  const elsewhere = message.status === "streaming" && message.tab !== TAB_ID;
  const waiting = message.status === "streaming" && !message.content && !elsewhere;
  const settled = message.status !== "streaming";

  return (
    <div className="group flex gap-3">
      <img src={AVATAR_SRC} alt="" className="mt-0.5 h-7 w-7 shrink-0 rounded-full" />
      <div className="min-w-0 flex-1">
        <div className="mb-1 flex min-w-0 items-baseline gap-2">
          {compared && message.llmModel ? (
            <span className="truncate font-mono text-sm font-semibold">{message.llmModel}</span>
          ) : (
            <span className="truncate text-sm font-semibold">{message.model ?? fallbackModel}</span>
          )}
          {message.llm && !compared && (
            <span className="truncate text-xs text-muted-foreground">
              {message.llm}
              {isAdmin && message.llmModel && <span className="font-mono text-[11px]"> · {message.llmModel}</span>}
            </span>
          )}
        </div>
        {waiting && <Thinking />}
        {elsewhere && (
          <p className="flex items-center gap-2 py-1 text-sm text-muted-foreground">
            <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-primary" aria-hidden />
            Answering in another tab
          </p>
        )}
        {message.content &&
          (message.status === "streaming" ? (
            <StreamingMarkdown>{message.content}</StreamingMarkdown>
          ) : (
            <Markdown>{message.content}</Markdown>
          ))}
        {message.status === "streaming" && message.content && (
          <span className="mt-1 inline-block h-3 w-3 animate-pulse rounded-full bg-foreground/70 align-middle" aria-hidden />
        )}
        {message.status === "stopped" && <p className="mt-1 text-xs italic text-muted-foreground">Stopped.</p>}
        {message.truncated && (
          <p className="mt-1 flex items-center gap-1.5 text-xs text-amber-700">
            <TriangleAlert className="h-3.5 w-3.5 shrink-0" />
            This answer is incomplete: the model stopped before finishing it.
          </p>
        )}
        {message.unsearched && (
          <p className="mt-1 flex items-center gap-1.5 text-xs text-amber-700">
            <TriangleAlert className="h-3.5 w-3.5 shrink-0" />
            Not searched, not indexed in this partition: {message.unsearched.join(", ")}.
          </p>
        )}
        {message.status === "error" && (
          <div className="mt-1">
            <ErrorNote>{message.error || "Something went wrong."}</ErrorNote>
          </div>
        )}

        {message.sources && message.sources.length > 0 && (
          <Sources sources={message.sources} activeIndex={activeIndex} onOpen={onOpenSource} />
        )}

        {settled && (
          <div
            className={cn(
              "mt-2 flex gap-0.5 transition-opacity",
              !isLast && "opacity-0 focus-within:opacity-100 group-hover:opacity-100 [@media(hover:none)]:opacity-100",
            )}
          >
            {message.content && (
              <ActionButton label={copied ? "Copied" : "Copy"} onClick={() => void copy(message.content)}>
                {copied ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
              </ActionButton>
            )}
            {canRegenerate && (
              <ActionButton label="Regenerate" onClick={onRegenerate}>
                <RotateCcw className="h-3.5 w-3.5" />
              </ActionButton>
            )}
          </div>
        )}
      </div>
    </div>
  );
}

function Sources({
  sources,
  activeIndex,
  onOpen,
}: {
  sources: ChatSource[];
  activeIndex: number | null;
  onOpen: (index: number) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const shown = expanded ? sources : sources.slice(0, SOURCES_SHOWN);
  return (
    <div className="mt-3">
      <div className="mb-1.5 text-xs font-medium text-muted-foreground">
        {sources.length === 1 ? "1 source" : `${sources.length} sources`}
      </div>
      <div className="flex flex-wrap gap-1.5">
        {shown.map((source, index) => {
          const Icon = source.kind === "web" ? Globe : FileText;
          return (
            <button
              key={index}
              type="button"
              onClick={() => onOpen(index)}
              title={sourceLabel(source)}
              className={cn(
                "flex max-w-[280px] items-center gap-1.5 rounded-full border bg-card py-1 pl-1 pr-2.5 text-xs transition-colors hover:bg-muted",
                activeIndex === index && "border-primary/50 bg-primary/5 text-primary hover:bg-primary/10",
              )}
            >
              <span
                className={cn(
                  "flex h-5 min-w-5 items-center justify-center rounded-full bg-muted px-1 text-[10px] font-semibold text-muted-foreground",
                  activeIndex === index && "bg-primary/15 text-primary",
                )}
              >
                {index + 1}
              </span>
              <Icon className="h-3.5 w-3.5 shrink-0 opacity-70" />
              <span className="truncate">{sourceLabel(source)}</span>
            </button>
          );
        })}
        {sources.length > SOURCES_SHOWN && (
          <button
            type="button"
            onClick={() => setExpanded((v) => !v)}
            className="rounded-full px-2.5 py-1 text-xs text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
          >
            {expanded ? "Show less" : `+${sources.length - SOURCES_SHOWN} more`}
          </button>
        )}
      </div>
    </div>
  );
}
