import { useCallback, useEffect, useRef, useState } from "react";
import {
  adminApi,
  type AdminAttachment,
  type AdminAttachmentDetail,
  type AttachmentFilter,
  type AttachmentPhase,
} from "../../api/admin";
import { ModalDialog } from "../../components/ModalDialog";
import { pollAfterResponse, useLatestRequest } from "./adminRequests";
import {
  formatDateTime,
  formatDurationMs,
  isAttachmentRetryable,
  PHASE_META,
  PHASE_ORDER,
  TERMINAL_PHASES,
} from "./adminFormat";

interface AdminAttachmentsViewProps {
  phaseFilter: AttachmentFilter;
  onPhaseChange: (phase: AttachmentFilter) => void;
  onApiError: (error: unknown) => string;
}

const PAGE_SIZE = 25;

type TimeWindow = "all" | "1h" | "24h" | "7d";

function computeCreatedFrom(windowKey: TimeWindow): string | undefined {
  if (windowKey === "all") return undefined;
  const now = Date.now();
  const deltaMs =
    windowKey === "1h" ? 3_600_000 : windowKey === "24h" ? 86_400_000 : 7 * 86_400_000;
  return new Date(now - deltaMs).toISOString();
}

export function AdminAttachmentsView({ phaseFilter, onPhaseChange, onApiError }: AdminAttachmentsViewProps) {
  const [searchInput, setSearchInput] = useState("");
  const [appliedQuery, setAppliedQuery] = useState("");
  const [userIdInput, setUserIdInput] = useState("");
  const [appliedUserId, setAppliedUserId] = useState("");
  const [timeWindow, setTimeWindow] = useState<TimeWindow>("all");
  const [offset, setOffset] = useState(0);

  const [items, setItems] = useState<AdminAttachment[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [listError, setListError] = useState("");

  // 右侧详情抽屉
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const selected = useRef<string | null>(null);
  const observedPhase = useRef<AttachmentPhase | null>(null);
  const [loadedDetail, setDetail] = useState<AdminAttachmentDetail | null>(null);
  const detail = loadedDetail?.attachment.attachment_id === selectedId ? loadedDetail : null;
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState("");
  const [detailNotice, setDetailNotice] = useState("");
  const [retrying, setRetrying] = useState(false);

  const { begin: beginList } = useLatestRequest();
  const { begin: beginDetail, cancel: cancelDetail } = useLatestRequest();

  function selectAttachment(id: string | null) {
    if (selected.current === id) return;
    cancelDetail();
    selected.current = id;
    observedPhase.current = null;
    setDetail(null);
    setDetailError("");
    setDetailNotice("");
    setDetailLoading(Boolean(id));
    setSelectedId(id);
  }

  useEffect(() => setOffset(0), [phaseFilter]);

  const loadList = useCallback(async () => {
    const signal = beginList();
    setLoading(true);
    setListError("");
    try {
      const page = await adminApi.listAttachments({
        phase: phaseFilter,
        q: appliedQuery,
        user_id: appliedUserId || undefined,
        created_from: computeCreatedFrom(timeWindow),
        limit: PAGE_SIZE,
        offset,
      }, signal);
      if (signal.aborted) return;
      if (offset > 0 && offset >= page.total) {
        setOffset(Math.max(0, Math.ceil(page.total / PAGE_SIZE) - 1) * PAGE_SIZE);
        return;
      }
      setItems(page.items);
      setTotal(page.total);
    } catch (caught) {
      if (!signal.aborted) setListError(onApiError(caught));
    } finally {
      if (!signal.aborted) setLoading(false);
    }
  }, [phaseFilter, appliedQuery, appliedUserId, timeWindow, offset, onApiError, beginList]);

  useEffect(() => {
    void loadList();
  }, [loadList]);

  const loadDetail = useCallback(
    async (attachmentId: string, silent = false) => {
      if (selected.current !== attachmentId) return;
      const signal = beginDetail();
      const current = () => !signal.aborted && selected.current === attachmentId;
      if (!silent) {
        setDetailLoading(true);
        setDetailError("");
      }
      try {
        const res = await adminApi.getAttachmentDetail(attachmentId, { limit: 100, offset: 0 }, signal);
        if (!current()) return;
        if (res.attachment.attachment_id !== attachmentId) throw new Error("返回的附件与当前选中项不一致。");
        if (observedPhase.current && observedPhase.current !== res.attachment.phase) void loadList();
        observedPhase.current = res.attachment.phase;
        setDetail(res);
        setDetailError("");
      } catch (caught) {
        if (current()) setDetailError(onApiError(caught));
      } finally {
        if (!silent && current()) setDetailLoading(false);
      }
    },
    [onApiError, beginDetail, loadList],
  );

  useEffect(() => {
    if (selectedId) void loadDetail(selectedId);
  }, [selectedId, loadDetail]);

  // 进行中的附件每 3 秒自动刷新时间线，达到终态自动停止
  useEffect(() => {
    if (!selectedId || !detail || retrying) return;
    if (TERMINAL_PHASES.has(detail.attachment.phase)) return;
    return pollAfterResponse(() => loadDetail(selectedId, true));
  }, [selectedId, detail?.attachment.phase, retrying, loadDetail]);

  async function handleRetry() {
    if (!detail || detail.attachment.attachment_id !== selected.current || retrying || detailLoading) return;
    setRetrying(true);
    setDetailError("");
    setDetailNotice("");
    try {
      const attachment = await adminApi.retryAttachment(detail.attachment.attachment_id);
      observedPhase.current = attachment.phase;
      setDetail({ ...detail, attachment });
      setDetailNotice("已重新入队。");
      await Promise.all([loadDetail(detail.attachment.attachment_id, true), loadList()]);
    } catch (caught) {
      setDetailError(onApiError(caught));
    } finally {
      setRetrying(false);
    }
  }

  const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const currentPage = Math.floor(offset / PAGE_SIZE) + 1;

  // 将事件按尝试编号分组，最新尝试排在前面。
  const attemptSummaries = (() => {
    if (!detail || detail.events.length === 0) return [];
    const chronological = [...detail.events].reverse();
    const byAttempt = new Map<number, typeof chronological>();
    for (const evt of chronological) {
      const list = byAttempt.get(evt.attempt) ?? [];
      list.push(evt);
      byAttempt.set(evt.attempt, list);
    }
    return Array.from(byAttempt.entries()).reverse();
  })();

  return (
    <div className="admin-page">
      <div className="admin-page-head">
        <h1>附件任务</h1>
        <button type="button" className="admin-btn" onClick={() => void loadList()} disabled={loading}>
          {loading ? "刷新中…" : "刷新列表"}
        </button>
      </div>

      <div className="admin-toolbar">
        <form
          className="admin-search-bar"
          onSubmit={(e) => {
            e.preventDefault();
            setOffset(0);
            setAppliedQuery(searchInput.trim());
            setAppliedUserId(userIdInput.trim());
          }}
        >
          <input
            value={searchInput}
            aria-label="搜索文件名或附件 ID"
            placeholder="文件名或附件 ID"
            onChange={(e) => setSearchInput(e.target.value)}
          />
          <input
            value={userIdInput}
            aria-label="按用户 ID 筛选"
            placeholder="用户 ID（可选）"
            className="narrow"
            onChange={(e) => setUserIdInput(e.target.value)}
          />
          <button type="submit" className="admin-btn">查询</button>
          {(appliedQuery || appliedUserId || phaseFilter || timeWindow !== "all") && (
            <button
              type="button"
              className="admin-btn"
              onClick={() => {
                setSearchInput("");
                setAppliedQuery("");
                setUserIdInput("");
                setAppliedUserId("");
                onPhaseChange("");
                setTimeWindow("all");
                setOffset(0);
              }}
            >
              清空筛选
            </button>
          )}
        </form>

        <div className="admin-filter-group">
          <select
            aria-label="按阶段筛选"
            value={phaseFilter}
            onChange={(e) => {
              onPhaseChange(e.target.value as AttachmentFilter);
              setOffset(0);
            }}
          >
            <option value="">全部阶段</option>
            <option value="in_progress">待处理 / 进行中</option>
            {PHASE_ORDER.map((p) => (
              <option key={p} value={p}>{PHASE_META[p].label} ({p})</option>
            ))}
          </select>
          <select
            aria-label="按时间筛选"
            value={timeWindow}
            onChange={(e) => {
              setTimeWindow(e.target.value as TimeWindow);
              setOffset(0);
            }}
          >
            <option value="all">全部时间</option>
            <option value="1h">近 1 小时</option>
            <option value="24h">近 24 小时</option>
            <option value="7d">近 7 天</option>
          </select>
        </div>
      </div>

      {listError && <div className="admin-alert danger" role="alert">{listError}</div>}

      <section className="admin-panel flush">
        <div className="admin-table-wrap">
          <table className="admin-table">
            <thead>
              <tr>
                <th>附件</th>
                <th>用户</th>
                <th>阶段</th>
                <th>尝试</th>
              </tr>
            </thead>
            <tbody>
              {loading ? (
                <tr><td colSpan={4} className="admin-table-empty">正在加载…</td></tr>
              ) : items.length === 0 ? (
                <tr><td colSpan={4} className="admin-table-empty">暂无符合条件的附件任务</td></tr>
              ) : (
                items.map((att) => {
                  const meta = PHASE_META[att.phase] ?? { label: att.phase, tone: "neutral" as const };
                  return (
                    <tr
                      key={att.attachment_id}
                      className={selectedId === att.attachment_id ? "selected" : ""}
                    >
                      <td>
                        <button type="button" className="admin-item-link" onClick={() => selectAttachment(att.attachment_id)}>
                          {att.filename}
                        </button>
                        <div className="admin-muted small">{formatDateTime(att.created_at)}</div>
                      </td>
                      <td>
                        <div>{att.username}</div>
                      </td>
                      <td>
                        <span className={`admin-badge tone-${meta.tone}`} title={att.error || undefined}>{meta.label}</span>
                      </td>
                      <td className="mono">{att.attempts}</td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>

        <div className="admin-pagination">
          <span className="admin-muted">共 {total} 条附件任务</span>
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

      {/* 右侧附件详情与时间线抽屉 */}
      {selectedId && (
        <ModalDialog className="admin-drawer wide" label="附件任务详情" onDismiss={retrying ? undefined : () => selectAttachment(null)}>
            <header className="admin-drawer-head">
              <div>
                <h2>{detail?.attachment.filename ?? "附件任务详情"}</h2>
                <span className="mono admin-muted">{selectedId}</span>
              </div>
              <button type="button" className="admin-drawer-close" data-initial-focus disabled={retrying} onClick={() => selectAttachment(null)} aria-label="关闭附件详情">
                ×
              </button>
            </header>

            <div className="admin-drawer-body">
              {detailError && <div className="admin-alert danger" role="alert">{detailError}</div>}
              {detailNotice && <div className="admin-alert info" role="status">{detailNotice}</div>}

              {detailLoading ? (
                <p className="admin-empty-text">正在加载附件详情与时间线…</p>
              ) : detail ? (
                <>
                  <div className="admin-drawer-actions-bar">
                    <div className="admin-drawer-status-pill">
                      <span className={`admin-badge tone-${(PHASE_META[detail.attachment.phase] ?? { tone: "neutral" }).tone}`}>
                        {(PHASE_META[detail.attachment.phase] ?? { label: detail.attachment.phase }).label}
                      </span>
                      {!TERMINAL_PHASES.has(detail.attachment.phase) && (
                        <span className="admin-muted small">执行中 · 每 3 秒自动刷新</span>
                      )}
                    </div>
                    <div className="admin-action-row">
                      {isAttachmentRetryable(detail.attachment) && (
                        <button
                          type="button"
                          className="admin-btn primary"
                          disabled={retrying}
                          onClick={() => void handleRetry()}
                        >
                          {retrying ? "入队中…" : "重新入队重试"}
                        </button>
                      )}
                      <a
                        className="admin-btn"
                        href={detail.logs_url}
                        target="_blank"
                        rel="noreferrer"
                      >
                        查看完整日志 ↗
                      </a>
                    </div>
                  </div>

                  {detail.attachment.error && (
                    <div className="admin-alert danger">
                      <strong>失败摘要：</strong>{detail.attachment.error}
                    </div>
                  )}

                  <dl className="admin-meta-grid">
                    <div>
                      <dt>所属用户</dt>
                      <dd>{detail.attachment.username} <span className="mono admin-muted">({detail.attachment.user_id})</span></dd>
                    </div>
                    <div>
                      <dt>所属会话</dt>
                      <dd className="mono">{detail.attachment.conversation_id || "—"}</dd>
                    </div>
                    <div>
                      <dt>累计尝试次数</dt>
                      <dd className="mono">{detail.attachment.attempts}</dd>
                    </div>
                    <div>
                      <dt>有效期至</dt>
                      <dd className="mono">{formatDateTime(detail.attachment.expires_at)}</dd>
                    </div>
                    <div>
                      <dt>任务租约截止</dt>
                      <dd className="mono">{formatDateTime(detail.attachment.lease_expires_at)}</dd>
                    </div>
                    <div>
                      <dt>下次重试时间</dt>
                      <dd className="mono">{formatDateTime(detail.attachment.next_attempt_at)}</dd>
                    </div>
                    <div>
                      <dt>创建时间</dt>
                      <dd className="mono">{formatDateTime(detail.attachment.created_at)}</dd>
                    </div>
                    <div>
                      <dt>清理时间</dt>
                      <dd className="mono">{formatDateTime(detail.attachment.cleaned_at)}</dd>
                    </div>
                  </dl>

                  <div className="admin-drawer-section">
                    <h3>处理记录</h3>
                    {attemptSummaries.length === 0 ? (
                      <p className="admin-empty-text">暂无处理记录</p>
                    ) : (
                      <div className="admin-attempts-list">
                        {attemptSummaries.map(([attemptNo, evts]) => {
                          const lastEvt = evts[evts.length - 1];
                          return (
                            <div className="admin-attempt-card" key={attemptNo}>
                              <div className="admin-attempt-head">
                                <strong>{attemptNo ? `第 ${attemptNo} 次尝试` : "首次排队"}</strong>
                                <a
                                  className="admin-inline-link"
                                  href={lastEvt.logs_url}
                                  target="_blank"
                                  rel="noreferrer"
                                >
                                  查看本次日志 ↗
                                </a>
                              </div>

                              <ul className="admin-timeline">
                                {[...evts].reverse().map((evt) => {
                                  const meta = PHASE_META[evt.phase] ?? { label: evt.phase, tone: "neutral" as const };
                                  const dur = formatDurationMs(evt.duration_ms);
                                  return (
                                    <li key={evt.id}>
                                      <span className={`admin-timeline-dot tone-${meta.tone}`} />
                                      <div className="admin-timeline-content">
                                        <div className="admin-timeline-top">
                                          <span className={`admin-badge tone-${meta.tone}`}>{meta.label}</span>
                                          {evt.code && <code className="admin-code-pill">{evt.code}</code>}
                                          {dur && <span className="admin-muted small">前序耗时 {dur}</span>}
                                          <span className="mono admin-muted small">{formatDateTime(evt.created_at)}</span>
                                        </div>
                                        {evt.request_id && (
                                          <div className="mono admin-muted small">request_id: {evt.request_id}</div>
                                        )}
                                      </div>
                                    </li>
                                  );
                                })}
                              </ul>
                            </div>
                          );
                        })}
                      </div>
                    )}
                  </div>
                </>
              ) : null}
            </div>
        </ModalDialog>
      )}
    </div>
  );
}
