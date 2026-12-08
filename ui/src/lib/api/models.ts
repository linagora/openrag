import { request } from "./client";

// OpenRag model-endpoint registry (Phase 14). Mounted at `/model-endpoints`
// (admin-only). Shapes verified against
// openrag/api/schemas/admin/model_endpoint_schemas.py + routers/admin/model_endpoints.py:
//   GET    /model-endpoints/                       list (bare array; optional ?model_type=)
//   GET    /model-endpoints/{type}/{name}          get one
//   POST   /model-endpoints/                       create → 201
//   PUT    /model-endpoints/{type}/{name}          update
//   DELETE /model-endpoints/{type}/{name}          delete → 204
//   POST   /model-endpoints/{type}/{name}/set-default
//   POST   /model-endpoints/{type}/{name}/reveal-api-key
//   POST   /model-endpoints/{type}/{name}/validate → ValidateEndpointResponse (no body)

export type ModelType = "embedder" | "reranker" | "llm" | "vlm" | "stt";

export interface ModelEndpointResponse {
  name: string;
  model_type: ModelType;
  endpoint: string;
  model_name: string | null;
  batch_size: number;
  timeout: number;
  extra: Record<string, unknown>;
  has_api_key?: boolean;
  is_default: boolean;
  /** Partitions whose resolved reference is this endpoint — those naming it,
   *  plus (for the default endpoint) those riding the `default` alias. 0 for
   *  types referenced through presets. */
  used_by_partitions?: number;
  /** LLM endpoints only (null otherwise; absent on older backends): what a blank
   *  max context size / max output tokens resolves to. `detected_*` is the
   *  `max_model_len` the endpoint reported on /v1/models (vLLM does, most
   *  gateways don't); `context_size_detection_pending` means an endpoint write
   *  cleared it and the re-probe hasn't landed yet. */
  detected_max_llm_context_size?: number | null;
  context_size_detection_pending?: boolean;
  default_max_llm_context_size?: number | null;
  default_max_output_tokens?: number | null;
  /** Dense vector field this embedder owns; null for other model types. Set
   *  when the endpoint is created and kept through renames. */
  vector_field?: string | null;
  created_at: string;
  updated_at: string;
}

export interface CreateModelEndpointRequest {
  name: string;
  model_type: ModelType;
  endpoint: string;
  model_name?: string | null;
  batch_size?: number;
  timeout?: number;
  extra?: Record<string, unknown>;
  is_default?: boolean;
}

/** PUT body — every field optional; `name` renames the endpoint. */
export interface UpdateModelEndpointRequest {
  name?: string;
  endpoint?: string;
  model_name?: string | null;
  batch_size?: number;
  timeout?: number;
  extra?: Record<string, unknown>;
  is_default?: boolean;
  /** Required by the server for an embedder edit that changes what its vectors
   *  are while partitions hold files indexed with it (409 otherwise). Set only
   *  after the user has seen and acknowledged what is indexed. */
  acknowledge_indexed_data?: boolean;
}

export interface ValidateModelEndpointResponse {
  reachable: boolean;
  model_found?: boolean | null;
  models_served?: string[] | null;
  transcription_supported?: boolean | null;
  detail?: string | null;
  /** LLM only: the max_model_len the endpoint reports, null when it reports none. */
  max_model_len?: number | null;
}

export interface RevealApiKeyResponse {
  api_key: string | null;
}

const BASE = "/model-endpoints";
const enc = encodeURIComponent;
export const REDACTED_SECRET = "<redacted>";
export const API_KEY_DISPLAY_PLACEHOLDER = "sk-********";
export const SECRET_DISPLAY_PLACEHOLDER = "••••••••";
const MASK_SUFFIX = "********";
const MASK_PREFIX_LENGTH = 3;
const LEGACY_API_KEY_DISPLAY_PLACEHOLDER = "********";

const SECRET_FIELD_NAMES = new Set([
  "api_key",
  "api_token",
  "access_key",
  "auth_token",
  "authorization",
  "chainlit_auth_secret",
  "client_secret",
  "hf_token",
  "oidc_client_secret",
  "oidc_token_encryption_key",
  "password",
  "private_key",
  "refresh_token",
  "secret",
  "secret_key",
  "signing_key",
  "token",
  "token_encryption_key",
]);
const SECRET_FIELD_SUFFIXES = [
  "_access_key",
  "_api_key",
  "_auth_token",
  "_password",
  "_private_key",
  "_refresh_token",
  "_secret",
  "_signing_key",
  "_token",
  "_token_encryption_key",
];

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** Whether a key holds a secret, and so comes back redacted rather than as its
 *  stored value — which is why a diff has to leave it alone. Hyphens count as
 *  underscores, as on the backend, so a header such as `X-API-Key` matches too. */
export function isSecretField(key: string | undefined): boolean {
  if (!key) return false;
  const normalized = key.toLowerCase().replaceAll("-", "_");
  return SECRET_FIELD_NAMES.has(normalized) || SECRET_FIELD_SUFFIXES.some((suffix) => normalized.endsWith(suffix));
}

function displayPlaceholderFor(key: string | undefined): string {
  return key?.toLowerCase() === "api_key" ? API_KEY_DISPLAY_PLACEHOLDER : SECRET_DISPLAY_PLACEHOLDER;
}

function isPrefixMaskedSecret(value: string): boolean {
  return value.length === MASK_PREFIX_LENGTH + MASK_SUFFIX.length && value.endsWith(MASK_SUFFIX);
}

function isUnchangedPlaceholder(value: string, key: string | undefined): boolean {
  if (value === displayPlaceholderFor(key)) return true;
  if (isPrefixMaskedSecret(value)) return true;
  return key?.toLowerCase() === "api_key" && value === LEGACY_API_KEY_DISPLAY_PLACEHOLDER;
}

function transformSecretPlaceholders(value: unknown, direction: "display" | "submit", key?: string): unknown {
  if (isSecretField(key) && typeof value === "string") {
    if (direction === "display") {
      if (isPrefixMaskedSecret(value)) return value;
      return displayPlaceholderFor(key);
    }
    if (isUnchangedPlaceholder(value, key)) return REDACTED_SECRET;
  }
  if (Array.isArray(value)) {
    return value.map((item) => transformSecretPlaceholders(item, direction));
  }
  if (isRecord(value)) {
    return Object.fromEntries(
      Object.entries(value).map(([entryKey, item]) => [
        entryKey,
        transformSecretPlaceholders(item, direction, entryKey),
      ]),
    );
  }
  return value;
}

export function displayModelEndpointExtra(extra: Record<string, unknown>): Record<string, unknown> {
  return transformSecretPlaceholders(extra, "display") as Record<string, unknown>;
}

export function prepareModelEndpointExtraForSubmit(extra: Record<string, unknown>): Record<string, unknown> {
  return transformSecretPlaceholders(extra, "submit") as Record<string, unknown>;
}

export function splitModelEndpointApiKeyExtra(extra: Record<string, unknown>): {
  apiKey: string;
  extra: Record<string, unknown>;
} {
  const displayExtra = displayModelEndpointExtra(extra);
  const { api_key: apiKey, ...rest } = displayExtra;
  return {
    apiKey: typeof apiKey === "string" ? apiKey : "",
    extra: rest,
  };
}

export function mergeModelEndpointApiKeyExtra(
  extra: Record<string, unknown>,
  apiKey: string,
  options: { clearApiKey?: boolean } = {},
): Record<string, unknown> {
  const prepared = prepareModelEndpointExtraForSubmit(extra);
  const normalizedApiKey = prepareModelEndpointExtraForSubmit({ api_key: apiKey.trim() }).api_key;
  if (
    normalizedApiKey === REDACTED_SECRET &&
    typeof prepared.api_key === "string" &&
    prepared.api_key !== REDACTED_SECRET
  ) {
    return prepared;
  }
  if (typeof normalizedApiKey === "string" && normalizedApiKey) {
    return { ...prepared, api_key: normalizedApiKey };
  }
  if (options.clearApiKey) {
    return { ...prepared, api_key: "" };
  }
  return prepared;
}

// LLM token budgets stored in `extra` but surfaced as first-class number fields
// in the endpoint modal (LLM endpoints only). Kept out of the raw "Extra (JSON)"
// box, same as the API key. Backend: core/config/model_endpoints.py.
export const LLM_CONTEXT_SIZE_KEY = "max_llm_context_size";
export const LLM_OUTPUT_TOKENS_KEY = "max_output_tokens";
export const STT_LANGUAGE_KEY = "language";
export const MOSS_SPEAKER_AWARE_KEY = "moss_speaker_aware";

export interface LlmContextFields {
  maxContextSize: string;
  maxOutputTokens: string;
}

/** Where an LLM endpoint's token budget comes from. */
export type LlmBudgetSource = "set" | "detected" | "default" | "detecting";

export interface LlmBudget {
  /** null while detecting, or when an older backend doesn't report the default. */
  value: number | null;
  source: LlmBudgetSource;
}

function positiveInt(v: unknown): number | null {
  return typeof v === "number" && Number.isInteger(v) && v > 0 ? v : null;
}

/** The context window an LLM endpoint answers with, in the order the backend
 *  resolves it: the admin-set value, else the `max_model_len` the endpoint
 *  reports, else the deployment default (MAX_LLM_CONTEXT_SIZE). Pass
 *  `ignoreSet` for what a blank field would fall back to. */
export function llmContextSize(ep: ModelEndpointResponse, { ignoreSet = false } = {}): LlmBudget {
  const set = ignoreSet ? null : positiveInt(ep.extra?.[LLM_CONTEXT_SIZE_KEY]);
  if (set !== null) return { value: set, source: "set" };
  if (ep.context_size_detection_pending) return { value: null, source: "detecting" };
  const detected = positiveInt(ep.detected_max_llm_context_size);
  if (detected !== null) return { value: detected, source: "detected" };
  return { value: positiveInt(ep.default_max_llm_context_size), source: "default" };
}

/** The default output budget of an LLM endpoint: admin-set, else MAX_OUTPUT_TOKENS. */
export function llmOutputTokens(ep: ModelEndpointResponse, { ignoreSet = false } = {}): LlmBudget {
  const set = ignoreSet ? null : positiveInt(ep.extra?.[LLM_OUTPUT_TOKENS_KEY]);
  if (set !== null) return { value: set, source: "set" };
  return { value: positiveInt(ep.default_max_output_tokens), source: "default" };
}

const BUDGET_SOURCE_LABEL: Record<LlmBudgetSource, string> = {
  set: "set",
  detected: "detected",
  default: "system default",
  detecting: "detecting…",
};

/** `refetchInterval` for an endpoint list: an LLM endpoint write re-probes
 *  /v1/models after responding, so poll until the detected windows are back
 *  rather than leave "Detecting…" on screen. */
export function refetchWhileDetecting(query: {
  state: { data?: ModelEndpointResponse[] };
}): number | false {
  return query.state.data?.some((ep) => ep.context_size_detection_pending) ? 2000 : false;
}

/** "131,072 (detected)", "8,192 (system default)", "Detecting…" — for display. */
export function formatLlmBudget(budget: LlmBudget): string {
  if (budget.source === "detecting") return "Detecting…";
  if (budget.value === null) return "System default";
  return `${budget.value.toLocaleString("en-US")} (${BUDGET_SOURCE_LABEL[budget.source]})`;
}

/** Pull the two LLM budget keys out of `extra` into form-field strings. */
export function splitModelEndpointLlmContext(extra: Record<string, unknown>): {
  llmContext: LlmContextFields;
  extra: Record<string, unknown>;
} {
  const { [LLM_CONTEXT_SIZE_KEY]: ctx, [LLM_OUTPUT_TOKENS_KEY]: out, ...rest } = extra;
  const asField = (v: unknown) => (typeof v === "number" && Number.isFinite(v) ? String(v) : "");
  return {
    llmContext: { maxContextSize: asField(ctx), maxOutputTokens: asField(out) },
    extra: rest,
  };
}

/** Merge the two LLM budget fields back into `extra`. Blank clears the override
 *  (deletes the key → server falls back to the global default); a non-blank
 *  value is sent as a number for the server to validate as a positive int. */
export function mergeModelEndpointLlmContext(
  extra: Record<string, unknown>,
  fields: LlmContextFields,
): Record<string, unknown> {
  const result = { ...extra };
  const apply = (key: string, raw: string) => {
    const trimmed = raw.trim();
    if (trimmed === "") {
      delete result[key];
      return;
    }
    const n = Number(trimmed);
    if (Number.isFinite(n)) result[key] = n;
    else delete result[key];
  };
  apply(LLM_CONTEXT_SIZE_KEY, fields.maxContextSize);
  apply(LLM_OUTPUT_TOKENS_KEY, fields.maxOutputTokens);
  return result;
}

// OpenAI's reasoning_effort levels, from no reasoning to the most. An LLM
// endpoint's default level is stored in `extra` and edited as its own select,
// kept out of the raw "Extra (JSON)" box like the token budgets. Its
// `reasoning_effort_map` stays in Extra. Backend: core/llm/reasoning.py.
export const REASONING_EFFORT_KEY = "reasoning_effort";
export const REASONING_EFFORTS = ["none", "minimal", "low", "medium", "high", "xhigh"] as const;
export type ReasoningEffort = (typeof REASONING_EFFORTS)[number];

function isReasoningEffort(value: unknown): value is ReasoningEffort {
  return typeof value === "string" && (REASONING_EFFORTS as readonly string[]).includes(value);
}

/** Pull an LLM endpoint's default reasoning level out of `extra` ("" for none).
 *  A value that is no level stays in `extra`, so a save never drops it unseen. */
export function splitModelEndpointReasoningEffort(extra: Record<string, unknown>): {
  reasoningEffort: ReasoningEffort | "";
  extra: Record<string, unknown>;
} {
  const { [REASONING_EFFORT_KEY]: effort, ...rest } = extra;
  if (!isReasoningEffort(effort)) return { reasoningEffort: "", extra };
  return { reasoningEffort: effort, extra: rest };
}

/** Put the selected level back into `extra`; none leaves `extra` as it is. */
export function mergeModelEndpointReasoningEffort(
  extra: Record<string, unknown>,
  reasoningEffort: ReasoningEffort | "",
): Record<string, unknown> {
  return reasoningEffort ? { ...extra, [REASONING_EFFORT_KEY]: reasoningEffort } : extra;
}

/** Pull the optional STT language hint out of `extra` into its own form field. */
export function splitModelEndpointSttLanguage(extra: Record<string, unknown>): {
  languageHint: string;
  extra: Record<string, unknown>;
} {
  const { [STT_LANGUAGE_KEY]: language, ...rest } = extra;
  return {
    languageHint: typeof language === "string" ? language : "",
    extra: rest,
  };
}

/** Merge a blank-or-string STT language hint back into the endpoint's `extra`. */
export function mergeModelEndpointSttLanguage(
  extra: Record<string, unknown>,
  languageHint: string,
): Record<string, unknown> {
  const result = { ...extra };
  const normalized = languageHint.trim();
  if (normalized) result[STT_LANGUAGE_KEY] = normalized;
  else delete result[STT_LANGUAGE_KEY];
  return result;
}

/** Pull MOSS speaker normalization out of raw endpoint extra for its dedicated control. */
export function splitModelEndpointMossSpeakerAware(extra: Record<string, unknown>): {
  mossSpeakerAware: boolean;
  extra: Record<string, unknown>;
} {
  const { [MOSS_SPEAKER_AWARE_KEY]: speakerAware, ...rest } = extra;
  return {
    mossSpeakerAware: speakerAware === true,
    extra: rest,
  };
}

/** Enable MOSS speaker normalization; absence preserves the raw provider response. */
export function mergeModelEndpointMossSpeakerAware(
  extra: Record<string, unknown>,
  enabled: boolean,
): Record<string, unknown> {
  const result = { ...extra };
  if (enabled) result[MOSS_SPEAKER_AWARE_KEY] = true;
  else delete result[MOSS_SPEAKER_AWARE_KEY];
  return result;
}

// Which client class an endpoint is built with — a control key inside `extra`
// (see di/factories.py:make_component_factory), surfaced here as a per-type
// "Vendor" dropdown instead of free-text JSON. Options mirror the registries
// in openrag/services/inference/*.py; defaults mirror openrag/di/container.py.
export const IMPLEMENTATION_KEY = "implementation";

export const VENDOR_OPTIONS_BY_TYPE: Record<ModelType, string[]> = {
  embedder: ["vllm", "ollama", "tei"],
  reranker: ["infinity", "openai", "tei"],
  llm: ["vllm", "ollama"],
  vlm: ["vllm"],
  // STT uses the OpenAI-compatible audio-transcription API directly; there
  // is no model-client implementation to select.
  stt: [],
};

export const DEFAULT_VENDOR_BY_TYPE: Record<ModelType, string> = {
  embedder: "vllm",
  reranker: "infinity",
  llm: "vllm",
  vlm: "vllm",
  stt: "",
};

/** Pull the vendor/`implementation` control key out of `extra` into a form field. */
export function splitModelEndpointImplementation(extra: Record<string, unknown>): {
  implementation: string;
  extra: Record<string, unknown>;
} {
  const { [IMPLEMENTATION_KEY]: implementation, ...rest } = extra;
  return {
    implementation: typeof implementation === "string" ? implementation : "",
    extra: rest,
  };
}

/** Merge the vendor field back into `extra`. Blank omits the key entirely
 *  (server falls back to its own `default_impl` per model type). */
export function mergeModelEndpointImplementation(
  extra: Record<string, unknown>,
  implementation: string,
): Record<string, unknown> {
  const result = { ...extra };
  if (implementation.trim()) {
    result[IMPLEMENTATION_KEY] = implementation.trim();
  } else {
    delete result[IMPLEMENTATION_KEY];
  }
  return result;
}

/** List endpoints (bare array). Optionally filter by model type. */
export function listModelEndpoints(modelType?: ModelType) {
  const qs = modelType ? `?model_type=${enc(modelType)}` : "";
  return request<ModelEndpointResponse[]>(`${BASE}/${qs}`);
}

export function getModelEndpoint(modelType: ModelType, name: string) {
  return request<ModelEndpointResponse>(`${BASE}/${enc(modelType)}/${enc(name)}`);
}

export function createModelEndpoint(data: CreateModelEndpointRequest) {
  return request<ModelEndpointResponse>(`${BASE}/`, {
    method: "POST",
    body: JSON.stringify(data),
  });
}

export function updateModelEndpoint(
  modelType: ModelType,
  name: string,
  data: UpdateModelEndpointRequest,
) {
  return request<ModelEndpointResponse>(`${BASE}/${enc(modelType)}/${enc(name)}`, {
    method: "PUT",
    body: JSON.stringify(data),
  });
}

/** One partition's already-indexed file count for an endpoint. */
export interface IndexedPartitionUsage {
  partition: string;
  file_count: number;
}

/** What an in-place edit of an embedder endpoint would strand (#762 C).
 *
 *  Empty means nothing is indexed against it yet, so the edit carries no
 *  retrieval risk and the confirmation can say so instead of warning anyway.
 */
export interface IndexedFileUsage {
  partitions: IndexedPartitionUsage[];
  total_files: number;
}

export function getModelEndpointIndexedUsage(modelType: ModelType, name: string) {
  return request<IndexedFileUsage>(`${BASE}/${enc(modelType)}/${enc(name)}/indexed-usage`);
}

export function setDefaultModelEndpoint(modelType: ModelType, name: string) {
  return request<ModelEndpointResponse>(
    `${BASE}/${enc(modelType)}/${enc(name)}/set-default`,
    { method: "POST" },
  );
}

export function revealModelEndpointApiKey(modelType: ModelType, name: string) {
  return request<RevealApiKeyResponse>(
    `${BASE}/${enc(modelType)}/${enc(name)}/reveal-api-key`,
    { method: "POST" },
  );
}

export function deleteModelEndpoint(modelType: ModelType, name: string) {
  return request<void>(`${BASE}/${enc(modelType)}/${enc(name)}`, {
    method: "DELETE",
  });
}

export interface ValidateModelEndpointRequest {
  endpoint: string;
  model_type?: ModelType;
  model_name?: string;
  timeout?: number;
  extra?: Record<string, unknown>;
  api_key?: string;
  stored_api_key_model_type?: ModelType;
  stored_api_key_name?: string;
}

/**
 * Probe endpoint values (reachability + whether the model is served) BEFORE
 * saving — validates exactly what's in the form, so typos / dead endpoints are
 * caught pre-save.
 */
export function validateModelEndpoint(data: ValidateModelEndpointRequest) {
  return request<ValidateModelEndpointResponse>(`${BASE}/validate`, {
    method: "POST",
    body: JSON.stringify(data),
  });
}

/** Validate an already-saved endpoint by (type, name) — used where only the
 *  stored endpoint reference is available (e.g. a partition's chat LLM). */
export function validateStoredModelEndpoint(modelType: ModelType, name: string) {
  return request<ValidateModelEndpointResponse>(
    `${BASE}/${enc(modelType)}/${enc(name)}/validate`,
    { method: "POST" },
  );
}

/**
 * Pick the endpoint a picker should pre-select: the one flagged `is_default`,
 * or the only one if exactly one is registered, otherwise none (let the user
 * choose). Lets selection fields show a concrete endpoint instead of sitting
 * empty when the choice is unambiguous.
 */
export function pickDefaultEndpoint(
  endpoints: ModelEndpointResponse[] | undefined | null,
): ModelEndpointResponse | undefined {
  if (!endpoints?.length) return undefined;
  return endpoints.find((e) => e.is_default) ?? (endpoints.length === 1 ? endpoints[0] : undefined);
}

/**
 * Display name for a partition's embedder. The backend stores the sentinel
 * `"default"` (resolved to the `is_default` endpoint at runtime); show the real
 * endpoint name instead — unless that endpoint is itself literally named
 * "default", or the default can't be resolved yet (then fall back to the raw value).
 */
export function resolveEmbedderName(
  value: string | null | undefined,
  embedderEndpoints: ModelEndpointResponse[] | undefined | null,
): string {
  if (value !== "default") return value || "—";
  return pickDefaultEndpoint(embedderEndpoints)?.name ?? "default";
}

/** The model an embedder reference currently runs, or null if unknown.
 *
 *  Endpoint names are labels and can be renamed (#770 cascades the rename to
 *  `partitions.embedder`, but a file's recorded provenance is a historical
 *  fact and is never rewritten). The model is what actually determines the
 *  vector space, so it — not the label — is what drift must be judged on.
 */
export function resolveEmbedderModel(
  value: string | null | undefined,
  embedderEndpoints: ModelEndpointResponse[] | undefined | null,
): string | null {
  if (!value) return null;
  const endpoint =
    value === "default"
      ? pickDefaultEndpoint(embedderEndpoints)
      : embedderEndpoints?.find((e) => e.name === value);
  return endpoint?.model_name ?? null;
}
