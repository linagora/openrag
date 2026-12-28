import { request } from "./client";

// OpenRag ops endpoints (admin-only except health_check/version):
//   GET  /health_check           → "RAG API is up." (string)
//   GET  /version                → { version }
//   GET  /config                 → loaded settings (admin)
//   GET  /monitoring/metrics     → Prometheus text (admin; /metrics itself is
//                                  scraper-only, gated by METRICS_TOKEN)
//   GET  /actors/                → { actors: [...], complete, backend } Ray actors
//                                  (admin); always empty with backend "queue"
//   POST /actors/{name}/restart  → { message, actor_name, actor_id } (admin);
//                                  409 with backend "queue"

export interface VersionResponse {
  version: string;
}

export interface SystemConfig extends Record<string, unknown> {
  chainlit_enabled?: boolean;
  grafana_url?: string | null;
  super_admin_mode?: boolean;
}

export interface RayActor {
  actor_id: string;
  name: string;
  class_name: string;
  state: string;
  namespace: string;
}

export function healthCheck() {
  return request<string>("/health_check");
}

export function getVersion() {
  return request<VersionResponse>("/version");
}

export function getConfig() {
  return request<SystemConfig>("/config");
}

export function getMetrics() {
  return request<string>("/monitoring/metrics");
}

/** The indexing backend. The queue backend runs no Ray actors. */
export type IndexingBackend = "ray" | "queue";

export interface ActorList {
  actors: RayActor[];
  complete?: boolean;
  /** Absent from an API older than the queue backend: read it as "ray". */
  backend?: IndexingBackend;
}

export function listActors() {
  return request<ActorList>("/actors/");
}

/** Whether the actor views apply: not with the queue backend, which has none. */
export function runsRayActors(list: ActorList | undefined): boolean {
  return list?.backend !== "queue";
}

export function restartActor(name: string) {
  return request<{ message: string; actor_name: string; actor_id: string }>(
    `/actors/${encodeURIComponent(name)}/restart`,
    { method: "POST" },
  );
}
