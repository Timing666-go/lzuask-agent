import { useCallback, useEffect, useState } from "react";
import { adminApi, type AdminAuditEvent, type AdminOverview, type AttachmentFilter } from "../../api/admin";
import { AdminProbeList, useAdminProbes } from "./AdminProbes";
import { useLatestRequest } from "./adminRequests";
import { ACTIVE_PHASES, AUDIT_ACTION_LABELS, formatDateTime, PHASE_META, PHASE_ORDER } from "./adminFormat";

interface AdminOverviewViewProps {
  overview: AdminOverview | null;
  overviewError: string;
  overviewLoading: boolean;
  onRefreshOverview: () => Promise<void>;
  onNavigate: (tab: "users" | "attachments" | "logs" | "performance", filter?: { phase?: AttachmentFilter }) => void;
  onApiError: (error: unknown) => string;
}

export function AdminOverviewView({
  overview, overviewError, overviewLoading, onRefreshOverview, onNavigate, onApiError,
}: AdminOverviewViewProps) {
  const { health, readiness, refresh: refreshProbes } = useAdminProbes();
  const { begin: beginAudit } = useLatestRequest();
  const [audit, setAudit] = useState<AdminAuditEvent[] | null>(null);
  const [auditError, setAuditError] = useState("");

  const loadAudit = useCallback(async () => {
    const signal = beginAudit();
    setAudit(null);
    setAuditError("");
    try {
      const page = await adminApi.listAudit({ limit: 5, offset: 0 }, signal);
      if (!signal.aborted) setAudit(page.items);
    } catch (error) {
      if (!signal.aborted) setAuditError(onApiError(error));
    }
  }, [beginAudit, onApiError]);

  useEffect(() => { void loadAudit(); }, [loadAudit]);

  const counts = overview?.attachment_counts ?? {};
  const pending = ACTIVE_PHASES.reduce((sum, phase) => sum + (counts[phase] ?? 0), 0);
  const total = Object.values(counts).reduce((sum, count) => sum + (count ?? 0), 0);
  const stats = [
    { label: "启用账号", value: overview?.active_users, action: () => onNavigate("users") },
    { label: "待处理 / 进行中", value: overview ? pending : null, action: () => onNavigate("attachments", { phase: "in_progress" }) },
    { label: "失败附件", value: counts.failed ?? 0, alert: Boolean(counts.failed), action: () => onNavigate("attachments", { phase: "failed" }) },
    { label: "已就绪 / 全部附件", value: `${counts.ready ?? 0} / ${total}`, action: () => onNavigate("attachments") },
  ];

  return (
    <div className="admin-page">
      <header className="admin-page-head">
        <h1>运行总览</h1>
        <button type="button" className="admin-btn" disabled={overviewLoading} onClick={() => {
          void onRefreshOverview();
          void loadAudit();
          refreshProbes();
        }}>{overviewLoading ? "加载中…" : "刷新"}</button>
      </header>
      {overviewError && <p className="admin-alert danger" role="alert">{overviewError}{overview && "。仍显示上次数据。"}</p>}
      <section className="admin-kpi-grid" aria-label="核心指标">
        {stats.map(({ label, value, action, alert }) => (
          <button type="button" className={`admin-kpi-card${alert ? " highlight-danger" : ""}`} key={label} onClick={action}>
            <span className="admin-kpi-label">{label}</span>
            <strong className="admin-kpi-value">{overview ? value : "—"}</strong>
          </button>
        ))}
      </section>

      <div className="admin-two-col">
        <section className="admin-panel">
          <div className="admin-panel-head">
            <h2>服务状态</h2>
            <button type="button" className="admin-link-btn" onClick={() => onNavigate("performance")}>查看性能</button>
          </div>
          <AdminProbeList health={health} readiness={readiness} />
        </section>
        <section className="admin-panel">
          <div className="admin-panel-head">
            <h2>附件阶段</h2>
            <button type="button" className="admin-link-btn" onClick={() => onNavigate("attachments")}>全部任务</button>
          </div>
          <div className="admin-phase-grid">
            {PHASE_ORDER.map((phase) => (
              <button type="button" className="admin-phase-tile" key={phase} onClick={() => onNavigate("attachments", { phase })}>
                <span>{PHASE_META[phase].label}</span>
                <strong>{overview ? counts[phase] ?? 0 : "—"}</strong>
              </button>
            ))}
          </div>
        </section>
      </div>

      <section className="admin-panel">
        <div className="admin-panel-head">
          <h2>最近审计</h2>
          <button type="button" className="admin-link-btn" onClick={() => onNavigate("logs")}>查看审计</button>
        </div>
        {auditError ? <p className="admin-empty-text" role="alert">{auditError}</p> : !audit ? (
          <p className="admin-empty-text">正在加载…</p>
        ) : audit.length === 0 ? (
          <p className="admin-empty-text">暂无审计记录</p>
        ) : (
          <div className="admin-table-wrap">
            <table className="admin-table compact">
              <thead><tr><th>时间</th><th>动作</th><th>目标</th></tr></thead>
              <tbody>
                {audit.map((record) => (
                  <tr key={record.id}>
                    <td>{formatDateTime(record.created_at)}</td>
                    <td>{AUDIT_ACTION_LABELS[record.action] ?? record.action}</td>
                    <td className="mono">{record.target_id}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}
