import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import {
  adminApi,
  type AdminAuditEvent,
  type AdminRole,
  type AdminUser,
  type AdminUserStatus,
} from "../../api/admin";
import { ApiError } from "../../api/client";
import { ModalDialog } from "../../components/ModalDialog";
import { pollAfterResponse, useLatestRequest } from "./adminRequests";
import {
  AUDIT_ACTION_LABELS,
  formatDateTime,
  ROLE_META,
  USER_STATUS_META,
} from "./adminFormat";

interface AdminUsersViewProps {
  currentUserId: string;
  onApiError: (error: unknown) => string;
  onUnauthorized: () => void;
}

const PAGE_SIZE = 25;

function passwordMinimum(role: AdminRole) {
  return role === "admin" ? 12 : 6;
}

function readPassword(form: HTMLFormElement, role: AdminRole) {
  const fields = new FormData(form);
  const password = String(fields.get("password") ?? "");
  const minimum = passwordMinimum(role);
  if (password.trim().length < minimum) throw new Error(`密码至少 ${minimum} 位。`);
  if (password !== fields.get("confirmPassword")) throw new Error("两次输入的密码不一致。");
  return password;
}

function PasswordFields({ role, disabled, changing = false }: { role: AdminRole; disabled: boolean; changing?: boolean }) {
  return (
    <>
      <label className="admin-field">
        <span>{changing ? "新密码" : "密码"}（至少 {passwordMinimum(role)} 位）</span>
        <input name="password" type="password" autoComplete="new-password" maxLength={200}
          data-initial-focus={changing || undefined} disabled={disabled} />
      </label>
      <label className="admin-field">
        <span>确认密码</span>
        <input name="confirmPassword" type="password" autoComplete="new-password" maxLength={200} disabled={disabled} />
      </label>
    </>
  );
}

export function AdminUsersView({ currentUserId, onApiError, onUnauthorized }: AdminUsersViewProps) {
  const [searchInput, setSearchInput] = useState("");
  const [appliedQuery, setAppliedQuery] = useState("");
  const [statusFilter, setStatusFilter] = useState<AdminUserStatus | "">("");
  const [offset, setOffset] = useState(0);

  const [users, setUsers] = useState<AdminUser[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [listError, setListError] = useState("");

  // 右侧详情抽屉
  const [selectedUserId, setSelectedUserId] = useState<string | null>(null);
  const [loadedDetail, setDetail] = useState<AdminUser | null>(null);
  const detail = loadedDetail?.user_id === selectedUserId ? loadedDetail : null;
  const selected = useRef<string | null>(null);
  const [detailAudit, setDetailAudit] = useState<AdminAuditEvent[]>([]);
  const [auditError, setAuditError] = useState("");
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState("");
  const [detailNotice, setDetailNotice] = useState("");

  // 编辑表单
  const [editUsername, setEditUsername] = useState("");
  const [editDisplayName, setEditDisplayName] = useState("");
  const [editRole, setEditRole] = useState<AdminRole>("user");
  const [editStatus, setEditStatus] = useState<"active" | "disabled">("active");
  const [actionBusy, setActionBusy] = useState(false);

  // 永久删除确认框
  const [purgeOpen, setPurgeOpen] = useState(false);
  const [purgeConfirmText, setPurgeConfirmText] = useState("");

  // 新增账号弹窗
  const [createOpen, setCreateOpen] = useState(false);
  const [newUsername, setNewUsername] = useState("");
  const [newDisplayName, setNewDisplayName] = useState("");
  const [newRole, setNewRole] = useState<AdminRole>("user");
  const [createError, setCreateError] = useState("");
  const [creating, setCreating] = useState(false);

  const [passwordOpen, setPasswordOpen] = useState(false);
  const [passwordError, setPasswordError] = useState("");

  const { begin: beginList } = useLatestRequest();
  const { begin: beginDetail, cancel: cancelDetail } = useLatestRequest();

  function selectUser(userId: string | null) {
    if (selected.current === userId) return;
    cancelDetail();
    selected.current = userId;
    setDetail(null);
    setDetailAudit([]);
    setAuditError("");
    setDetailError("");
    setDetailNotice("");
    setPasswordOpen(false);
    setPasswordError("");
    setPurgeOpen(false);
    setPurgeConfirmText("");
    setDetailLoading(Boolean(userId));
    setSelectedUserId(userId);
  }

  const loadUsers = useCallback(async () => {
    const signal = beginList();
    setLoading(true);
    setListError("");
    try {
      const page = await adminApi.listUsers({
        q: appliedQuery,
        status: statusFilter,
        limit: PAGE_SIZE,
        offset,
      }, signal);
      if (signal.aborted) return;
      if (offset > 0 && offset >= page.total) {
        setOffset(Math.max(0, Math.ceil(page.total / PAGE_SIZE) - 1) * PAGE_SIZE);
        return;
      }
      setUsers(page.items);
      setTotal(page.total);
    } catch (caught) {
      if (!signal.aborted) setListError(onApiError(caught));
    } finally {
      if (!signal.aborted) setLoading(false);
    }
  }, [appliedQuery, statusFilter, offset, onApiError, beginList]);

  useEffect(() => {
    void loadUsers();
  }, [loadUsers]);

  const syncEditForm = useCallback((u: AdminUser) => {
    setEditUsername(u.username);
    setEditDisplayName(u.display_name);
    setEditRole(u.role);
    setEditStatus(u.status === "disabled" ? "disabled" : "active");
  }, []);

  const loadDetail = useCallback(
    async (userId: string, silent = false, purging = false) => {
      if (selected.current !== userId) return;
      const signal = beginDetail();
      const current = () => !signal.aborted && selected.current === userId;
      if (!silent) {
        setDetailLoading(true);
        setDetailError("");
      }
      const audit = adminApi.listAudit({ target_id: userId, limit: 20, offset: 0 }, signal).then(
        (page) => { if (current()) { setDetailAudit(page.items); setAuditError(""); } },
        (error) => { if (current()) setAuditError(onApiError(error)); },
      );
      try {
        const u = await adminApi.getUser(userId, signal);
        if (!current()) return;
        if (u.user_id !== userId) throw new Error("返回的账号与当前选中项不一致。");
        setDetail(u);
        if (!silent) syncEditForm(u);
        setDetailError("");
      } catch (caught) {
        if (!current()) return;
        if (caught instanceof ApiError && caught.code === "ACCOUNT_NOT_FOUND") {
          setDetail(null);
          if (purging) {
            setDetailNotice("账号已永久删除。");
            void loadUsers();
            return;
          }
        }
        setDetailError(onApiError(caught));
      } finally {
        if (!silent && current()) setDetailLoading(false);
      }
      await audit;
    },
    [loadUsers, onApiError, beginDetail, syncEditForm],
  );

  useEffect(() => {
    if (selectedUserId) void loadDetail(selectedUserId);
  }, [selectedUserId, loadDetail]);

  // 永久清理中时每 3 秒自动轮询直到清理完成（404）
  useEffect(() => {
    if (!selectedUserId || detail?.status !== "purging" || actionBusy) return;
    return pollAfterResponse(() => loadDetail(selectedUserId, true, true));
  }, [selectedUserId, detail?.status, actionBusy, loadDetail]);

  async function handleCreateSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (creating) return;
    if (!newUsername.trim() || !newDisplayName.trim()) {
      setCreateError("请填写用户名和显示名。");
      return;
    }
    setCreating(true);
    setCreateError("");
    try {
      const password = readPassword(event.currentTarget, newRole);
      const created = await adminApi.createUser({
        username: newUsername.trim(),
        display_name: newDisplayName.trim(),
        role: newRole,
        password,
      });
      setCreateOpen(false);
      setNewUsername("");
      setNewDisplayName("");
      setNewRole("user");
      selectUser(created.user_id);
      setDetailNotice("账号已创建。");
      await loadUsers();
    } catch (caught) {
      setCreateError(onApiError(caught));
    } finally {
      setCreating(false);
    }
  }

  async function handleSaveEdit(event: FormEvent) {
    event.preventDefault();
    if (!detail || detail.user_id !== selected.current || actionBusy || detailLoading) return;
    const payload: Partial<{
      username: string;
      display_name: string;
      role: AdminRole;
      status: "active" | "disabled";
    }> = {};
    if (editUsername.trim() !== detail.username) payload.username = editUsername.trim();
    if (editDisplayName.trim() !== detail.display_name) payload.display_name = editDisplayName.trim();
    if (editRole !== detail.role) payload.role = editRole;
    if (detail.status !== "deleted" && detail.status !== "purging" && editStatus !== detail.status) {
      payload.status = editStatus;
    }
    if (Object.keys(payload).length === 0) {
      setDetailNotice("未检测到字段变更。");
      return;
    }

    setActionBusy(true);
    setDetailError("");
    setDetailNotice("");
    try {
      const updated = await adminApi.updateUser(detail.user_id, payload);
      setDetail(updated);
      syncEditForm(updated);
      setDetailNotice("账号信息已更新。");
      await Promise.all([loadUsers(), loadDetail(updated.user_id, true)]);
    } catch (caught) {
      setDetailError(onApiError(caught));
    } finally {
      setActionBusy(false);
    }
  }

  async function handleResetPassword(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!detail || detail.user_id !== selected.current || actionBusy || detailLoading) return;
    setActionBusy(true);
    setDetailError("");
    setDetailNotice("");
    setPasswordError("");
    try {
      const password = readPassword(event.currentTarget, detail.role);
      const updated = await adminApi.resetUserPassword(detail.user_id, password);
      setPasswordOpen(false);
      if (updated.user_id === currentUserId) {
        onUnauthorized();
        return;
      }
      setDetail(updated);
      setDetailNotice("密码已修改，旧登录会话已失效。");
      void loadDetail(updated.user_id, true);
    } catch (caught) {
      setPasswordError(onApiError(caught));
    } finally {
      setActionBusy(false);
    }
  }

  async function handleSoftDelete() {
    if (!detail || detail.user_id !== selected.current || actionBusy || detailLoading) return;
    if (!window.confirm(`确定要软删除账号「${detail.username}」吗？该账号会话会立即撤销，后续可在已软删除列表中恢复。`)) {
      return;
    }
    setActionBusy(true);
    setDetailError("");
    setDetailNotice("");
    try {
      const updated = await adminApi.deleteUser(detail.user_id);
      setDetail(updated);
      setDetailNotice("账号已软删除并撤销所有登录会话。");
      await Promise.all([loadUsers(), loadDetail(updated.user_id, true)]);
    } catch (caught) {
      setDetailError(onApiError(caught));
    } finally {
      setActionBusy(false);
    }
  }

  async function handleRestore() {
    if (!detail || detail.user_id !== selected.current || actionBusy || detailLoading) return;
    setActionBusy(true);
    setDetailError("");
    setDetailNotice("");
    try {
      const updated = await adminApi.restoreUser(detail.user_id);
      setDetail(updated);
      syncEditForm(updated);
      setDetailNotice("账号已恢复为「已停用」状态，如需允许登录请在上方切换为「启用」并保存。");
      await Promise.all([loadUsers(), loadDetail(updated.user_id, true)]);
    } catch (caught) {
      setDetailError(onApiError(caught));
    } finally {
      setActionBusy(false);
    }
  }

  async function handlePurgeSubmit(event: FormEvent) {
    event.preventDefault();
    if (!detail || detail.user_id !== selected.current || actionBusy || detailLoading) return;
    if (purgeConfirmText.trim() !== detail.username) {
      setDetailError(`请输入完整用户名「${detail.username}」以确认永久删除。`);
      return;
    }
    setActionBusy(true);
    setDetailError("");
    setDetailNotice("");
    try {
      const updated = await adminApi.purgeUser(detail.user_id, purgeConfirmText.trim());
      setDetail(updated);
      setPurgeOpen(false);
      setPurgeConfirmText("");
      setDetailNotice("永久删除任务已入队，正在后台清理附件、向量、图片与会话数据…");
      await Promise.all([loadUsers(), loadDetail(updated.user_id, true, true)]);
    } catch (caught) {
      setDetailError(onApiError(caught));
    } finally {
      setActionBusy(false);
    }
  }

  const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const currentPage = Math.floor(offset / PAGE_SIZE) + 1;

  return (
    <div className="admin-page">
      <div className="admin-page-head">
        <h1>账号管理</h1>
        <button type="button" className="admin-btn primary" onClick={() => { setCreateError(""); setCreateOpen(true); }}>
          新增账号
        </button>
      </div>

      <div className="admin-toolbar">
        <form
          className="admin-search-bar"
          onSubmit={(e) => {
            e.preventDefault();
            setOffset(0);
            setAppliedQuery(searchInput.trim());
          }}
        >
          <input
            value={searchInput}
            aria-label="搜索账号"
            placeholder="搜索用户名或显示名…"
            onChange={(e) => setSearchInput(e.target.value)}
          />
          <button type="submit" className="admin-btn">搜索</button>
          {appliedQuery && (
            <button
              type="button"
              className="admin-btn"
              onClick={() => {
                setSearchInput("");
                setAppliedQuery("");
                setOffset(0);
              }}
            >
              重置
            </button>
          )}
        </form>

        <div className="admin-filter-group">
          <select
            aria-label="按账号状态筛选"
            value={statusFilter}
            onChange={(e) => {
              setStatusFilter(e.target.value as AdminUserStatus | "");
              setOffset(0);
            }}
          >
            <option value="">默认（启用 + 停用）</option>
            <option value="active">仅启用</option>
            <option value="disabled">仅停用</option>
            <option value="deleted">已软删除</option>
            <option value="purging">永久清理中</option>
          </select>
          <button type="button" className="admin-btn" onClick={() => void loadUsers()} disabled={loading}>
            刷新
          </button>
        </div>
      </div>

      {listError && <div className="admin-alert danger" role="alert">{listError}</div>}

      <section className="admin-panel flush">
        <div className="admin-table-wrap">
          <table className="admin-table">
            <thead>
              <tr>
                <th>账号</th>
                <th>角色</th>
                <th>状态</th>
              </tr>
            </thead>
            <tbody>
              {loading ? (
                <tr><td colSpan={3} className="admin-table-empty">正在加载…</td></tr>
              ) : users.length === 0 ? (
                <tr><td colSpan={3} className="admin-table-empty">暂无符合条件的账号</td></tr>
              ) : (
                users.map((u) => {
                  const statusMeta = USER_STATUS_META[u.status];
                  const roleMeta = ROLE_META[u.role];
                  const isSelf = u.user_id === currentUserId;
                  return (
                    <tr
                      key={u.user_id}
                      className={selectedUserId === u.user_id ? "selected" : ""}
                    >
                      <td>
                        <button type="button" className="admin-item-link" onClick={() => selectUser(u.user_id)}>
                          {u.display_name}
                        </button>
                        <div className="admin-muted small">{u.username}{isSelf && " · 当前账号"}</div>
                      </td>
                      <td><span className={`admin-badge tone-${roleMeta.tone}`}>{roleMeta.label}</span></td>
                      <td><span className={`admin-badge tone-${statusMeta.tone}`}>{statusMeta.label}</span></td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>

        <div className="admin-pagination">
          <span className="admin-muted">共 {total} 个账号</span>
          <div className="admin-pagination-controls">
            <button
              type="button"
              className="admin-btn"
              disabled={offset === 0 || loading}
              onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
            >
              上一页
            </button>
            <span>第 {currentPage} / {totalPages} 页</span>
            <button
              type="button"
              className="admin-btn"
              disabled={offset + PAGE_SIZE >= total || loading}
              onClick={() => setOffset(offset + PAGE_SIZE)}
            >
              下一页
            </button>
          </div>
        </div>
      </section>

      {/* 新增账号弹窗 */}
      {createOpen && (
        <ModalDialog className="admin-modal" label="新增账号" onDismiss={creating ? undefined : () => setCreateOpen(false)}>
            <h2>新增账号</h2>
            {createError && <div className="admin-alert danger" role="alert">{createError}</div>}
            <form className="admin-form-stack" onSubmit={handleCreateSubmit}>
              <label className="admin-field">
                <span>用户名</span>
                <input
                  value={newUsername}
                  maxLength={80}
                  data-initial-focus
                  disabled={creating}
                  placeholder="例如 zhangsan"
                  onChange={(e) => setNewUsername(e.target.value)}
                />
              </label>
              <label className="admin-field">
                <span>显示名</span>
                <input
                  value={newDisplayName}
                  maxLength={120}
                  disabled={creating}
                  placeholder="例如 张三"
                  onChange={(e) => setNewDisplayName(e.target.value)}
                />
              </label>
              <label className="admin-field">
                <span>角色</span>
                <select value={newRole} disabled={creating} onChange={(e) => setNewRole(e.target.value as AdminRole)}>
                  <option value="user">普通用户</option>
                  <option value="admin">管理员</option>
                </select>
              </label>
              <PasswordFields role={newRole} disabled={creating} />
              <div className="admin-modal-actions">
                <button type="button" className="admin-btn" disabled={creating} onClick={() => setCreateOpen(false)}>
                  取消
                </button>
                <button type="submit" className="admin-btn primary" disabled={creating}>
                  {creating ? "创建中…" : "确认创建"}
                </button>
              </div>
            </form>
        </ModalDialog>
      )}

      {/* 右侧账号详情抽屉 */}
      {selectedUserId && (
        <ModalDialog className="admin-drawer" label="账号详情" onDismiss={actionBusy ? undefined : () => selectUser(null)}>
            <header className="admin-drawer-head">
              <div>
                <h2>{detail ? `${detail.display_name}（${detail.username}）` : "账号详情"}</h2>
                <span className="mono admin-muted">{selectedUserId}</span>
              </div>
              <button type="button" className="admin-drawer-close" data-initial-focus disabled={actionBusy} onClick={() => selectUser(null)} aria-label="关闭账号详情">
                ×
              </button>
            </header>

            <div className="admin-drawer-body">
              {detailError && <div className="admin-alert danger" role="alert">{detailError}</div>}
              {detailNotice && <div className="admin-alert info" role="status">{detailNotice}</div>}

              {detailLoading ? (
                <p className="admin-empty-text">正在加载账号详情…</p>
              ) : detail ? (
                <>
                  <dl className="admin-meta-grid">
                    <div>
                      <dt>当前状态</dt>
                      <dd>
                        <span className={`admin-badge tone-${USER_STATUS_META[detail.status].tone}`}>
                          {USER_STATUS_META[detail.status].label}
                        </span>
                      </dd>
                    </div>
                    <div>
                      <dt>创建时间</dt>
                      <dd className="mono">{formatDateTime(detail.created_at)}</dd>
                    </div>
                    <div>
                      <dt>最近更新</dt>
                      <dd className="mono">{formatDateTime(detail.updated_at)}</dd>
                    </div>
                    {detail.deleted_at && (
                      <div>
                        <dt>软删除时间</dt>
                        <dd className="mono">{formatDateTime(detail.deleted_at)}</dd>
                      </div>
                    )}
                  </dl>

                  {(detail.status === "active" || detail.status === "disabled") && (
                    <form className="admin-drawer-section admin-form-stack" onSubmit={handleSaveEdit}>
                      <h3>基本信息与权限</h3>
                      <label className="admin-field">
                        <span>用户名</span>
                        <input
                          value={editUsername}
                          disabled={actionBusy}
                          onChange={(e) => setEditUsername(e.target.value)}
                        />
                      </label>
                      <label className="admin-field">
                        <span>显示名</span>
                        <input
                          value={editDisplayName}
                          disabled={actionBusy}
                          onChange={(e) => setEditDisplayName(e.target.value)}
                        />
                      </label>
                      <div className="admin-field-row">
                        <label className="admin-field">
                          <span>角色</span>
                          <select
                            value={editRole}
                            disabled={actionBusy}
                            onChange={(e) => setEditRole(e.target.value as AdminRole)}
                          >
                            <option value="user">普通用户</option>
                            <option value="admin">管理员</option>
                          </select>
                        </label>
                        <label className="admin-field">
                          <span>状态</span>
                          <select
                            value={editStatus}
                            disabled={actionBusy}
                            onChange={(e) => setEditStatus(e.target.value as "active" | "disabled")}
                          >
                            <option value="active">启用</option>
                            <option value="disabled">停用</option>
                          </select>
                        </label>
                      </div>
                      <p className="admin-helper-note">
                        修改用户名、角色或状态会立即撤销该账号的旧登录会话；最后一位启用的管理员受系统保护。
                      </p>
                      <div>
                        <button type="submit" className="admin-btn primary" disabled={actionBusy}>
                          {actionBusy ? "保存中…" : "保存修改"}
                        </button>
                      </div>
                    </form>
                  )}

                  <div className="admin-drawer-section">
                    <h3>安全与生命周期操作</h3>
                    <div className="admin-action-row">
                      {(detail.status === "active" || detail.status === "disabled") && (
                        <>
                          <button
                            type="button"
                            className="admin-btn"
                            disabled={actionBusy}
                            onClick={() => { setPasswordError(""); setPasswordOpen(true); }}
                          >
                            修改密码
                          </button>
                          <button
                            type="button"
                            className="admin-btn danger"
                            disabled={actionBusy}
                            onClick={() => void handleSoftDelete()}
                          >
                            软删除账号
                          </button>
                        </>
                      )}

                      {detail.status === "deleted" && (
                        <>
                          <button
                            type="button"
                            className="admin-btn primary"
                            disabled={actionBusy}
                            onClick={() => void handleRestore()}
                          >
                            恢复账号（停用态）
                          </button>
                          <button
                            type="button"
                            className="admin-btn danger"
                            disabled={actionBusy}
                            onClick={() => setPurgeOpen((v) => !v)}
                          >
                            永久删除…
                          </button>
                        </>
                      )}

                      {detail.status === "purging" && (
                        <span className="admin-badge tone-info">
                          正在后台清理关联数据（每 3 秒自动刷新）…
                        </span>
                      )}
                    </div>

                    {purgeOpen && detail.status === "deleted" && (
                      <form className="admin-purge-box" onSubmit={handlePurgeSubmit}>
                        <p>
                          <strong>高风险操作：</strong>永久删除将清理该用户的全部会话、附件、Milvus 向量、图片及历史检查点，不可撤销。
                        </p>
                        <label className="admin-field">
                          <span>请输入完整用户名 <code>{detail.username}</code> 确认</span>
                          <input
                            value={purgeConfirmText}
                            disabled={actionBusy}
                            placeholder={detail.username}
                            onChange={(e) => setPurgeConfirmText(e.target.value)}
                          />
                        </label>
                        <div className="admin-action-row">
                          <button type="button" className="admin-btn" onClick={() => setPurgeOpen(false)}>取消</button>
                          <button
                            type="submit"
                            className="admin-btn danger"
                            disabled={actionBusy || purgeConfirmText.trim() !== detail.username}
                          >
                            确认永久删除
                          </button>
                        </div>
                      </form>
                    )}
                  </div>
                </>
              ) : null}

              <div className="admin-drawer-section">
                <h3>该账号的审计记录</h3>
                {auditError ? <p className="admin-empty-text" role="alert">{auditError}</p> : detailAudit.length === 0 ? (
                  <p className="admin-empty-text">暂无审计记录。</p>
                ) : (
                  <ul className="admin-mini-audit">
                    {detailAudit.map((evt) => (
                      <li key={evt.id}>
                        <div className="admin-mini-audit-top">
                          <span className="admin-badge tone-info">
                            {AUDIT_ACTION_LABELS[evt.action] ?? evt.action}
                          </span>
                          <span className="mono admin-muted">{formatDateTime(evt.created_at)}</span>
                        </div>
                        <div className="admin-mini-audit-meta mono">
                          操作人: {evt.actor_user_id}
                          {Object.keys(evt.details || {}).length > 0 && ` · ${JSON.stringify(evt.details)}`}
                        </div>
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            </div>
        </ModalDialog>
      )}
      {passwordOpen && detail && (
        <ModalDialog className="admin-modal" label="修改账号密码" onDismiss={actionBusy ? undefined : () => setPasswordOpen(false)}>
          <h2>修改账号密码</h2>
          <p className="admin-muted">{detail.display_name}（{detail.username}）的旧登录会话将失效。</p>
          {passwordError && <p className="admin-alert danger" role="alert">{passwordError}</p>}
          <form className="admin-form-stack" onSubmit={handleResetPassword}>
            <PasswordFields role={detail.role} disabled={actionBusy} changing />
            <div className="admin-modal-actions">
              <button type="button" className="admin-btn" disabled={actionBusy} onClick={() => setPasswordOpen(false)}>
                取消
              </button>
              <button type="submit" className="admin-btn primary" disabled={actionBusy}>
                {actionBusy ? "保存中…" : "确认修改密码"}
              </button>
            </div>
          </form>
        </ModalDialog>
      )}
    </div>
  );
}
