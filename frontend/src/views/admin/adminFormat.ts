import type { AdminRole, AdminUserStatus, AttachmentPhase } from "../../api/admin";

export const PHASE_ORDER: AttachmentPhase[] = [
  "queued",
  "parsing",
  "indexing",
  "retry_wait",
  "ready",
  "failed",
  "cleaning",
  "expired",
  "archived",
];

export const TERMINAL_PHASES = new Set<AttachmentPhase>([
  "ready",
  "failed",
  "expired",
  "archived",
]);

export const ACTIVE_PHASES: AttachmentPhase[] = [
  "queued",
  "parsing",
  "indexing",
  "retry_wait",
  "cleaning",
];

export const PHASE_META: Record<
  AttachmentPhase,
  { label: string; tone: "info" | "warn" | "success" | "danger" | "neutral" }
> = {
  queued: { label: "排队中", tone: "info" },
  parsing: { label: "解析中", tone: "info" },
  indexing: { label: "建索引中", tone: "info" },
  retry_wait: { label: "等待重试", tone: "warn" },
  ready: { label: "已就绪", tone: "success" },
  failed: { label: "已失败", tone: "danger" },
  cleaning: { label: "清理中", tone: "neutral" },
  expired: { label: "已过期", tone: "neutral" },
  archived: { label: "已归档", tone: "neutral" },
};

export const USER_STATUS_META: Record<
  AdminUserStatus,
  { label: string; tone: "success" | "warn" | "danger" | "info" }
> = {
  active: { label: "启用", tone: "success" },
  disabled: { label: "已停用", tone: "warn" },
  deleted: { label: "已软删除", tone: "danger" },
  purging: { label: "永久清理中", tone: "info" },
};

export const ROLE_META: Record<AdminRole, { label: string; tone: "info" | "neutral" }> = {
  admin: { label: "管理员", tone: "info" },
  user: { label: "普通用户", tone: "neutral" },
};

export const AUDIT_ACTION_LABELS: Record<string, string> = {
  "user.bootstrap_admin": "引导首位管理员",
  "user.create": "新增账号",
  "user.update": "修改账号",
  "user.reset_password": "管理员修改密码",
  "user.delete": "软删除账号",
  "user.restore": "恢复账号",
  "user.purge_requested": "发起永久删除",
  "user.purge_completed": "完成永久删除",
  "attachment.retry": "重试附件任务",
};

export function formatDateTime(value: string | null | undefined): string {
  if (!value) return "—";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  return new Intl.DateTimeFormat("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(parsed);
}

export function formatDurationMs(ms: number | null | undefined): string {
  if (ms === null || ms === undefined || Number.isNaN(ms)) return "";
  if (ms < 1000) return `${Math.round(ms)} ms`;
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)} 秒`;
  const minutes = Math.floor(ms / 60_000);
  const seconds = Math.round((ms % 60_000) / 1000);
  return `${minutes} 分 ${seconds} 秒`;
}

export function appendQueryParams(baseUrl: string, extra: Record<string, string>): string {
  try {
    const url = new URL(baseUrl, window.location.origin);
    for (const [key, val] of Object.entries(extra)) {
      if (val.trim()) {
        url.searchParams.set(key, val.trim());
      } else {
        url.searchParams.delete(key);
      }
    }
    if (baseUrl.startsWith("/")) {
      return `${url.pathname}${url.search}`;
    }
    return url.toString();
  } catch {
    return baseUrl;
  }
}

export function isAttachmentRetryable(att: {
  status: string;
  cleaned_at: string | null;
  expires_at: string;
  lease_expires_at: string | null;
}): boolean {
  if (att.status !== "failed" || att.cleaned_at) return false;
  const now = Date.now();
  const expires = new Date(att.expires_at).getTime();
  if (Number.isNaN(expires) || expires <= now) return false;
  if (att.lease_expires_at) {
    const lease = new Date(att.lease_expires_at).getTime();
    if (!Number.isNaN(lease) && lease > now) return false;
  }
  return true;
}
