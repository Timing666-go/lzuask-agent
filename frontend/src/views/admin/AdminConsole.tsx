import { useCallback, useEffect, useState, type FormEvent } from "react";
import {
  adminApi,
  type AdminOverview,
  type AttachmentFilter,
} from "../../api/admin";
import { ApiError } from "../../api/client";
import type { User } from "../../api/types";
import { PRODUCT_NAME } from "../../branding";
import { AdminAttachmentsView } from "./AdminAttachmentsView";
import { AdminLogsView, AdminPerformanceView } from "./AdminOpsView";
import { AdminOverviewView } from "./AdminOverviewView";
import { AdminUsersView } from "./AdminUsersView";
import { PHASE_ORDER } from "./adminFormat";
import { useLatestRequest } from "./adminRequests";
import "./admin.css";

export function AdminLoginScreen({
  message,
  onLogin,
}: {
  message?: string;
  onLogin: (username: string, password: string) => Promise<void>;
}) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");
  const notice = error || message || "";

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (submitting) return;
    if (!username.trim() || !password) {
      setError("请输入管理员用户名和密码。");
      return;
    }
    setSubmitting(true);
    setError("");
    try {
      await onLogin(username.trim(), password);
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "登录失败，请稍后重试。");
      setSubmitting(false);
    }
  }

  return (
    <main className="admin-login-screen">
      <div className="admin-login-card">
        <div className="admin-login-header">
          <h1>管理台登录</h1>
          <p>{PRODUCT_NAME}</p>
        </div>

        {notice && <div className="admin-alert danger" role="alert">{notice}</div>}

        <form className="admin-form-stack" onSubmit={handleSubmit} noValidate>
          <label className="admin-field">
            <span>管理员账号</span>
            <input
              name="username"
              value={username}
              autoComplete="username"
              autoFocus
              disabled={submitting}
              placeholder="请输入管理员用户名"
              onChange={(e) => setUsername(e.target.value)}
            />
          </label>
          <label className="admin-field">
            <span>密码</span>
            <input
              name="password"
              type="password"
              value={password}
              autoComplete="current-password"
              disabled={submitting}
              placeholder="请输入管理员密码"
              onChange={(e) => setPassword(e.target.value)}
            />
          </label>
          <button type="submit" className="admin-btn primary admin-login-submit" disabled={submitting}>
            {submitting ? "正在验证身份…" : "登录管理台"}
          </button>
        </form>
        <a className="admin-inline-link small" href="/ops/" target="_blank" rel="noreferrer">打开运行监控 ↗</a>
      </div>
    </main>
  );
}

export type AdminTab = "overview" | "users" | "attachments" | "logs" | "performance";

const NAV_ITEMS: Array<{ id: AdminTab; label: string; path: string }> = [
  { id: "overview", label: "运行总览", path: "/admin/" },
  { id: "users", label: "账号管理", path: "/admin/users" },
  { id: "attachments", label: "附件任务", path: "/admin/attachments" },
  { id: "logs", label: "运行日志", path: "/admin/logs" },
  { id: "performance", label: "服务性能", path: "/admin/performance" },
];

function tabFromPath(pathname: string): AdminTab {
  const clean = pathname.replace(/\/+$/, "");
  if (clean === "/admin/users") return "users";
  if (clean === "/admin/attachments") return "attachments";
  if (clean === "/admin/logs") return "logs";
  if (clean === "/admin/performance") return "performance";
  return "overview";
}

function pathForTab(tab: AdminTab): string {
  return NAV_ITEMS.find((item) => item.id === tab)?.path ?? "/admin/";
}

function readAdminLocation(): { tab: AdminTab; phase: AttachmentFilter } {
  const tab = tabFromPath(window.location.pathname);
  const phase = new URLSearchParams(window.location.search).get("phase");
  return { tab, phase: tab === "attachments" ? (
    phase === "in_progress" ? phase : PHASE_ORDER.find((value) => value === phase) ?? ""
  ) : "" };
}

interface AdminConsoleProps {
  user: User;
  onOpenChangePassword: () => void;
  onLogout: () => Promise<void>;
  onUnauthorized: () => void;
}

export function AdminConsole({
  user,
  onOpenChangePassword,
  onLogout,
  onUnauthorized,
}: AdminConsoleProps) {
  const [{ tab, phase }, setLocation] = useState(readAdminLocation);
  const [overview, setOverview] = useState<AdminOverview | null>(null);
  const [overviewError, setOverviewError] = useState("");
  const [overviewLoading, setOverviewLoading] = useState(true);
  const { begin: beginOverview, cancel: cancelOverview } = useLatestRequest();
  const [forbidden, setForbidden] = useState(user.role !== "admin");

  useEffect(() => {
    setForbidden(user.role !== "admin");
  }, [user.role]);

  useEffect(() => {
    const onPop = () => {
      if (window.location.pathname.startsWith("/admin")) {
        setLocation(readAdminLocation());
      }
    };
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
  }, []);

  const handleApiError = useCallback(
    (error: unknown): string => {
      if (error instanceof ApiError) {
        if (error.status === 401) {
          onUnauthorized();
          return error.message;
        }
        if (error.status === 403 && error.code === "ADMIN_REQUIRED") {
          setForbidden(true);
          return error.message;
        }
        const trace = error.requestId ? `（请求编号：${error.requestId}）` : "";
        return `${error.message}${trace}`;
      }
      return error instanceof Error ? error.message : "操作失败，请稍后重试。";
    },
    [onUnauthorized],
  );

  const loadOverview = useCallback(async () => {
    const signal = beginOverview();
    setOverviewLoading(true);
    setOverviewError("");
    try {
      const data = await adminApi.getOverview(signal);
      if (!signal.aborted) setOverview(data);
    } catch (err) {
      if (!signal.aborted) setOverviewError(handleApiError(err));
    } finally {
      if (!signal.aborted) setOverviewLoading(false);
    }
  }, [beginOverview, handleApiError]);

  useEffect(() => {
    if (!forbidden) void loadOverview();
    return cancelOverview;
  }, [forbidden, loadOverview, cancelOverview]);

  const navigateTab = useCallback(
    (nextTab: AdminTab, filter?: { phase?: AttachmentFilter }) => {
      const nextPhase = nextTab === "attachments" ? filter?.phase ?? "" : "";
      setLocation({ tab: nextTab, phase: nextPhase });
      const targetPath = pathForTab(nextTab) + (nextPhase ? `?phase=${encodeURIComponent(nextPhase)}` : "");
      if (`${window.location.pathname}${window.location.search}` !== targetPath) {
        window.history.pushState(null, "", targetPath);
      }
    },
    [],
  );

  if (forbidden) {
    return (
      <main className="admin-forbidden">
        <div className="admin-forbidden-card">
          <h1>缺少管理员权限</h1>
          <p>
            当前账号 <strong>{user.display_name}</strong> 不是管理员，无法访问后台管理台。
          </p>
          <div className="admin-action-row">
            <button type="button" className="admin-btn primary" onClick={() => void onLogout()}>
              退出并切换管理员账号
            </button>
          </div>
        </div>
      </main>
    );
  }

  return (
    <div className="admin-shell">
      <aside className="admin-sidebar" aria-label="管理台导航">
        <div className="admin-sidebar-brand">
          <strong>管理台</strong>
          <span>{PRODUCT_NAME}</span>
        </div>

        <nav className="admin-nav">
          {NAV_ITEMS.map((item) => (
            <a
              key={item.id}
              className={tab === item.id ? "admin-nav-item active" : "admin-nav-item"}
              href={item.path}
              aria-current={tab === item.id ? "page" : undefined}
              onClick={(event) => {
                if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
                event.preventDefault();
                navigateTab(item.id);
              }}
            >
              <span>{item.label}</span>
            </a>
          ))}
        </nav>

        <div className="admin-sidebar-footer">
          <details className="admin-account-menu">
            <summary>{user.display_name}</summary>
            <div className="admin-account-actions">
              <button type="button" onClick={onOpenChangePassword}>修改密码</button>
              <button type="button" onClick={() => void onLogout()}>退出登录</button>
            </div>
          </details>
        </div>
      </aside>

      <main className="admin-main">
        {tab === "overview" && (
          <AdminOverviewView
            onNavigate={(target, filter) => navigateTab(target, filter)}
            onApiError={handleApiError}
            overview={overview}
            overviewError={overviewError}
            overviewLoading={overviewLoading}
            onRefreshOverview={loadOverview}
          />
        )}
        {tab === "users" && (
          <AdminUsersView currentUserId={user.user_id} onApiError={handleApiError} onUnauthorized={onUnauthorized} />
        )}
        {tab === "attachments" && (
          <AdminAttachmentsView
            phaseFilter={phase}
            onPhaseChange={(filter) => navigateTab("attachments", { phase: filter })}
            onApiError={handleApiError}
          />
        )}
        {tab === "logs" && <AdminLogsView overview={overview} onApiError={handleApiError} />}
        {tab === "performance" && <AdminPerformanceView overview={overview} />}
      </main>
    </div>
  );
}
