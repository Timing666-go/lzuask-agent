import { lazy, Suspense, useEffect, useMemo, useRef, useState } from "react";
import { ApiError } from "../api/client";
import type { ApiClient, TeacherNotes } from "../api/types";
import type { TextRange } from "./DocumentBody";

const DocumentBody = lazy(() => import("./DocumentBody"));
type Results = Record<number, TeacherNotes>;
type Props = {
  id: string;
  api: ApiClient;
  saved: Results;
  active: boolean;
  archived: boolean;
  onUnauthorized: () => void;
  showTeacher: (id: string) => void;
};

function plainQuote(text: string) {
  return text.replace(/<\/?(sup|sub|strong|em|b|i)>/gi, "").replace(/\*\*|__|^#+\s*/g, "").trim();
}

export function DocumentReader({ id, api, saved, active, archived, onUnauthorized, showTeacher }: Props) {
  const [sections, setSections] = useState<string[]>([]);
  const [results, setResults] = useState<Results>(saved);
  const [loadError, setLoadError] = useState("");
  const [reload, setReload] = useState(0);
  const [failures, setFailures] = useState<Record<number, string>>({});
  const [visible, setVisible] = useState([1]);
  const [all, setAll] = useState(false);
  const [working, setWorking] = useState(0);
  const [filter, setFilter] = useState("");
  const [selected, setSelected] = useState("");
  const paper = useRef<HTMLElement>(null);
  const sidebar = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (archived) {
      const history = Object.values(saved).sort((a, b) => a.page - b.page);
      if (!history.length) setLoadError("这份归档没有已保存的批注。");
      setSections(history.map(p => p.text));
      setResults(Object.fromEntries(history.map((p, i) => [i + 1, p])));
      return;
    }
    let live = true;
    setLoadError("");
    api.teacherSource!(id).then(({ sections }) => {
      if (!live) return;
      if (!sections.some(section => section.trim())) setLoadError("没有提取到可阅读的正文，请检查文档或更换文件。");
      setSections(sections);
      setResults(Object.fromEntries(Object.entries(saved).filter(([key, item]) => sections[Number(key) - 1] === item.text)));
    }).catch(e => {
      if (!live) return;
      if (e instanceof ApiError && e.status === 401) onUnauthorized();
      else setLoadError(e instanceof Error ? e.message : "无法读取文档");
    });
    return () => { live = false; };
  }, [api, id, archived, saved, reload, onUnauthorized]);

  // 原文立即展示。滚动停稳之后优先标注正在阅读的位置，全文模式在空闲时补齐其余位置。
  const next = visible.find(n => sections[n - 1] && !results[n] && !failures[n]) ??
    (all ? sections.findIndex((_, i) => !results[i + 1] && !failures[i + 1]) + 1 : 0);
  useEffect(() => {
    if (!active || archived || working || !next) return;
    const timer = window.setTimeout(() => setWorking(next), 300);
    return () => window.clearTimeout(timer);
  }, [working, active, archived, next]);

  useEffect(() => {
    if (!working) return;
    let live = true;
    api.teacherNotes!(id, working).then(data => {
      if (live) setResults(previous => ({ ...previous, [working]: data }));
    }).catch(e => {
      if (!live) return;
      if (e instanceof ApiError && e.status === 401) onUnauthorized();
      else {
        setFailures(previous => ({ ...previous, [working]: e instanceof Error ? e.message : "批注暂时不可用" }));
        setAll(false);
      }
    }).finally(() => { if (live) setWorking(0); });
    return () => { live = false; };
  }, [api, id, working, onUnauthorized]);

  const source = useMemo(() => {
    let start = 0;
    const offsets = sections.map(section => {
      const offset = start;
      start += section.length + (archived ? 2 : 0);
      return offset;
    });
    return { offsets, text: sections.join(archived ? "\n\n" : "") };
  }, [sections, archived]);

  const { notes, ranges } = useMemo(() => {
    const ranges: TextRange[] = [];
    const notes = Object.entries(results).flatMap(([section, result]) => {
      const offset = source.offsets[Number(section) - 1];
      if (offset === undefined) return [];
      return result.notes.flatMap((note, i) => {
        const teachers = note.teachers.filter(teacher => teacher.teacher_id && teacher.evidence?.trim());
        if (!teachers.length) return [];
        const local = result.text.indexOf(note.quote);
        if (local < 0) return [];
        const start = offset + local;
        const key = section + "-" + i;
        ranges.push({ start, end: start + note.quote.length, key, number: ranges.length + 1 });
        return [{ ...note, teachers, key }];
      });
    });
    return { notes, ranges };
  }, [results, source]);

  const keyword = filter.trim().toLowerCase();
  const matches = useMemo(() => notes.flatMap((note, index) => {
    const teachers = !keyword || plainQuote(note.quote).toLowerCase().includes(keyword)
      ? note.teachers
      : note.teachers.filter(t => [t.name, t.college, plainQuote(t.evidence)]
        .some(value => value.toLowerCase().includes(keyword)));
    return teachers.length ? [{ ...note, teachers, number: index + 1 }] : [];
  }), [notes, keyword]);
  const teacherCount = new Set(matches.flatMap(n => n.teachers.map(t => t.teacher_id))).size;
  const position = Math.max(0, matches.findIndex(note => note.key === selected));
  const current = matches[position]?.key;
  const pendingFocus = useRef("");
  useEffect(() => {
    if (!pendingFocus.current) return;
    const target = sidebar.current?.querySelector('[data-card="' + pendingFocus.current + '"]');
    target?.scrollIntoView?.({ block: "nearest" });
    pendingFocus.current = "";
  }, [current, filter]);

  function readPosition() {
    const article = paper.current;
    if (!article) return;
    const bounds = article.getBoundingClientRect();
    const seen = new Set<number>();
    for (const element of article.querySelectorAll<HTMLElement>("[data-section]")) {
      const rect = element.getBoundingClientRect();
      if (rect.top > bounds.bottom) break;
      if (rect.height && rect.bottom >= bounds.top) seen.add(Number(element.dataset.section));
    }
    if (article.scrollTop + article.clientHeight >= article.scrollHeight - 1) seen.add(sections.length);
    if (seen.size) setVisible(old => old.join() === [...seen].join() ? old : [...seen]);
  }

  function choose(key: string, fromPaper: boolean) {
    if (fromPaper && filter) {
      pendingFocus.current = key;
      setFilter("");
    }
    setSelected(key);
    const target = fromPaper ? sidebar.current?.querySelector('[data-card="' + key + '"]') :
      paper.current?.querySelector('[data-note="' + key + '"]');
    if (!target) return;
    const details = target.closest("details");
    if (details) details.open = true;
    target.scrollIntoView?.({ block: "center", behavior: "smooth" });
  }

  if (loadError) return <div className="dt-status" role="alert">{loadError}
    {!archived && <button className="ghost-button" onClick={() => setReload(n => n + 1)}>重试</button>}</div>;
  if (!sections.length) return <div className="dt-status" role="status">正在读取正文…</div>;

  const done = Object.keys(results).length;
  const pending = !archived && (working || next);
  const failed = Object.values(failures)[0];
  return <div className="dt-grid">
    <article className="dt-paper" aria-label="文档正文" ref={paper} onScroll={readPosition}
      onClick={e => {
        const key = (e.target as Element).closest<HTMLElement>("[data-note]")?.dataset.note;
        if (key) { e.preventDefault(); choose(key, true); }
      }}
      onKeyDown={e => {
        const key = (e.target as HTMLElement).dataset.note;
        if (key && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); choose(key, true); }
      }}>
      {archived && <p className="dt-info">原附件已过期，仅展示已保存的内容。</p>}
      <div className="dt-copy">
        <Suspense fallback={<p>正在排版…</p>}>
          <DocumentBody text={source.text} ranges={ranges} offsets={source.offsets} selected={current} />
        </Suspense>
      </div>
    </article>
    <aside className="dt-notes" aria-label="教师批注">
      <header className="dt-note-head">
        <div><h2>教师批注</h2><span>{matches.length} 项任务</span><span>{teacherCount} 位教师</span></div>
        {!archived && done < sections.length && sections.length > 1 &&
          <button onClick={() => setAll(!all)}>{all ? "暂停全文标注" : "标注全文"}</button>}
      </header>
      {!archived && <div className="dt-progress" role="status">
        <span>{pending ? (all ? "正在标注全文" : "正在匹配相关教师") :
          done === sections.length ? "已完成全文标注" : "随阅读自动标注"}</span>
        <span>{done} / {sections.length} 段 · {Math.floor(done / sections.length * 100)}%</span>
        <progress max={sections.length} value={done} aria-label="全文标注进度" />
      </div>}
      {notes.length > 0 && <div className="dt-filter">
        <input type="search" value={filter} placeholder="搜索任务、教师、学院或依据" aria-label="搜索批注"
          onChange={e => { setFilter(e.target.value); if (sidebar.current) sidebar.current.scrollTop = 0; }} />
        {matches.length > 1 && <nav aria-label="批注定位">
          <button type="button" aria-label="上一条批注" disabled={position === 0}
            onClick={() => { pendingFocus.current = matches[position-1].key; choose(pendingFocus.current, false); }}>↑</button>
          <span>{position + 1}/{matches.length}</span>
          <button type="button" aria-label="下一条批注" disabled={position + 1 >= matches.length}
            onClick={() => { pendingFocus.current = matches[position+1].key; choose(pendingFocus.current, false); }}>↓</button>
        </nav>}
      </div>}
      <div className="dt-list" ref={sidebar}>
        {notes.length > 0 && !matches.length && <p className="dt-info" role="status">
          暂无匹配批注。<button type="button" onClick={() => setFilter("")}>清除搜索</button>
        </p>}
        {!notes.length && !!pending && <p className="dt-info">正在查找档案依据。你可以继续阅读，批注会随原文位置更新。</p>}
        {failed && <p role="alert" className="dt-info">{failed} <button onClick={() => {
          setFailures({}); setAll(true);
        }}>重试</button></p>}
        {Object.values(results).some(r => r.incomplete) && <p className="dt-info">部分检索未完成，仅展示已核实的片段。</p>}
        {!notes.length && !pending && !failed && <p className="dt-info">已分析内容中暂无有档案依据的教师推荐。</p>}
        {matches.map(note => (
          <section key={note.key} data-card={note.key} className={current === note.key ? "dt-note is-selected" : "dt-note"}>
            <button type="button" className="dt-quote" aria-pressed={current === note.key}
              onClick={() => choose(note.key, false)} title="定位到原文">
              <span>{note.number}</span>
              <strong>{plainQuote(note.quote)}</strong>
              <svg width="15" height="15" viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.6" aria-hidden="true">
                <path d="M8 4H4v12h12v-4M9 11l7-7m-6 0h6v6"/>
              </svg>
            </button>
            {note.teachers.map(t => <div className="dt-person" key={t.teacher_id}>
              <button type="button" onClick={() => showTeacher(t.teacher_id)} title="查看教师档案">
                <span className="dt-initial" aria-hidden="true">{Array.from(t.name)[0]}</span>
                <strong>{t.name}</strong>
                <span>{t.college.replace(/^兰州大学/, "")}</span>
                <span aria-hidden="true">›</span>
              </button>
              <p><span className="dt-evidence-label">档案依据</span>{plainQuote(t.evidence)}</p>
            </div>)}
          </section>
        ))}
      </div>
    </aside>
  </div>;
}
