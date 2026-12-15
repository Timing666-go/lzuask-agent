import { useCallback, useEffect, useState } from "react";
import {
  adminApi,
  type AdminAuditEvent,
  type AdminOverview,
} from "../../api/admin";
import { AdminProbeList, useAdminProbes } from "./AdminProbes";
import { useLatestRequest } from "./adminRequests";
import { appendQueryParams, AUDIT_ACTION_LABELS, formatDateTime } from "./adminFormat";

const TIME_RANGES = [
  { label: "近 15 分钟", value: "now-15m" },
  { label: "近 1 小时", value: "now-1h" },
  { label: "近 6 小时", value: "now-6h" },
  { label: "近 24 小时", value: "now-24h" },
  { label: "近 7 天", value: "now-7d" },
];

interface AdminLogsViewProps {
  overview: AdminOverview | null;
  onApiError: (error: unknown) => string;
}

export function AdminLogsView({ overview, onApiError }: AdminLogsViewProps) {
  const [range, setRange] = useState("now-1h");
  const [requestIdFilter, setRequestIdFilter] = useState("");
  const [attachmentIdFilter, setAttachmentIdFilter] = useState("");

  // 审计日志
  const [targetId, setTargetId] = useState("");
  const [appliedTargetId, setAppliedTargetId] = useState("");
  const [offset, setOffset] = useState(0);
  const [items, setItems] = useState<AdminAuditEvent[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const limit = 25;
  const { begin: beginAudit } = useLatestRequest();

  const baseLogsUrl = overview?.links.logs ?? "/ops/d/lzuask-logs/backend-logs?from=now-1h&to=now";
  const computedLogsUrl = appendQueryParams(baseLogsUrl, {
    from: range,
    to: "now",
    "var-request_id": requestIdFilter,
    "var-attachment_id": attachmentIdFilter,
  });

  const loadAudit = useCallback(async () => {
    const signal = beginAudit();
    setLoading(true);
    setError("");
    try {
      const page = await adminApi.listAudit({
        target_id: appliedTargetId || undefined,
        limit,
        offset,
      }, signal);
      if (!signal.aborted) setItems(page.items);
    } catch (caught) {
      if (!signal.aborted) setError(onApiError(caught));
    } finally {
      if (!signal.aborted) setLoading(false);
    }
  }, [appliedTargetId, offset, onApiError, beginAudit]);

  useEffect(() => {
    void loadAudit();
  }, [loadAudit]);

  return (
    <div className="admin-page">
      <div className="admin-page-head">
        <h1>运行日志</h1>
      </div>

      <section className="admin-panel">
        <div className="admin-panel-head">
          <h2>日志查询</h2>
          <span className="admin-muted small">保留 7 天</span>
        </div>
        <div className="admin-ops-form">
          <label className="admin-field">
            <span>时间范围</span>
            <select value={range} onChange={(e) => setRange(e.target.value)}>
              {TIME_RANGES.map((r) => (
                <option key={r.value} value={r.value}>{r.label}</option>
              ))}
            </select>
          </label>
          <label className="admin-field">
            <span>Request ID（可选）</span>
            <input
              value={requestIdFilter}
              placeholder="例如 req_xxxx 或 web_xxxx"
              onChange={(e) => setRequestIdFilter(e.target.value)}
            />
          </label>
          <label className="admin-field">
            <span>Attachment ID（可选）</span>
            <input
              value={attachmentIdFilter}
              placeholder="例如 att_xxxx"
              onChange={(e) => setAttachmentIdFilter(e.target.value)}
            />
          </label>
          <div className="admin-ops-actions">
            <a className="admin-btn primary" href={computedLogsUrl} target="_blank" rel="noreferrer">
              在 Grafana 中打开日志 ↗
            </a>
            <a className="admin-btn" href="/ops/explore" target="_blank" rel="noreferrer">
              Explore 实时流（Live）↗
            </a>
          </div>
        </div>
      </section>

      <section className="admin-panel">
        <div className="admin-panel-head">
          <h2>管理操作审计记录</h2>
          <form
            className="admin-inline-search"
            onSubmit={(e) => {
              e.preventDefault();
              setOffset(0);
              setAppliedTargetId(targetId.trim());
            }}
          >
            <input
              value={targetId}
              aria-label="按目标 ID 筛选"
              placeholder="用户或附件 ID"
              onChange={(e) => setTargetId(e.target.value)}
            />
            <button type="submit" className="admin-btn">筛选</button>
            {appliedTargetId && (
              <button
                type="button"
                className="admin-btn"
                onClick={() => {
                  setTargetId("");
                  setAppliedTargetId("");
                  setOffset(0);
                }}
              >
                清除
              </button>
            )}
          </form>
        </div>

        {error && <div className="admin-alert danger" role="alert">{error}</div>}

        <div className="admin-table-wrap">
          <table className="admin-table">
            <thead>
              <tr>
                <th>时间</th>
                <th>动作</th>
                <th>操作人</th>
                <th>目标 ID</th>
                <th>变更详情</th>
                <th>请求 ID</th>
              </tr>
            </thead>
            <tbody>
              {loading ? (
                <tr><td colSpan={6} className="admin-table-empty">加载中…</td></tr>
              ) : items.length === 0 ? (
                <tr><td colSpan={6} className="admin-table-empty">暂无符合条件的审计记录</td></tr>
              ) : (
                items.map((evt) => (
                  <tr key={evt.id}>
                    <td className="mono">{formatDateTime(evt.created_at)}</td>
                    <td>
                      <span className="admin-badge tone-info">
                        {AUDIT_ACTION_LABELS[evt.action] ?? evt.action}
                      </span>
                    </td>
                    <td className="mono">{evt.actor_user_id}</td>
                    <td className="mono">{evt.target_id}</td>
                    <td className="mono small">
                      {Object.keys(evt.details || {}).length > 0 ? JSON.stringify(evt.details) : "—"}
                    </td>
                    <td className="mono">
                      {evt.request_id ? (
                        <a
                          href={appendQueryParams(baseLogsUrl, {
                            from: "now-24h",
                            to: "now",
                            "var-request_id": evt.request_id,
                          })}
                          target="_blank"
                          rel="noreferrer"
                          className="admin-inline-link"
                          title="在 Grafana 中查看该请求日志"
                        >
                          {evt.request_id} ↗
                        </a>
                      ) : "—"}
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>

        <div className="admin-pagination">
          <button
            type="button"
            className="admin-btn"
            disabled={offset === 0 || loading}
            onClick={() => setOffset(Math.max(0, offset - limit))}
          >
            上一页
          </button>
          <span>第 {Math.floor(offset / limit) + 1} 页</span>
          <button
            type="button"
            className="admin-btn"
            disabled={items.length < limit || loading}
            onClick={() => setOffset(offset + limit)}
          >
            下一页
          </button>
        </div>
      </section>
    </div>
  );
}

interface AdminPerformanceViewProps {
  overview: AdminOverview | null;
}

export function AdminPerformanceView({ overview }: AdminPerformanceViewProps) {
  const [range, setRange] = useState("now-1h");
  const { health, readiness, refresh } = useAdminProbes();

  const basePerfUrl =
    overview?.links.performance ?? "/ops/d/lzuask-performance/service-performance?from=now-1h&to=now";
  const computedPerfUrl = appendQueryParams(basePerfUrl, { from: range, to: "now" });

  return (
    <div className="admin-page">
      <div className="admin-page-head">
        <h1>服务性能</h1>
        <button type="button" className="admin-btn" onClick={refresh} disabled={!health || !readiness}>
          {!health || !readiness ? "检测中…" : "刷新状态"}
        </button>
      </div>

      <section className="admin-panel">
        <div className="admin-panel-head">
          <h2>性能与告警</h2>
          <span className="admin-muted small">保留 15 天</span>
        </div>
        <div className="admin-ops-form">
          <label className="admin-field">
            <span>观测时间窗口</span>
            <select value={range} onChange={(e) => setRange(e.target.value)}>
              {TIME_RANGES.map((r) => (
                <option key={r.value} value={r.value}>{r.label}</option>
              ))}
            </select>
          </label>
          <div className="admin-ops-actions">
            <a className="admin-btn primary" href={computedPerfUrl} target="_blank" rel="noreferrer">
              打开 Grafana 性能面板 ↗
            </a>
            <a className="admin-btn" href="/ops/alerting/list" target="_blank" rel="noreferrer">
              查看告警规则 ↗
            </a>
          </div>
        </div>
      </section>

      <section className="admin-panel">
        <div className="admin-panel-head">
          <h2>服务状态</h2>
        </div>
        <AdminProbeList health={health} readiness={readiness} />
      </section>
    </div>
  );
}
