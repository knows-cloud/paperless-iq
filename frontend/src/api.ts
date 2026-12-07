/** API client for Paperless IQ backend. */

const BASE = "/api";

const TOKEN_KEY = "piq_session_token";

function getStoredToken(): string | null {
  return localStorage.getItem(TOKEN_KEY);
}

export function setStoredToken(token: string): void {
  localStorage.setItem(TOKEN_KEY, token);
}

export function clearStoredToken(): void {
  localStorage.removeItem(TOKEN_KEY);
}

async function request<T>(path: string, options?: RequestInit): Promise<T> {
  const token = getStoredToken();
  const authHeaders: Record<string, string> = token
    ? { Authorization: `Bearer ${token}` }
    : {};

  const resp = await fetch(`${BASE}${path}`, {
    headers: { "Content-Type": "application/json", ...authHeaders, ...options?.headers },
    ...options,
  });

  if (resp.status === 401) {
    // Token expired or invalid — clear it and notify the app to show login
    clearStoredToken();
    window.dispatchEvent(new CustomEvent("piq-logout"));
    throw new Error("Session expired — please log in again.");
  }

  if (!resp.ok) {
    const body = await resp.json().catch(() => ({ detail: resp.statusText }));
    const detail = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail ?? resp.statusText);
    throw new Error(detail);
  }
  return resp.json();
}

/** Like `request` but returns a Blob (for binary content like PDFs/images). */
async function requestBlob(path: string): Promise<Blob> {
  const token = getStoredToken();
  const authHeaders: Record<string, string> = token
    ? { Authorization: `Bearer ${token}` }
    : {};
  const resp = await fetch(`${BASE}${path}`, { headers: authHeaders });
  if (resp.status === 401) {
    clearStoredToken();
    window.dispatchEvent(new CustomEvent("piq-logout"));
    throw new Error("Session expired — please log in again.");
  }
  if (!resp.ok) {
    throw new Error(`HTTP ${resp.status}: ${resp.statusText}`);
  }
  return resp.blob();
}

export interface PaperlessEntity { id: number; name: string; }
export interface PaperlessCustomField {
  id: number;
  name: string;
  data_type: string;
  extra_data?: {
    select_options?: Array<{
      id: string;
      label: string;
    }>;
    default_currency?: string | null;
  };
}
export interface DocumentItem {
  id: number; title: string; correspondent: number | null;
  document_type: number | null; tags: number[]; created: string; added: string;
}
export interface PagedResult<T> { items: T[]; total: number; page: number; page_size: number; }

export interface MetadataSuggestionResponse {
  id: string;
  document_id: number;
  status: string;
  title: string | null;
  tags: string[];
  correspondent: string | null;
  document_type: string | null;
  storage_path: string | null;
  custom_fields: Record<string, unknown>;
  llm_provider: string;
  llm_model: string;
  extracted_content?: string | null;
  original_ocr_content?: string | null;
}

export interface VisionAnalysisResult {
  suggestion: MetadataSuggestionResponse;
  extracted_content: string | null;
  original_ocr_content: string | null;
  page_count: number;
}

export interface ConnectionTestResult {
  status: "ok" | "error";
  detail?: string;
  version?: string;
}

export interface FireflyTestResult {
  status: "ok" | "error";
  detail?: string;
  version?: string;
  api_version?: string;
}

export interface FireflyInfo {
  connected: boolean;
  version?: string;
  url?: string;
  detail?: string;
}

export interface FireflyProfile { id: number; name: string; shop: string; parser: string; items: number; orders: number; }
export interface FireflyParser { key: string; shop: string; label: string; }
export interface FireflyUpload {
  id: number; profile_id: number; filename: string;
  rows_parsed: number; items_new: number; items_duplicate: number; rows_skipped: number;
  date_from: string | null; date_to: string | null; created_at: string | null; created_by: string;
  already_uploaded?: boolean; orders?: number; skipped?: Array<{ line: number; reason: string }>;
}
export interface FireflySplit {
  item_id: number; title: string; amount: string; category: string | null;
  category_source: string; rule_id: number | null; order_id: string; asin: string;
  shop_category: string; quantity: number; shop?: string;
  suggested?: string | null; suggested_source?: string | null;
}
export interface FireflyProposal {
  id: number; tx_group_id: number; tx_type: string; tx_date: string; amount: string; currency: string;
  description: string; counterparty: string; status: string; confidence: "high" | "medium" | "low";
  reasons: string[]; order_ids: string[]; splits: FireflySplit[]; error: string | null; updated_at: string | null;
  applied_at: string | null; revertible: boolean;
}
export interface FireflyStatusResult { changed: number; learned_rules: number; skipped: Array<{ id: number; reason: string }>; }
export interface FireflySample { token: string; population: number; sample: FireflyProposal[]; }
export interface FireflySampleCorrection {
  rule_id: number | null; suggested: string | null; suggested_source: string | null; shop_category: string;
  proposals: number[]; corrected_to: string[];
  rule: { id: number; kind: string; pattern: string; category: string; source: string } | null;
}
export interface FireflySampleCommit extends Partial<FireflyStatusResult> {
  approved: boolean; corrected: number; corrections: FireflySampleCorrection[];
}
export interface FireflyProposalList { total: number; items: FireflyProposal[]; counts: Record<string, number>; }
export interface FireflyMatchStats {
  orders_total: number; orders_matched: number; transactions_matched: number;
  proposals_created: number; proposals_updated: number; proposals_kept: number; proposals_removed: number;
  skipped_already_split: number; refunds_unmatched: number; llm_queries: number; llm_rules_created: number;
  by_confidence: Record<string, number>;
  unmatched_orders: Array<{ order_id: string; order_date: string; total: string; items: number; profile_id: number }>;
}
export interface FireflyMatchState {
  job: "match" | "apply" | "revert" | null;
  running: boolean;
  progress?: { done: number; total: number } | null; started_at: string | null; finished_at: string | null;
  stats: (FireflyMatchStats & { applied?: number; reverted?: number; failed?: number; errors?: Array<{ id: number; error: string }> }) | null;
  error: string | null;
}
export interface FireflyRule {
  id: number; kind: "asin" | "shop_category_prefix" | "keyword"; pattern: string; category: string;
  source: "manual" | "learned" | "llm"; items: number; created_at: string | null;
}
export interface FireflyOrderSummary {
  items: number; orders: number; items_with_shop_category: number;
  months: Array<{ month: string; profile_id: number; orders: number; items: number; total: string }>;
}

export interface VersionInfo {
  version: string;
  update_available: boolean;
  latest_version?: string;
  releases_url?: string;
}

export interface AuthMeResponse {
  user: string | null;
  auth_required: boolean;
}

export interface UserPermissions {
  username: string;
  ng_admin: boolean;
  can_access: boolean;
  can_view_queue: boolean;
  can_approve: boolean;
  can_analyze: boolean;
  can_discover: boolean;
  can_settings: boolean;
  can_groom: boolean;
  can_firefly: boolean;
  updated_at?: string | null;
  has_piq_record?: boolean;
}

export interface GroomingEntity {
  entity_type: string;
  entity_id: number;
  name: string;
  doc_count: number;
  description: string | null;
  description_source: "user" | "llm";
  excluded: boolean;
  forced_excluded: boolean;
  embedding_stored: boolean;
  description_updated_at: string | null;
}

export interface DedupCluster {
  entities: Array<{
    entity_id: number;
    name: string;
    has_description: boolean;
    embedding_stored: boolean;
  }>;
  signal: "name" | "embedding";
  similarity: number;
}

export interface GenerateStatus {
  running: boolean;
  done: number;
  total: number;
  current_entity: string;
  cancelled: boolean;
}

export interface EmbedPendingResponse {
  count: number;
  oldest_dirty_since: string | null;
}

export interface ScanCandidate {
  entity_type: string;
  entity_name: string;
  document_id: number;
  document_title: string;
  action: "add" | "remove" | "replace" | "review";
  score: number;
  cohort_percentile: number | null;
  replacement_entity_name?: string | null;
  deeplink_url: string;
}

export interface ScanSummary {
  added: number;
  removed: number;
  replaced: number;
  review: number;
  skipped_dismissed: number;
  skipped_pending: number;
  capped: number;
}

export interface ScanStatus {
  running: boolean;
  done: number;
  total: number;
  current_entity: string;
  last_run_at: string | null;
  last_summary: ScanSummary | null;
}

export interface GroomingEvidenceAction {
  action: "add" | "remove" | "replace" | "review";
  entity_type: string;
  entity_id: number;
  entity_name: string;
  score: number;
  cohort_percentile: number | null;
  reason?: string | null;
  best_passage: string;
  replacement_entity_id?: number;
  replacement_entity_name?: string | null;
  replacement_score?: number;
}

export interface GroomingEvidence {
  actions: GroomingEvidenceAction[];
  base_tags: string[];
  scanned_at: string;
}

export const api = {
  // Auth
  getMe: () =>
    fetch(`${BASE}/auth/me`, {
      headers: getStoredToken() ? { Authorization: `Bearer ${getStoredToken()}` } : {},
    }).then(r => r.json()) as Promise<AuthMeResponse>,

  login: (username: string, password: string) =>
    fetch(`${BASE}/auth/login`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, password }),
    }).then(async r => {
      if (!r.ok) {
        const body = await r.json().catch(() => ({ detail: r.statusText }));
        throw new Error(typeof body.detail === "string" ? body.detail : "Login failed");
      }
      return r.json() as Promise<{ token: string; user: string }>;
    }),

  logout: () => {
    const result = request<{ detail: string }>("/auth/logout", { method: "POST" });
    clearStoredToken();
    return result;
  },

  getSettings: () => request<Record<string, unknown>>("/settings"),
  updateSettings: (data: Record<string, unknown>) =>
    request<Record<string, unknown>>("/settings", { method: "PUT", body: JSON.stringify(data) }),

  getQueue: (params?: Record<string, string>) => {
    const qs = params ? "?" + new URLSearchParams(params).toString() : "";
    return request<{ items: unknown[]; total: number }>(`/queue${qs}`);
  },
  approveItem: (id: string, opts?: { edits?: Record<string, unknown>; merge_tags?: boolean; create_missing?: boolean; apply_content?: boolean }) =>
    request(`/queue/${id}/approve`, { method: "POST", body: JSON.stringify(opts ?? {}) }),
  rejectItem: (id: string) =>
    request(`/queue/${id}/reject`, { method: "POST" }),
  emptyQueue: () =>
    request<{ rejected_count: number }>("/queue/empty", { method: "POST" }),
  reanalyzeItem: (suggestionId: string) =>
    request("/queue/reanalyze", { method: "POST", body: JSON.stringify({ suggestion_id: suggestionId }) }),
  reanalyzeAll: () =>
    request<{ detail: string }>("/queue/reanalyze-all", { method: "POST" }),
  getDocumentTags: (documentId: number) =>
    request<string[]>(`/documents/${documentId}/tags`),

  getAuditLog: (params?: Record<string, string>) => {
    const qs = params ? "?" + new URLSearchParams(params).toString() : "";
    return request<{ items: unknown[]; total: number; page: number; page_size: number }>(`/audit${qs}`);
  },

  exportAuditLog: (params?: Record<string, string>, fmt: "csv" | "json" = "csv") => {
    const p = { ...(params ?? {}), fmt };
    // Strip empty values so they don't become spurious filter params
    const filtered: Record<string, string> = {};
    for (const [k, v] of Object.entries(p)) { if (v) filtered[k] = v; }
    const qs = "?" + new URLSearchParams(filtered).toString();
    const token = getStoredToken();
    const authHeaders: Record<string, string> = token ? { Authorization: `Bearer ${token}` } : {};
    return fetch(`${BASE}/audit/export${qs}`, { headers: authHeaders })
      .then(async r => {
        if (!r.ok) throw new Error(`Export failed: ${r.statusText}`);
        return r.blob();
      });
  },

  search: (q: string, topN = 5) =>
    request<{ results: unknown[]; query: string }>(`/search?q=${encodeURIComponent(q)}&top_n=${topN}`),

  deleteDiscoverSession: (sessionId: string) =>
    request<{ deleted: string }>(`/discover/sessions/${sessionId}`, { method: "DELETE" }),

  discover: (
    question: string,
    topN = 5,
    sessionId: string | null = null,
    history: Array<{ role: string; content: string }> = [],
  ) =>
    request<{ answer: string; sources: Array<{ document_id: number; title: string; score: number; deeplink_url: string; snippet: string }>; question: string; session_id: string | null }>(
      "/discover", { method: "POST", body: JSON.stringify({ question, top_n: topN, session_id: sessionId, history }) }
    ),

  analyze: (documentId: number, overrides?: Record<string, unknown>) =>
    request<MetadataSuggestionResponse>("/analyze", { method: "POST", body: JSON.stringify({ document_id: documentId, ...overrides }) }),

  analyzeVision: (body: { document_id: number; include_content: boolean; max_pages?: number | null }) =>
    request<VisionAnalysisResult>("/analyze/vision", { method: "POST", body: JSON.stringify(body) }),

  getDocumentPageCount: (documentId: number) =>
    request<{ page_count: number }>(`/documents/${documentId}/page-count`),

  updateDocumentContent: (documentId: number, content: string) =>
    request<{ ok: boolean }>(`/documents/${documentId}/content`, {
      method: "PATCH",
      body: JSON.stringify({ content }),
    }),

  getOllamaVisionSupport: () =>
    request<{ supported: boolean | null; reason?: string }>("/ollama/vision-support"),

  exportConfig: () => request<Record<string, unknown>>("/config/export"),
  importConfig: (data: Record<string, unknown>) =>
    request<{ applied: string[]; skipped: unknown[] }>("/config/import", { method: "POST", body: JSON.stringify(data) }),
  translatePrompt: (text: string, targetLanguage: string) =>
    request<{ translated: string }>("/translate-prompt", { method: "POST", body: JSON.stringify({ text, target_language: targetLanguage }) }),

  testPaperlessConnection: () => request<ConnectionTestResult>("/paperless/test"),
  getFireflyInfo: () => request<FireflyInfo>("/firefly/info"),
  getFireflyParsers: () => request<FireflyParser[]>("/firefly/parsers"),
  getFireflyProfiles: () => request<FireflyProfile[]>("/firefly/profiles"),
  createFireflyProfile: (name: string, parser: string) =>
    request<FireflyProfile>("/firefly/profiles", { method: "POST", body: JSON.stringify({ name, parser }) }),
  deleteFireflyProfile: (id: number) => request<{ detail: string }>(`/firefly/profiles/${id}`, { method: "DELETE" }),
  uploadFireflyOrders: (profileId: number, filename: string, content: string) =>
    request<FireflyUpload>("/firefly/uploads", { method: "POST", body: JSON.stringify({ profile_id: profileId, filename, content }) }),
  getFireflyUploads: () => request<FireflyUpload[]>("/firefly/uploads"),
  deleteFireflyUpload: (id: number) => request<{ detail: string }>(`/firefly/uploads/${id}`, { method: "DELETE" }),
  getFireflyOrderSummary: () => request<FireflyOrderSummary>("/firefly/orders/summary"),
  getFireflyCategories: () => request<string[]>("/firefly/categories"),
  getFireflyRules: () => request<FireflyRule[]>("/firefly/rules"),
  createFireflyRule: (kind: string, pattern: string, category: string) =>
    request<FireflyRule>("/firefly/rules", { method: "POST", body: JSON.stringify({ kind, pattern, category }) }),
  updateFireflyRule: (id: number, category: string) =>
    request<FireflyRule>(`/firefly/rules/${id}`, { method: "PUT", body: JSON.stringify({ category }) }),
  confirmFireflyRules: (ids: number[]) =>
    request<{ confirmed: number }>("/firefly/rules/confirm", { method: "POST", body: JSON.stringify({ ids }) }),
  deleteFireflyRule: (id: number) => request<{ detail: string }>(`/firefly/rules/${id}`, { method: "DELETE" }),
  startFireflyMatch: () => request<FireflyMatchState>("/firefly/match", { method: "POST" }),
  getFireflyMatch: () => request<FireflyMatchState>("/firefly/job"),
  applyFireflyProposals: (ids?: number[]) =>
    request<FireflyMatchState>("/firefly/apply", { method: "POST", body: JSON.stringify({ ids: ids ?? null }) }),
  revertFireflyProposals: (ids?: number[]) =>
    request<FireflyMatchState>("/firefly/revert", { method: "POST", body: JSON.stringify({ ids: ids ?? null }) }),
  editFireflySplit: (proposalId: number, index: number, category: string) =>
    request<FireflyProposal>(`/firefly/proposals/${proposalId}/splits/${index}`, { method: "PUT", body: JSON.stringify({ category }) }),
  changeFireflyStatus: (ids: number[], action: "approve" | "reject" | "reset") =>
    request<FireflyStatusResult>("/firefly/proposals/status", { method: "POST", body: JSON.stringify({ ids, action }) }),
  drawFireflySample: (confidence = "high") =>
    request<FireflySample>("/firefly/proposals/sample", { method: "POST", body: JSON.stringify({ confidence }) }),
  commitFireflySample: (token: string) =>
    request<FireflySampleCommit>(`/firefly/proposals/sample/${token}/commit`, { method: "POST" }),
  getFireflyProposals: (params: { status?: string; confidence?: string; limit?: number; offset?: number }) => {
    const q = new URLSearchParams();
    for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== "") q.set(k, String(v));
    return request<FireflyProposalList>(`/firefly/proposals?${q.toString()}`);
  },
  testFireflyConnection: (url: string, token: string) =>
    request<FireflyTestResult>("/firefly/test", { method: "POST", body: JSON.stringify({ url, token }) }),
  enqueueSuggestion: (suggestion: MetadataSuggestionResponse) =>
    request<MetadataSuggestionResponse>("/queue", { method: "POST", body: JSON.stringify(suggestion) }),

  // Paperless NGX proxy
  getTags: () => request<PaperlessEntity[]>("/paperless/tags"),
  getCorrespondents: () => request<PaperlessEntity[]>("/paperless/correspondents"),
  getDocumentTypes: () => request<PaperlessEntity[]>("/paperless/document_types"),
  getCustomFields: () => request<PaperlessCustomField[]>("/paperless/custom_fields"),
  getStoragePaths: () => request<PaperlessEntity[]>("/paperless/storage_paths"),
  getTheme: () => request<{ primary_color: string; sidebar_from: string; sidebar_to: string; font: string; font_size: string; text_color: string; bg_color: string; card_color: string; card_alt_hex: string; card_alt_opacity: number; nav_icons: Record<string, string>; ui_language: string; chip_color: string }>("/theme"),
  getStatus: () => request<{ llm_online: boolean; embed_online: boolean; queue_pending: number; queue_processing: number; embedded_chunks: number; total_documents: number; processing: Record<string, unknown>; paperless_url: string; paperless_public_url: string }>("/status"),
  getVersion: () => request<VersionInfo>("/version"),
  getDocumentPreview: (id: number) => requestBlob(`/documents/${id}/preview`),
  triggerReindex: () => request<{ detail: string }>("/reindex", { method: "POST" }),
  migrateVectorStore: () => request<{ migrated: number; memories_migrated: number; needs_reindex: boolean; detail: string }>("/vector/migrate", { method: "POST" }),
  reindexSince: (date: string) => request<{ detail: string; count: number }>("/reindex/since", {
    method: "POST",
    body: JSON.stringify({ modified_after: date }),
  }),
  registerWebhook: () => request<{ detail: string; callback_url: string }>("/webhook/register", { method: "POST" }),
  getTrackingStats: () => request<{ tracked_documents: number; suggestions_pending: number; suggestions_approved: number; suggestions_rejected: number }>("/tracking/stats"),
  resetTracking: () => request<{ cleared: number }>("/tracking/reset", { method: "POST" }),
  resetRejected: () => request<{ deleted_suggestions: number; cleared_tracking: number }>("/tracking/reset-rejected", { method: "POST" }),
  // Long-term memories
  getMemories: () =>
    request<Array<{ id: string; text: string; created_at: string; updated_at: string; source_session_id: string | null }>>("/memories"),
  updateMemory: (id: string, text: string) =>
    request<{ id: string; text: string }>(`/memories/${id}`, { method: "PUT", body: JSON.stringify({ text }) }),
  deleteMemory: (id: string) =>
    request<{ deleted: string }>(`/memories/${id}`, { method: "DELETE" }),
  clearMemories: () =>
    request<{ cleared: boolean }>("/memories", { method: "DELETE" }),

  // User permissions
  getMyPermissions: () => request<UserPermissions>("/piq-users/me"),
  listPiqUsers: () => request<UserPermissions[]>("/piq-users"),
  updatePiqUser: (username: string, perms: Omit<UserPermissions, "username" | "ng_admin" | "updated_at">) =>
    request<{ detail: string }>(`/piq-users/${encodeURIComponent(username)}`, {
      method: "PUT",
      body: JSON.stringify(perms),
    }),
  deletePiqUser: (username: string) =>
    request<{ detail: string }>(`/piq-users/${encodeURIComponent(username)}`, { method: "DELETE" }),

  getDocuments: (params?: Record<string, string | string[]>) => {
    const qs = new URLSearchParams();
    if (params) {
      for (const [key, val] of Object.entries(params)) {
        if (Array.isArray(val)) { for (const v of val) qs.append(key, v); }
        else qs.append(key, val);
      }
    }
    const qStr = qs.toString();
    return request<PagedResult<DocumentItem>>(`/documents${qStr ? "?" + qStr : ""}`);
  },

  // Grooming — entities + descriptions
  groomingListEntities: (entityType: string) =>
    request<GroomingEntity[]>(`/grooming/entities?entity_type=${entityType}`),
  groomingPatchEntity: (entityType: string, entityId: number, patch: { description?: string | null; excluded?: boolean }) =>
    request<GroomingEntity>(`/grooming/entities/${entityType}/${entityId}`, {
      method: "PATCH",
      body: JSON.stringify(patch),
    }),
  groomingGenerate: (body: { entity_type?: string; entity_id?: number; overwrite?: boolean }) =>
    request<{ description?: string; detail?: string; count?: number }>("/grooming/generate", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  groomingGenerateStatus: () => request<GenerateStatus>("/grooming/generate/status"),
  groomingGenerateCancel: () => request<{ detail: string }>("/grooming/generate/cancel", { method: "POST" }),

  // Grooming — dedup
  groomingDedupCandidates: (entityType: string) =>
    request<DedupCluster[]>(`/grooming/${entityType}/dedup`),
  groomingDedupDismiss: (entityType: string, entityId: number, otherEntityId: number) =>
    fetch(`${BASE}/grooming/${entityType}/dedup/dismiss`, {
      method: "POST",
      headers: { "Content-Type": "application/json", ...(getStoredToken() ? { Authorization: `Bearer ${getStoredToken()}` } : {}) },
      body: JSON.stringify({ entity_id: entityId, other_entity_id: otherEntityId }),
    }).then(() => undefined),
  groomingMerge: (entityType: string, keepId: number, removeIds: number[]) =>
    request<{ documents_updated: number; entities_deleted: number }>(`/grooming/${entityType}/merge`, {
      method: "POST",
      body: JSON.stringify({ keep_id: keepId, remove_ids: removeIds }),
    }),

  // Grooming — mismatch scan
  groomingScan: (body: { entity_types: string[]; dry_run: boolean }) =>
    request<{ dry_run: boolean; candidates?: ScanCandidate[]; detail?: string }>("/grooming/scan", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  groomingScanStatus: () => request<ScanStatus>("/grooming/scan/status"),

  // Embeddings (deferred re-embed)
  getEmbedPending: () => request<EmbedPendingResponse>("/embeddings/pending"),
  triggerEmbedRefresh: () => request<{ detail: string }>("/embeddings/refresh", { method: "POST" }),
};
