import { useEffect, useRef, useState } from "react";
import { ApiError } from "../api/client";
import type { ApiClient, Teacher, TeacherDocumentItem, TeacherNotes } from "../api/types";
import { formatConversationTime } from "../utils/conversations";
import { useDocumentUpload } from "../components/DocumentUpload";
import { ModalDialog } from "../components/ModalDialog";
import { DocumentReader } from "./DocumentReader";
import "./workflow/workflow.css";
import "./DocumentTeachers.css";

const acceptedExtensions = [".pdf", ".docx", ".doc", ".txt", ".md"];

const example = `黄河上游生态监测与治理研究

一、流域监测
利用多源卫星遥感数据开展黄河上游植被覆盖变化监测，识别生态退化区域。

二、污染治理
研究重金属污染土壤的微生物修复技术，开展野外样地验证。

三、风险预警
构建基于深度学习的流域洪水预报模型，提高极端降水过程中的预警能力。`;

type Props = { api: ApiClient; onUnauthorized: () => void };

function TeacherProfile({ api, onUnauthorized, id, close }: Props & { id: string; close: () => void }) {
  const [teacher, setTeacher] = useState<Teacher>();
  const [error, setError] = useState("");
  useEffect(() => {
    let live = true;
    api.getTeacher(id).then(item => { if (live) setTeacher(item); }).catch(e => {
      if (!live) return;
      if (e instanceof ApiError && e.status === 401) onUnauthorized();
      else setError("暂时无法加载教师档案。");
    });
    return () => { live = false; };
  }, [api, id, onUnauthorized]);
  return <ModalDialog className="dt-profile" label="教师档案" onDismiss={close}>
    <button type="button" className="ghost-button" onClick={close} data-initial-focus>关闭</button>
    {teacher ? <>
      <h2>{teacher.name}</h2>
      <p>{teacher.college} · {teacher.title || "职称未公开"}</p>
      <h3>研究方向</h3>
      <p>{teacher.research_interests || "暂未公开"}</p>
      {teacher.biography && <p>{teacher.biography}</p>}
      {teacher.profile_url && /^https?:\/\//i.test(teacher.profile_url) &&
        <a href={teacher.profile_url} target="_blank" rel="noreferrer">查看教师主页 ↗</a>}
    </> : <p role="status">{error || "正在读取教师档案…"}</p>}
  </ModalDialog>;
}

function DocumentHistory({ api, onUnauthorized, current, refresh, onOpen, onClear, onClose }: Props & {
  current?: string;
  refresh: string;
  onOpen: (item: TeacherDocumentItem, pages: Record<number, TeacherNotes>) => void;
  onClear: () => void;
  onClose: () => void;
}) {
  const [items, setItems] = useState<TeacherDocumentItem[]>([]);
  const [query, setQuery] = useState("");
  const [error, setError] = useState("");
  const [pending, setPending] = useState(false);
  const [reload, setReload] = useState(0);

  useEffect(() => {
    if (!api.teacherHistory) return;
    let live = true;
    let timer: number | undefined;
    const load = async () => {
      try {
        const response = await api.teacherHistory!();
        if (!live) return;
        setItems(response.items);
        if (response.items.some(item => item.status === "parsing")) timer = window.setTimeout(load, 5000);
      } catch (e) {
        if (!live) return;
        if (e instanceof ApiError && e.status === 401) onUnauthorized();
        else setError("读取文档历史失败");
      }
    };
    setError("");
    void load();
    return () => { live = false; window.clearTimeout(timer); };
  }, [api, onUnauthorized, refresh, reload]);

  async function act(item: TeacherDocumentItem, remove = false) {
    if (remove && !window.confirm("删除这份文档的历史记录和已保存的批注？")) return;
    setPending(true);
    setError("");
    try {
      if (remove) {
        await api.removeTeacherHistory!(item.attachment_id);
        if (current === item.attachment_id) onClear();
        setItems(list => list.filter(entry => entry.attachment_id !== item.attachment_id));
        setReload(n => n + 1);
      } else {
        const saved = await api.savedTeacherNotes!(item.attachment_id);
        onOpen(item, saved);
      }
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) onUnauthorized();
      else setError(e instanceof Error ? e.message : "操作失败，请重试");
    } finally {
      setPending(false);
    }
  }
  const visible = items.filter(item => item.filename.toLowerCase().includes(query.trim().toLowerCase()));
  return <div className="history-layer">
    <button type="button" className="history-backdrop" aria-label="关闭文档历史" tabIndex={-1} onClick={onClose} />
    <aside className="history-panel" role="dialog" aria-modal="true" aria-label="文档历史"
      onKeyDown={event => {
        if (event.key === "Escape") onClose();
        if (event.key !== "Tab") return;
        const controls = event.currentTarget.querySelectorAll<HTMLElement>("input, button:enabled");
        const first = controls[0], last = controls[controls.length - 1];
        if (event.target === (event.shiftKey ? first : last)) {
          event.preventDefault();
          (event.shiftKey ? last : first)?.focus();
        }
      }}>
      <header className="history-head"><span>文档历史</span>
        <button type="button" className="history-close" autoFocus onClick={onClose} aria-label="收起文档历史">×</button>
      </header>
      <button type="button" className="history-new" disabled={pending} onClick={() => { onClear(); onClose(); }}>＋ 新文档</button>
      <div className="history-search"><input type="search" placeholder="搜索文档历史" aria-label="搜索文档历史"
        value={query} onChange={e => setQuery(e.target.value)} /></div>
      {error && <p className="history-error" role="alert">{error} <button onClick={() => setReload(n => n + 1)}>重试</button></p>}
      {!error && !visible.length && <p className="history-empty">{query ? "没有匹配的文档" : "暂无文档记录"}</p>}
      <ul className="history-list">{visible.map(item => (
        <li key={item.attachment_id} className={"history-item" + (current === item.attachment_id ? " active" : "")}>
          <button type="button" className="history-open" disabled={pending}
            onClick={() => current === item.attachment_id ? onClose() : void act(item)}
            title={item.filename} aria-current={current === item.attachment_id}>
            <strong>{item.filename}</strong>
            <small>{formatConversationTime(item.updated_at)} · {item.expired ? "已归档" :
              item.status === "failed" ? "处理失败" : item.status === "parsing" ? "处理中" :
              item.last_page ? "批注已保存" : "待分析"}</small>
          </button>
          <button type="button" className="history-delete" aria-label={`删除 ${item.filename}`}
            disabled={pending} onClick={() => void act(item, true)}>×</button>
        </li>
      ))}</ul>
    </aside>
  </div>;
}

export function DocumentTeachers({ api, onUnauthorized, active = true }: Props & { active?: boolean }) {
  const field = useDocumentUpload(api, onUnauthorized);
  const [sidebar, setSidebar] = useState(false);
  const [archived, setArchived] = useState(false);
  const input = useRef<HTMLInputElement>(null);
  const toggle = useRef<HTMLButtonElement>(null);
  const [drag, setDrag] = useState(false);
  const [teacher, setTeacher] = useState("");
  const [saved, setSaved] = useState<Record<number, TeacherNotes>>({});
  const id = field.attachment?.ready ? field.attachment.attachment_id : "";
  function close() {
    setSidebar(false);
    toggle.current?.focus();
  }
  function clear() {
    field.clear();
    setSaved({});
    setArchived(false);
  }
  function upload(file?: File) {
    setDrag(false);
    if (!file) return;
    if (!acceptedExtensions.some(ext => file.name.toLowerCase().endsWith(ext))) {
      field.setError("请选择 PDF、Word、TXT 或 Markdown 文档。");
      return;
    }
    void field.upload(file, true);
  }
  const historyEnabled = api.teacherHistory && api.savedTeacherNotes && api.removeTeacherHistory;
  return <section className="workflow-workspace dt-layout" aria-label="文档找教师">
    <header className="workflow-toolbar">
      <div className="chat-toolbar-lead">
        {historyEnabled && <button type="button" ref={toggle} className="history-toggle" aria-label="文档历史"
          aria-expanded={sidebar} onClick={() => setSidebar(true)}><span className="history-bars" aria-hidden="true" /></button>}
        <h1 title={field.attachment?.filename}>{field.attachment?.filename || "文档找教师"}</h1>
      </div>
      <button className="new-conversation" type="button" onClick={() => {
        if (field.attachment || field.pending) clear();
        else input.current?.click();
      }}>＋ 新文档</button>
    </header>
    {historyEnabled && active && sidebar && <DocumentHistory api={api} onUnauthorized={onUnauthorized}
      current={field.attachment?.attachment_id} refresh={field.attachment?.status || ""}
      onClear={clear} onClose={close}
      onOpen={(item, data) => {
        clear();
        field.setAttachment(item);
        setSaved(data);
        setArchived(item.expired);
        close();
      }} />}
    <div className="dt-work">
    {!id && !field.pending ? (
      <div className="dt-welcome">
        <div className="dt-kicker">科研协作 <span>/</span> 文档找教师</div>
        <h2>从项目需求找到合适的教师</h2>
        <p>上传项目指南或合作协议，阅读原文时查看推荐，逐条核对教师档案。</p>
        <div className={drag ? "dt-drop is-over" : "dt-drop"}
          onDragOver={e => { e.preventDefault(); setDrag(true); }}
          onDragLeave={() => setDrag(false)}
          onDrop={e => { e.preventDefault(); upload(e.dataTransfer.files[0]); }}>
          <svg width="88" height="72" viewBox="0 0 88 72" fill="none" aria-hidden="true">
            <rect x="14" y="11" width="42" height="51" rx="5" transform="rotate(-9 14 11)" fill="#dceaf9" />
            <rect x="23" y="5" width="45" height="58" rx="5" fill="white" stroke="#86abd0" strokeWidth="1.5" />
            <path d="M32 17h14M32 25h26M32 45h16M32 52h22" stroke="#86abd0" strokeWidth="2.5" strokeLinecap="round"/>
            <path d="M31 35h29" stroke="#bce4dc" strokeWidth="7"/>
            <path d="M57 27h21a3 3 0 0 1 3 3v12a3 3 0 0 1-3 3H64l-7 6z" fill="#1465b3"/>
            <path d="M63 34h12m-12 5h7" stroke="white" strokeWidth="2" strokeLinecap="round"/>
          </svg>
          <input type="file" hidden accept={acceptedExtensions.join(",")} ref={input} aria-label="选择项目文档"
            onChange={e => { upload(e.target.files?.[0]); e.target.value = ""; }} />
          <button className="primary-button" type="button" onClick={() => input.current?.click()}>选择文档</button>
          <span>也可以拖放到这里</span>
          <div className="dt-formats"><span>PDF</span><span>Word</span><span>TXT</span><span>Markdown</span>最大 20 MB</div>
        </div>
        {field.feedback && <p role="alert">{field.feedback}</p>}
        <ol className="dt-steps">
          <li>上传文档</li><li>点选高亮需求</li><li>核对教师与依据</li>
        </ol>
        <button className="dt-demo" type="button"
          onClick={() => upload(new File([example], "黄河上游生态监测与治理研究.txt", { type: "text/plain" }))}>
          试用示例 · 黄河上游生态监测与治理研究 →</button>
        <small>内容将交由 DeepSeek 分析，请勿上传涉密文件。已分析段落与批注会保存到个人历史。</small>
      </div>
    ) : field.pending ? (
      <div className="dt-status" role="status">
        <strong>{field.attachment?.filename || "项目文档"}</strong>
        <progress aria-label="处理文档" />
        {field.uploading ? "正在上传文档…" : "正在解析文档…"}
      </div>
    ) : (
      <DocumentReader key={id} id={id} saved={saved} archived={archived} api={api} active={active}
        onUnauthorized={onUnauthorized} showTeacher={setTeacher} />
    )}
    {teacher && <TeacherProfile api={api} onUnauthorized={onUnauthorized} id={teacher} close={() => setTeacher("")} />}
    </div>
  </section>;
}
