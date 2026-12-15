import { useEffect, useRef, useState, type FormEvent } from "react";
import { ApiError } from "../api/client";
import type { ApiClient, ProjectCard, ProjectKind, ProjectSearchResult } from "../api/types";
import { createClientTurnId } from "../utils/conversations";
import "./workbenches.css";

const categories: { kind?: ProjectKind; label: string }[] = [
  { label: "全部资料" }, { kind: "program_guide", label: "科技计划指南" },
  { kind: "framework_agreement", label: "合作框架协议" }, { kind: "enterprise_challenge", label: "企业揭榜挂帅" },
];
const statusLabels = { open: "申报中", closed: "已截止", review: "窗口待核实", cooperation: "合作对接资料" };
const dateFormatter = new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", dateStyle: "medium", timeStyle: "short" });
const pageSize = 20;

function projectStatus(project: ProjectCard) {
  return project.guide_status === "draft" ? "征求意见稿" : statusLabels[project.status];
}

function sourceLink(project: ProjectCard) {
  const base = (import.meta.env.VITE_API_BASE_URL ?? "").replace(/\/$/, "");
  return project.source_url.startsWith("/api/") ? base + project.source_url : project.source_url;
}

interface ProjectViewProps {
  api: ApiClient;
  onDraft: (project: ProjectCard) => void;
  onUnauthorized: () => void;
}

export function ProjectView({ api, onDraft, onUnauthorized }: ProjectViewProps) {
  const [query, setQuery] = useState("");
  const [searched, setSearched] = useState("");
  const [kind, setKind] = useState<ProjectKind>();
  const [savedOnly, setSavedOnly] = useState(false);
  const [offset, setOffset] = useState(0);
  const [refresh, setRefresh] = useState(0);
  const [data, setData] = useState<ProjectSearchResult | null>(null);
  const [selectedId, setSelectedId] = useState("");
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState<string | null>(null);
  const [error, setError] = useState("");
  const pendingSubmission = useRef<{ query: string; id: string } | null>(null);

  useEffect(() => {
    if (!api.searchProjects) return;
    let active = true;
    setError("");
    setLoading(true);
    // 只有主动提交的搜索携带轮次 ID。翻页、筛选和刷新备选只重新读取项目。
    const submission = offset === 0 && pendingSubmission.current?.query === searched ? pendingSubmission.current.id : undefined;
    if (submission) pendingSubmission.current = null;
    void api.searchProjects({ q: searched, kind, saved_only: savedOnly, offset }, submission).then(result => {
      if (!active) return;
      if (offset && offset >= result.total) {
        setOffset(Math.max(0, Math.floor((result.total - 1) / pageSize) * pageSize));
        return;
      }
      setData(result);
    }).catch(failure => {
      if (!active) return;
      if (failure instanceof ApiError && failure.status === 401) onUnauthorized();
      else setError(failure instanceof Error ? failure.message : "项目资料加载失败，请重试。");
    }).finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [api, kind, offset, onUnauthorized, refresh, savedOnly, searched]);

  const selected = data?.items.find(item => item.project_id === selectedId) ?? data?.items[0];

  function search(value: string) {
    setQuery(value);
    setSearched(value.trim());
    setOffset(0);
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    const text = query.trim();
    pendingSubmission.current = text ? { query: text, id: createClientTurnId() } : null;
    search(query);
    setRefresh(value => value + 1);
  }

  async function toggleBookmark(project: ProjectCard) {
    if (!api.setProjectBookmark || saving) return;
    setSaving(project.project_id);
    setError("");
    try {
      await api.setProjectBookmark(project.project_id, !project.saved);
      setRefresh(value => value + 1);
    } catch (failure) {
      if (failure instanceof ApiError && failure.status === 401) onUnauthorized();
      else setError(failure instanceof Error ? failure.message : "更新项目备选失败，请重试。");
    } finally {
      setSaving(null);
    }
  }

  return <section className="research-workbench project-workbench" aria-labelledby="project-workbench-title">
    <header className="workbench-heading">
      <div><h2 id="project-workbench-title">接项目</h2><p>按方向查项目，核对来源和参与条件。</p></div>
      <span className="project-library-label">已有项目资料库</span>
    </header>
    <form className="project-search" onSubmit={submit}>
      <span className="project-search-icon" aria-hidden="true" />
      <input type="search" aria-label="研究方向或项目关键词" maxLength={120} value={query}
        onChange={event => setQuery(event.target.value)} placeholder="例如，按我的研究方向推荐项目，或直接输入智能储能" />
      <button type="submit" className="workbench-action">匹配项目</button>
    </form>
    <div className="project-suggestions"><span>示例方向</span>
      {["智能储能", "院企合作", "电池安全"].map(term => <button type="button" key={term} onClick={() => {
        setKind(undefined); setSavedOnly(false); search(term);
      }}>{term}</button>)}
      {searched && <button type="button" onClick={() => search("")}>清空关键词</button>}
    </div>
    <div className="project-filters">
      <div className="project-tabs" aria-label="项目资料类型">
        {categories.map(item => <button type="button" key={item.label} aria-pressed={kind === item.kind}
          onClick={() => { setKind(item.kind); setOffset(0); }}>{item.label}</button>)}
      </div>
      <button type="button" className="workbench-secondary project-saved" aria-pressed={savedOnly}
        onClick={() => { setSavedOnly(value => !value); setOffset(0); }}>项目备选（{data?.saved_count ?? 0}）</button>
    </div>
    {error && <p className="workbench-error" role="alert">{error}</p>}
    {!loading && data?.notice && <p role="status" className="workbench-status">{data.notice}</p>}
    <div className="project-library-layout">
      <section aria-label="匹配项目列表" aria-busy={loading}>
        <div className="project-list-caption"><h3>{searched ? `“${searched}”的匹配结果` : "可查阅的项目机会"}</h3>
          <span>{data?.total ?? 0} 份资料</span></div>
        {loading && <p className="workbench-empty" role="status">正在读取项目资料…</p>}
        {!loading && !data?.items.length && <div className="workbench-empty">
          <strong>{savedOnly ? "当前筛选下没有备选项目" : "没有匹配的项目资料"}</strong>
          <button type="button" className="workbench-secondary" onClick={() => {
            search(""); setKind(undefined); setSavedOnly(false); setRefresh(value => value + 1);
          }}>查看全部资料</button>
        </div>}
        {!loading && data?.items.map(project => <article key={project.project_id}
          className={`project-row${selected?.project_id === project.project_id ? " selected" : ""}`}>
          <div className="project-row-kind"><span>{[project.year, project.project_level,
            categories.find(item => item.kind === project.kind)?.label, project.project_code].filter(Boolean).join(" · ")}</span>
            <small>{projectStatus(project)}</small></div>
          <button type="button" className="project-open" onClick={() => setSelectedId(project.project_id)}
            aria-pressed={selected?.project_id === project.project_id}>
            <h4>{project.title}</h4><p>{project.summary}</p>
          </button>
          <ul className="project-tags" aria-label="技术标签">{project.tags.map(tag => <li key={tag}>{tag}</li>)}</ul>
          <div className="project-row-footer"><span>{project.organization}</span>
            <button type="button" disabled={Boolean(saving)} aria-pressed={project.saved}
              onClick={() => void toggleBookmark(project)}>{project.saved ? "已加入备选" : "加入备选"}</button></div>
        </article>)}
        {!loading && data && data.total > pageSize && <div className="project-pagination">
          <button type="button" className="workbench-secondary" disabled={offset === 0} onClick={() => setOffset(offset - pageSize)}>上一页</button>
          <button type="button" className="workbench-secondary" disabled={offset + pageSize >= data.total} onClick={() => setOffset(offset + pageSize)}>下一页</button>
        </div>}
      </section>
      <aside className="project-detail" aria-label="项目详情">
        {selected && !loading ? <>
          <span className="project-detail-label">项目匹配分析</span><h3>{selected.title}</h3>
          <p className="project-detail-origin">{selected.organization} · {projectStatus(selected)}</p>
          {selected.project_code && <p>{selected.source_title}</p>}
          <section><h4>方向与原文依据</h4>
            {selected.matched_terms.length > 0 && <p>匹配到 {selected.matched_terms.join("、")}</p>}
            {selected.semantic_match && <p>按研究方向语义匹配，建议核对原文。</p>}
            <p>{selected.guide_fields?.research_content || selected.source_excerpt}</p>
            <a href={sourceLink(selected)} target="_blank" rel="noreferrer">查看来源原文</a></section>
          {selected.guide_fields?.assessment_metrics && <details>
            <summary>考核指标与预期成果</summary><p>{selected.guide_fields.assessment_metrics}</p>
          </details>}
          <section><h4>{selected.kind === "framework_agreement" ? "合作范围与核实事项" : "参与前要核对什么"}</h4>
            {selected.closes_at && <p>原公告截止时间 {dateFormatter.format(new Date(selected.closes_at))}</p>}
            <ul>{selected.conditions.map(condition => <li key={condition}>{condition}</li>)}</ul></section>
          <button type="button" className="workbench-action" onClick={() => onDraft(selected)}>针对这个项目拟方案</button>
        </> : <p>选中一份资料后查看匹配依据和参与条件。</p>}
      </aside>
    </div>
  </section>;
}
