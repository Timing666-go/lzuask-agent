import { ApiError } from "./client";
import type { ApiEnvelope, ErrorEnvelope } from "./types";

export type AdminRole = "user" | "admin";
export type AdminUserStatus = "active" | "disabled" | "deleted" | "purging";
export type AttachmentPhase =
  | "queued"
  | "parsing"
  | "indexing"
  | "retry_wait"
  | "ready"
  | "failed"
  | "cleaning"
  | "expired"
  | "archived";
export type AttachmentFilter = AttachmentPhase | "in_progress" | "";

export interface AdminUser {
  user_id: string;
  username: string;
  display_name: string;
  role: AdminRole;
  status: AdminUserStatus;
  created_at: string;
  updated_at: string;
  deleted_at: string | null;
}

export interface AdminUserPage {
  items: AdminUser[];
  total: number;
  limit: number;
  offset: number;
}

export interface AdminOverview {
  admin: AdminUser;
  active_users: number;
  attachment_counts: Partial<Record<AttachmentPhase, number>>;
  links: {
    health: string;
    readiness: string;
    logs: string;
    performance: string;
  };
}

export interface AdminAttachment {
  attachment_id: string;
  filename: string;
  user_id: string;
  username: string;
  conversation_id: string | null;
  status: string;
  phase: AttachmentPhase;
  attempts: number;
  lease_expires_at: string | null;
  next_attempt_at: string | null;
  expires_at: string;
  cleaned_at: string | null;
  error: string | null;
  created_at: string;
  updated_at: string;
}

export interface AdminAttachmentPage {
  items: AdminAttachment[];
  total: number;
  limit: number;
  offset: number;
}

export interface AdminAttachmentEvent {
  id: number;
  phase: AttachmentPhase;
  attempt: number;
  code: string | null;
  duration_ms: number | null;
  created_at: string;
  request_id: string | null;
  logs_url: string;
}

export interface AdminAttachmentDetail {
  attachment: AdminAttachment;
  logs_url: string;
  events: AdminAttachmentEvent[];
  limit: number;
  offset: number;
}

export interface AdminAuditEvent {
  id: number;
  actor_user_id: string;
  action: string;
  target_id: string;
  request_id: string;
  details: Record<string, unknown>;
  created_at: string;
}

export interface AdminAuditPage {
  items: AdminAuditEvent[];
  limit: number;
  offset: number;
}

export interface HealthProbe {
  ok: boolean;
  status: string;
  checks?: Record<string, string>;
  latencyMs: number;
  error?: string;
}

const API_BASE = (import.meta.env.VITE_API_BASE_URL ?? "").replace(/\/$/, "");

function reqId(): string {
  const value = globalThis.crypto?.randomUUID?.() ?? `${Date.now()}_${Math.random()}`;
  return `adm_${value}`;
}

async function adminRequest<T>(
  path: string,
  init: RequestInit = {},
  timeoutMs = 15_000,
): Promise<T> {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), timeoutMs);
  const signal = init.signal ? AbortSignal.any([init.signal, controller.signal]) : controller.signal;
  const method = (init.method ?? "GET").toUpperCase();
  const isWrite = method === "POST" || method === "PATCH" || method === "DELETE";
  const hasBody = init.body !== undefined;

  try {
    const response = await fetch(`${API_BASE}${path}`, {
      ...init,
      method,
      credentials: "include",
      signal,
      headers: {
        Accept: "application/json",
        "X-Request-ID": reqId(),
        ...(isWrite ? { "X-Admin-Action": "1" } : {}),
        ...(hasBody ? { "Content-Type": "application/json" } : {}),
        ...init.headers,
      },
    });

    if (response.status === 204) {
      return undefined as T;
    }

    const payload = (await response.json().catch(() => null)) as
      | ApiEnvelope<T>
      | ErrorEnvelope
      | null;

    if (!response.ok) {
      const err = payload as ErrorEnvelope | null;
      throw new ApiError(
        err?.error?.message ?? "管理请求失败，请稍后重试。",
        response.status,
        err?.error?.code ?? "HTTP_ERROR",
        err?.request_id,
      );
    }

    if (!payload || !("data" in payload)) {
      throw new ApiError("服务返回了无法识别的数据。", 502, "INVALID_RESPONSE");
    }
    return payload.data;
  } catch (error) {
    if (error instanceof ApiError) throw error;
    if (error instanceof DOMException && error.name === "AbortError") {
      throw new ApiError("请求超时，请稍后重试。", 0, "TIMEOUT");
    }
    throw new ApiError("无法连接管理服务，请检查网络或后端状态。", 0, "NETWORK_ERROR");
  } finally {
    window.clearTimeout(timer);
  }
}

export async function probeEndpoint(path: "/healthz" | "/readyz", signal?: AbortSignal): Promise<HealthProbe> {
  const started = performance.now();
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), 4_000);
  try {
    const endpoint = path === "/readyz" ? "/api/v1/admin/readiness" : path;
    const response = await fetch(`${API_BASE}${endpoint}`, {
      credentials: "include",
      headers: { Accept: "application/json" },
      signal: signal ? AbortSignal.any([signal, controller.signal]) : controller.signal,
    });
    const data = await response.json().catch((error) => {
      if (controller.signal.aborted || signal?.aborted) throw error;
      return null;
    });
    const latencyMs = Math.round(performance.now() - started);
    const checks = data?.checks;
    const readyChecksValid = checks && typeof checks === "object" && !Array.isArray(checks)
      && Object.keys(checks).length > 0 && Object.values(checks).every((value) => typeof value === "string");
    if (path === "/healthz" ? data?.status !== "ok" : !readyChecksValid || !["ready", "degraded"].includes(data?.status)) {
      return { ok: false, status: response.ok ? "响应无效" : `HTTP ${response.status}`, latencyMs };
    }
    return {
      ok: response.ok && data.status !== "degraded",
      status: response.ok || data.status === "degraded" ? data.status : `HTTP ${response.status}`,
      checks: readyChecksValid ? checks : undefined,
      latencyMs,
    };
  } catch (error) {
    return {
      ok: false,
      status: controller.signal.aborted ? "检测超时" : "无法连接",
      latencyMs: Math.round(performance.now() - started),
      error: error instanceof Error ? error.message : "连接失败",
    };
  } finally {
    window.clearTimeout(timer);
  }
}

export const adminApi = {
  getOverview(signal?: AbortSignal): Promise<AdminOverview> {
    return adminRequest<AdminOverview>("/api/v1/admin/overview", { signal });
  },

  listUsers(params: {
    q?: string;
    status?: AdminUserStatus | "";
    limit?: number;
    offset?: number;
  }, signal?: AbortSignal): Promise<AdminUserPage> {
    const qs = new URLSearchParams();
    if (params.q?.trim()) qs.set("q", params.q.trim());
    if (params.status) qs.set("status", params.status);
    qs.set("limit", String(params.limit ?? 25));
    qs.set("offset", String(params.offset ?? 0));
    return adminRequest<AdminUserPage>(`/api/v1/admin/users?${qs}`, { signal });
  },

  getUser(userId: string, signal?: AbortSignal): Promise<AdminUser> {
    return adminRequest<AdminUser>(`/api/v1/admin/users/${encodeURIComponent(userId)}`, { signal });
  },

  createUser(body: {
    username: string;
    display_name: string;
    role: AdminRole;
    password: string;
  }): Promise<AdminUser> {
    return adminRequest<AdminUser>("/api/v1/admin/users", {
      method: "POST",
      body: JSON.stringify(body),
    });
  },

  updateUser(
    userId: string,
    body: Partial<{
      username: string;
      display_name: string;
      role: AdminRole;
      status: "active" | "disabled";
    }>,
  ): Promise<AdminUser> {
    return adminRequest<AdminUser>(`/api/v1/admin/users/${encodeURIComponent(userId)}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    });
  },

  resetUserPassword(userId: string, newPassword: string): Promise<AdminUser> {
    return adminRequest<AdminUser>(
      `/api/v1/admin/users/${encodeURIComponent(userId)}/reset-password`,
      { method: "POST", body: JSON.stringify({ new_password: newPassword }) },
    );
  },

  deleteUser(userId: string): Promise<AdminUser> {
    return adminRequest<AdminUser>(`/api/v1/admin/users/${encodeURIComponent(userId)}`, {
      method: "DELETE",
    });
  },

  restoreUser(userId: string): Promise<AdminUser> {
    return adminRequest<AdminUser>(
      `/api/v1/admin/users/${encodeURIComponent(userId)}/restore`,
      { method: "POST" },
    );
  },

  purgeUser(userId: string, confirmUsername: string): Promise<AdminUser> {
    return adminRequest<AdminUser>(
      `/api/v1/admin/users/${encodeURIComponent(userId)}/purge`,
      {
        method: "POST",
        body: JSON.stringify({ confirm_username: confirmUsername }),
      },
    );
  },

  listAudit(params: {
    target_id?: string;
    limit?: number;
    offset?: number;
  }, signal?: AbortSignal): Promise<AdminAuditPage> {
    const qs = new URLSearchParams();
    if (params.target_id?.trim()) qs.set("target_id", params.target_id.trim());
    qs.set("limit", String(params.limit ?? 25));
    qs.set("offset", String(params.offset ?? 0));
    return adminRequest<AdminAuditPage>(`/api/v1/admin/audit?${qs}`, { signal });
  },

  listAttachments(params: {
    phase?: AttachmentFilter;
    q?: string;
    user_id?: string;
    created_from?: string;
    created_to?: string;
    limit?: number;
    offset?: number;
  }, signal?: AbortSignal): Promise<AdminAttachmentPage> {
    const qs = new URLSearchParams();
    if (params.phase) qs.set("phase", params.phase);
    if (params.q?.trim()) qs.set("q", params.q.trim());
    if (params.user_id?.trim()) qs.set("user_id", params.user_id.trim());
    if (params.created_from) qs.set("created_from", params.created_from);
    if (params.created_to) qs.set("created_to", params.created_to);
    qs.set("limit", String(params.limit ?? 25));
    qs.set("offset", String(params.offset ?? 0));
    return adminRequest<AdminAttachmentPage>(`/api/v1/admin/attachments?${qs}`, { signal });
  },

  getAttachmentDetail(
    attachmentId: string,
    params: { limit?: number; offset?: number } = {},
    signal?: AbortSignal,
  ): Promise<AdminAttachmentDetail> {
    const qs = new URLSearchParams();
    qs.set("limit", String(params.limit ?? 50));
    qs.set("offset", String(params.offset ?? 0));
    return adminRequest<AdminAttachmentDetail>(
      `/api/v1/admin/attachments/${encodeURIComponent(attachmentId)}?${qs}`,
      { signal },
    );
  },

  retryAttachment(attachmentId: string): Promise<AdminAttachment> {
    return adminRequest<AdminAttachment>(
      `/api/v1/admin/attachments/${encodeURIComponent(attachmentId)}/retry`,
      { method: "POST" },
    );
  },
};
