import { FormEvent, useEffect, useRef, useState } from "react";
import { ApiError } from "../api/client";
import type { ApiClient, Teacher, TeacherPage } from "../api/types";

interface TeacherDirectoryProps {
  api: ApiClient;
  colleges: string[];
  onUnauthorized: () => void;
}

const PAGE_SIZE = 8;

/**
 * 时间格式化。无效或缺失的时间返回空串 —— `Intl.DateTimeFormat.format` 收到
 * Invalid Date 会抛 RangeError，渲染期抛错会卸载整棵树（白屏）。所以即使这里
 * 的数据按契约应当有值，也不能让它成为崩溃点。
 */
function formatDate(value: string): string {
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return "";
  return new Intl.DateTimeFormat("zh-CN", { year: "numeric", month: "long", day: "numeric" }).format(parsed);
}

export function TeacherDirectory({ api, colleges, onUnauthorized }: TeacherDirectoryProps) {
  const [draftQuery, setDraftQuery] = useState("");
  const [query, setQuery] = useState("");
  const [college, setCollege] = useState("");
  const [page, setPage] = useState(1);
  const [refreshToken, setRefreshToken] = useState(0);
  const [result, setResult] = useState<TeacherPage | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [teacher, setTeacher] = useState<Teacher | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState("");
  const lastTrigger = useRef<HTMLElement | null>(null);

  useEffect(() => {
    let active = true;
    setLoading(true);
    setError("");
    api.listTeachers({ q: query, college, page, page_size: PAGE_SIZE }).then(
      (data) => {
        if (!active) return;
        setResult(data);
        setLoading(false);
      },
      (caught) => {
        if (!active) return;
        if (caught instanceof ApiError && caught.status === 401) {
          onUnauthorized();
          return;
        }
        setError(caught instanceof Error ? caught.message : "教师目录加载失败。 ");
        setLoading(false);
      },
    );
    return () => { active = false; };
  }, [api, college, onUnauthorized, page, query, refreshToken]);

  useEffect(() => {
    if (!drawerOpen) return;
    function closeOnEscape(event: globalThis.KeyboardEvent) {
      if (event.key === "Escape") closeDrawer();
    }
    document.addEventListener("keydown", closeOnEscape);
    return () => document.removeEventListener("keydown", closeOnEscape);
  }, [drawerOpen]);

  function submitSearch(event: FormEvent) {
    event.preventDefault();
    setPage(1);
    setQuery(draftQuery.trim());
  }

  function changeCollege(value: string) {
    setCollege(value);
    setPage(1);
  }

  async function openTeacher(teacherId: string, trigger: HTMLElement) {
    lastTrigger.current = trigger;
    setDrawerOpen(true);
    setTeacher(null);
    setDetailError("");
    setDetailLoading(true);
    try {
      setTeacher(await api.getTeacher(teacherId));
    } catch (caught) {
      if (caught instanceof ApiError && caught.status === 401) {
        onUnauthorized();
        return;
      }
      setDetailError(caught instanceof Error ? caught.message : "教师详情加载失败。 ");
    } finally {
      setDetailLoading(false);
    }
  }

  function closeDrawer() {
    setDrawerOpen(false);
    window.setTimeout(() => lastTrigger.current?.focus(), 0);
  }

  const totalPages = result ? Math.max(1, Math.ceil(result.total / result.page_size)) : 1;

  return (
    <section className="directory-view" aria-labelledby="directory-title">
      <header className="directory-header">
        <div>
          <span className="page-label">教师目录</span>
          <h1 id="directory-title">教师与研究方向</h1>
          <p>按姓名、研究方向或学院查找教师，详细信息以公开主页为准。</p>
        </div>
        <div className="directory-count">
          <strong>{result?.total ?? "—"}</strong><span>位匹配教师</span>
        </div>
      </header>

      <form className="directory-filters" onSubmit={submitSearch}>
        <label className="search-field">
          <span className="sr-only">搜索教师</span>
          <input
            value={draftQuery}
            onChange={(event) => setDraftQuery(event.target.value)}
            placeholder="搜索姓名或研究方向"
            maxLength={200}
          />
          <button type="submit">检索</button>
        </label>
        <label className="select-field">
          <span>学院</span>
          <select value={college} onChange={(event) => changeCollege(event.target.value)}>
            <option value="">全部学院</option>
            {colleges.map((item) => <option value={item} key={item}>{item}</option>)}
          </select>
        </label>
      </form>

      <div className="directory-results" aria-live="polite">
        {loading && Array.from({ length: PAGE_SIZE }, (_, index) => (
          <div className="teacher-card skeleton" key={index}><span /><span /><span /></div>
        ))}

        {!loading && error && (
          <div className="directory-empty" role="alert">
            <span>!</span><h2>目录暂时无法加载</h2><p>{error}</p>
            <button type="button" onClick={() => setRefreshToken((value) => value + 1)}>重新加载</button>
          </div>
        )}

        {!loading && !error && result?.items.length === 0 && (
          <div className="directory-empty">
            <span>∅</span><h2>没有找到匹配教师</h2><p>试试缩短关键词，或切换到全部学院。</p>
          </div>
        )}

        {!loading && !error && result?.items.map((item, index) => (
          <button
            className="teacher-card"
            type="button"
            onClick={(event) => void openTeacher(item.teacher_id, event.currentTarget)}
            key={item.teacher_id}
          >
            <span className="teacher-card-index">{String((page - 1) * PAGE_SIZE + index + 1).padStart(2, "0")}</span>
            <span className="teacher-card-heading">
              <strong>{item.name}</strong>
              <em>{item.title ?? "职称未公开"}</em>
            </span>
            <span className="teacher-college">{item.college}</span>
            <span className="teacher-interest">{item.research_interests ?? "研究方向暂未公开"}</span>
            <span className="teacher-card-arrow" aria-hidden="true">→</span>
          </button>
        ))}
      </div>

      {!loading && !error && result && result.total > 0 && (
        <nav className="pagination" aria-label="教师目录分页">
          <button type="button" disabled={page <= 1} onClick={() => setPage((value) => value - 1)}>← 上一页</button>
          <span><strong>{page}</strong> / {totalPages}</span>
          <button type="button" disabled={page >= totalPages} onClick={() => setPage((value) => value + 1)}>下一页 →</button>
        </nav>
      )}

      {drawerOpen && (
        <div className="drawer-layer">
          <button className="drawer-backdrop" type="button" onClick={closeDrawer} aria-label="关闭教师详情" />
          <aside className="teacher-drawer" role="dialog" aria-modal="true" aria-labelledby="teacher-detail-title">
            <button className="drawer-close" type="button" onClick={closeDrawer} autoFocus aria-label="关闭教师详情">×</button>
            {detailLoading && <div className="drawer-loading" role="status"><span />正在读取教师资料</div>}
            {detailError && <div className="drawer-error" role="alert"><strong>无法打开详情</strong><p>{detailError}</p></div>}
            {teacher && (
              <div className="teacher-detail">
                <span className="detail-eyebrow">教师公开资料</span>
                <h2 id="teacher-detail-title">{teacher.name}</h2>
                <p className="detail-title">{teacher.title ?? "职称未公开"} · {teacher.college}</p>

                <section>
                  <h3>研究方向</h3>
                  <p className="detail-interest">{teacher.research_interests ?? "暂未公开"}</p>
                </section>

                {teacher.biography && <section><h3>个人简介</h3><p>{teacher.biography}</p></section>}

                <section>
                  <h3>公开联系方式</h3>
                  <dl className="contact-list">
                    <div><dt>邮箱</dt><dd>{teacher.email ? <a href={`mailto:${teacher.email}`}>{teacher.email}</a> : "未公开"}</dd></div>
                    <div><dt>电话</dt><dd>{teacher.phone ?? "未公开"}</dd></div>
                    <div><dt>办公室</dt><dd>{teacher.office ?? "未公开"}</dd></div>
                  </dl>
                </section>

                <footer className="detail-source">
                  {formatDate(teacher.fetched_at) && <span>资料更新于 {formatDate(teacher.fetched_at)}</span>}
                  {teacher.profile_url ? (
                    <a href={teacher.profile_url} target="_blank" rel="noreferrer">查看教师主页 ↗</a>
                  ) : (
                    // 没有个人主页：不渲染假的"教师主页"链接，改指名单来源页并说明粒度。
                    <span className="detail-source-note">
                      该教师暂无个人主页
                      {teacher.source_url && (
                        <>
                          {" · "}
                          <a href={teacher.source_url} target="_blank" rel="noreferrer">查看学院名单页 ↗</a>
                        </>
                      )}
                    </span>
                  )}
                </footer>
              </div>
            )}
          </aside>
        </div>
      )}
    </section>
  );
}
