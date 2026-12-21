import { useEffect, useRef, useState, type DragEvent, type FormEvent } from "react";
import { ApiError } from "../api/client";
import type { ApiClient, Attachment, ProjectCard, ProposalContent, ProposalDetail, ProposalInput, ProposalSectionId, PendingOutline, OutlineItem } from "../api/types";
import { AnswerText } from "../components/AnswerText";
import { createClientTurnId } from "../utils/conversations";
import { attachmentAllowedExts, attachmentMaxBytes, dragHasFiles } from "../utils/chatUploads";
import { downloadProposalDocx } from "../utils/proposalDocx";
import { proposalSectionTitles } from "../utils/proposalSections";
import { WorkflowHistory } from "./workflow/WorkflowHistory";
import "./workbenches.css";

const materialLimit = 6;
const stageLabels: Record<string, string> = {
  regenerate: "正在重新整理正文", plan: "梳理资料与规划章节", generate: "撰写初稿", reflection: "对照资料审查初稿",
  revise: "修订相关章节", finalize: "核验引用并保存",
};

function startingInputs(project?: ProjectCard): ProposalInput {
  return {
    brief: project ? `围绕「${project.title}」起草一份科研合作对接方案。` : "",
    partner: "", college: "", writing_requirements: "", attachment_ids: [],
    project_id: project?.project_id ?? null, project_revision: project?.source_revision ?? null,
  };
}

interface ProposalViewProps {
  api: ApiClient;
  project?: ProjectCard;
  onGuard?: (state: "busy" | "dirty" | null) => void;
  onUnauthorized: () => void;
}

type Work = "planning" | "generating" | "saving" | "opening" | "uploading";

export function ProposalView({ api, project, onGuard, onUnauthorized }: ProposalViewProps) {
  const [inputs, setInputs] = useState(() => startingInputs(project));
  const [initialInput, setInitialInput] = useState(() => startingInputs(project));
  const [projectLabel, setProjectLabel] = useState(project?.title ?? "");
  const [conversationId, setConversationId] = useState<string | null>(null);
  const [detail, setDetail] = useState<ProposalDetail | null>(null);
  const [materials, setMaterials] = useState<Attachment[]>([]);
  const [outline, setOutline] = useState<PendingOutline | null>(null);
  const [chapters, setChapters] = useState<OutlineItem[]>([]);
  const [titles, setTitles] = useState("");
  const specified = titles.split(/\r?\n/).map(s => s.trim()).filter(Boolean);
  const restoreId = useRef(!project ? new URLSearchParams(window.location.search).get("proposal_id") : null);
  const [editing, setEditing] = useState<ProposalContent | null>(null);
  const [busy, setBusy] = useState<Work | null>(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [activeSection, setActiveSection] = useState("background");
  const [stage, setStage] = useState("plan");
  const [live, setLive] = useState<Partial<Record<ProposalSectionId, string>>>({});
  const [writing, setWriting] = useState<ProposalSectionId | null>(null);
  const pending = useRef<AbortController | null>(null);
  useEffect(() => () => { pending.current?.abort(); onGuard?.(null); }, [onGuard]);
  const operation = useRef<Work | null>(null);
  const generation = useRef<{ fingerprint: string; key: string } | null>(null);
  const draft = detail?.draft ?? null;
  const draftIsCurrent = draft?.revision === detail?.current_revision;

  function report(failure: unknown, fallback: string) {
    if (failure instanceof ApiError && failure.status === 401) onUnauthorized();
    else setError(failure instanceof Error ? failure.message : fallback);
  }

  function start(operationType: Work): boolean {
    if (operation.current) return false;
    operation.current = operationType;
    setBusy(operationType);
    setError("");
    setNotice("");
    return true;
  }

  function settle() {
    operation.current = null;
    setBusy(null);
  }

  const pollingIds = materials.filter(item => item.status === "parsing").map(item => item.attachment_id).join(",");
  useEffect(() => {
    if (!pollingIds) return;
    const ids = pollingIds.split(",");
    let stopped = false;
    let timeout: number;
    let attempts = 0;
    async function poll() {
      const states = await Promise.allSettled(ids.map(id => api.getAttachment(id)));
      if (stopped) return;
      const updates = new Map<string, Attachment>();
      let waiting = false;
      for (const [index, result] of states.entries()) {
        if (result.status === "fulfilled") {
          updates.set(ids[index], result.value);
          waiting ||= result.value.status === "parsing";
        } else if (result.reason instanceof ApiError && result.reason.status === 401) {
          onUnauthorized();
          return;
        } else if (result.reason instanceof ApiError && result.reason.status === 404) {
          updates.set(ids[index], { attachment_id: ids[index], filename: "", ready: false, status: "failed", message: "材料已过期" });
        } else {
          waiting = true;
        }
      }
      setMaterials(current => current.map(item => {
        const update = updates.get(item.attachment_id);
        return update ? { ...update, filename: update.filename || item.filename } : item;
      }));
      if (waiting && ++attempts < 210) timeout = window.setTimeout(poll, 2000);
      else if (waiting) setMaterials(current => current.map(item => item.status === "parsing" && ids.includes(item.attachment_id)
        ? { ...item, status: "failed", ready: false, message: "解析等待超时" } : item));
    }
    timeout = window.setTimeout(poll, 2000);
    return () => { stopped = true; window.clearTimeout(timeout); };
  }, [api, onUnauthorized, pollingIds]);

  async function ensureConversation(): Promise<string> {
    if (conversationId) return conversationId;
    const conv = await api.createConversation(projectLabel.slice(0, 120), "proposal");
    setConversationId(conv.conversation_id);
    return conv.conversation_id;
  }

  function rememberId(id: string | null) {
    const url = new URL(window.location.href);
    if (id) url.searchParams.set("proposal_id", id);
    else url.searchParams.delete("proposal_id");
    window.history.replaceState(window.history.state, "", url);
  }

  useEffect(() => {
    const id = restoreId.current;
    if (id) {
      restoreId.current = null;
      void openDraft(id).catch(failure => report(failure, "恢复方案失败，可从历史重新打开。"));
    } else if (project) rememberId(null);
  }, []);

  function acceptOutline(value: PendingOutline | null) {
    setOutline(value);
    setChapters(value?.sections ?? []);
    setTitles("");
  }

  function startNew() {
    if (unsaved && !window.confirm("放弃未保存的修改并开启新对话？")) return;
    setConversationId(null);
    rememberId(null);
    acceptOutline(null);
    setDetail(null);
    setInputs(startingInputs());
    setInitialInput(startingInputs());
    setProjectLabel("");
    setMaterials([]);
    setEditing(null);
    setNotice("");
    setError("");
    generation.current = null;
  }

  async function openDraft(id: string, revision?: number) {
    if (!api.getProposal || (unsaved && !window.confirm("放弃未保存的修改并打开另一份文稿？")) || !start("opening")) return;
    try {
      const restored = await api.getProposal(id, revision);
      const saved = restored.draft;
      const plan = restored.outline ?? null;
      acceptOutline(plan);
      rememberId(id);
      setConversationId(id);
      setDetail(restored);
      setEditing(null);
      setInputs(plan?.inputs ?? saved?.inputs ?? startingInputs());
      setInitialInput(plan?.inputs ?? saved?.inputs ?? startingInputs());
      setProjectLabel(saved?.sources.find(source => source.evidence_id === "P1")?.title ?? "");
      generation.current = plan?.resume_client_turn_id ? {
        fingerprint: JSON.stringify({ outline_token: plan.outline_token, sections: plan.sections }),
        key: plan.resume_client_turn_id,
      } : null;
      const refs = plan?.attachments ?? saved?.attachments ?? [];
      setMaterials(await Promise.all(refs.map(async item => {
        try {
          return await api.getAttachment(item.attachment_id);
        } catch (failure) {
          return { ...item, ready: false, status: "failed" as const, message: failure instanceof ApiError && failure.status === 404
            ? "材料已过期" : "无法读取材料状态" };
        }
      })));
    } finally {
      settle();
    }
  }

  async function uploadFiles(files: File[]) {
    if (!files.length || !start("uploading")) return;
    const available = materialLimit - materials.length;
    const valid = files.filter(file => file.size > 0 && file.size <= attachmentMaxBytes
      && attachmentAllowedExts.some(ext => file.name.toLowerCase().endsWith(ext))).slice(0, available);
    const issues = valid.length < files.length ? ["部分文件格式、大小或数量不符合上传要求。"] : [];
    try {
      if (valid.length) {
        const id = await ensureConversation();
        for (const file of valid) {
          try {
            const attachment = await api.uploadAttachment(file, id);
            setMaterials(previous => [...previous, attachment]);
          } catch (failure) {
            if (failure instanceof ApiError && failure.status === 401) { onUnauthorized(); return; }
            issues.push(`${file.name} 上传失败${failure instanceof Error ? `（${failure.message}）` : ""}。`);
          }
        }
      }
      if (issues.length) setError(issues.join(" "));
    } catch (failure) {
      report(failure, "上传参考材料失败，请重试。");
    } finally {
      settle();
    }
  }

  const currentInput: ProposalInput = {
    ...inputs, brief: inputs.brief.trim(), partner: inputs.partner.trim(), college: inputs.college.trim(),
    writing_requirements: inputs.writing_requirements.trim(), attachment_ids: materials.map(item => item.attachment_id),
  };
  const dirtyInputs = Boolean(draft && Object.keys(currentInput).some(key => {
    const field = key as keyof ProposalInput;
    return JSON.stringify(currentInput[field]) !== JSON.stringify(draft.inputs[field]);
  }));

  const outlineChanged = Boolean(outline && (Object.keys(currentInput) as (keyof ProposalInput)[]).some(
    key => JSON.stringify(currentInput[key]) !== JSON.stringify(outline.inputs[key])));
  const outlineDirty = Boolean(outline && JSON.stringify(outline.sections) !== JSON.stringify(chapters));
  const unsaved = Boolean(editing || titles.trim()) || (outline ? outlineChanged || outlineDirty :
    draft ? dirtyInputs : JSON.stringify(inputs) !== JSON.stringify(initialInput) || materials.length > 0);
  useEffect(() => {
    onGuard?.(busy ? "busy" : unsaved ? "dirty" : null);
    if (!unsaved) return;
    function warn(event: BeforeUnloadEvent) { event.preventDefault(); event.returnValue = ""; }
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [busy, unsaved, onGuard]);

  async function prepare(event: FormEvent) {
    event.preventDefault();
    if (!api.planProposal || !currentInput.brief || editing || specified.length > 8 || materialBlocked) return;
    if (outlineDirty && !window.confirm("重新拟定会替换尚未保存的大纲，继续？")) return;
    if (!start("planning")) return;
    try {
      const id = await ensureConversation();
      const next = await api.planProposal(id, { ...currentInput, requested_titles: specified,
        base_revision: detail?.current_revision ?? 0, previous_token: outline?.outline_token ?? null });
      acceptOutline(next);
      rememberId(id);
    } catch (failure) { report(failure, "拟定大纲失败。"); }
    finally { settle(); }
  }

  async function saveOutline() {
    if (!outline || !api.saveOutline || !conversationId || !start("saving")) return;
    try {
      acceptOutline(await api.saveOutline(conversationId, { outline_token: outline.outline_token, sections: chapters }));
      setNotice("大纲已保存，可稍后确认。");
    } catch (failure) { report(failure, "大纲保存失败。"); }
    finally { settle(); }
  }

  async function generate() {
    if (!api.generateProposal || !outline || outlineChanged || !conversationId || !start("generating")) return;
    setStage("plan");
    setLive({});
    setWriting(null);
    const controller = new AbortController();
    pending.current = controller;
    try {
      const id = conversationId;
      const request = { outline_token: outline.outline_token, sections: chapters };
      const fingerprint = JSON.stringify(request);
      if (generation.current?.fingerprint !== fingerprint) generation.current = { fingerprint, key: createClientTurnId() };
      const result = await api.generateProposal(id, { ...request, client_turn_id: generation.current.key }, {
        signal: controller.signal,
        onStage(next) {
          if (next === "regenerate") setLive({});
          setWriting(null);
          setStage(next);
        },
        onDelta(section, text, reset) {
          setWriting(section);
          setLive(current => ({ ...current, [section]: (reset ? "" : current[section] ?? "") + text }));
        },
      });
      generation.current = null;
      setDetail(result);
      acceptOutline(null);
      if (result.draft && result.current_revision !== result.draft.revision) {
        setNotice(`生成稿已另存为第 ${result.draft.revision} 版，当前编辑稿保留在第 ${result.current_revision} 版。`);
      }
    } catch (failure) {
      if (!controller.signal.aborted) report(failure, "方案生成失败，请重试。");
    } finally {
      pending.current = null;
      setLive({});
      settle();
    }
  }

  async function saveEdits() {
    if (!api.saveProposal || !editing || !draft || !draftIsCurrent || !conversationId || !start("saving")) return;
    try {
      const saved = await api.saveProposal(conversationId, {
        title: editing.title.trim(), sections: editing.sections.map(section => ({ ...section, markdown: section.markdown.trim() })),
        base_revision: draft.revision,
      });
      setDetail(saved);
      setEditing(null);
      setNotice("已保存正文修改。");
    } catch (failure) {
      report(failure, "保存文稿失败，请重试。");
    } finally {
      settle();
    }
  }

  function onDrop(event: DragEvent<HTMLElement>) {
    if (!dragHasFiles(event.dataTransfer)) return;
    event.preventDefault();
    void uploadFiles(Array.from(event.dataTransfer.files));
  }

  const document = editing ?? draft;
  const headings = outline ? chapters.map((part, i) => [`s${i+1}`, part.title] as const)
    : (document?.sections ?? []).map(part => [part.section_id, part.heading || proposalSectionTitles[part.section_id] || part.section_id] as const);
  const validOutline = chapters.length >= 1 && chapters.length <= 8 && chapters.every(item => item.title.trim());
  const materialBlocked = materials.some(item => item.status !== "ready");

  return <section className="proposal-workbench workflow-workspace" aria-labelledby="proposal-workbench-title"
    onDragOver={event => { if (dragHasFiles(event.dataTransfer)) event.preventDefault(); }} onDrop={onDrop}>
    <WorkflowHistory api={api} module="proposal" conversationId={conversationId} disabled={busy !== null || editing !== null}
      onStartNew={startNew} onOpen={openDraft} onUnauthorized={onUnauthorized}>
      <h2 id="proposal-workbench-title">拟方案</h2>
    </WorkflowHistory>
    <div className="workflow-content"><div className="research-workbench proposal-workbench-body">
    <header className="workbench-heading">
      <div><h2>把合作想法，写成对接方案</h2><p>整理需求和材料，编辑方案草稿后导出 Word。</p></div>
      <button type="button" className="workbench-action" disabled={!draft || Boolean(outline) || Boolean(editing) || dirtyInputs || Boolean(busy)}
        onClick={() => { if (draft) downloadProposalDocx(draft); }}>导出 Word</button>
    </header>
    {error && <p className="workbench-error" role="alert">{error}</p>}
    {notice && <p className="workbench-status" role="status">{notice}</p>}
    <div className="proposal-studio-layout">
      <aside className="proposal-materials" aria-label="需求与材料">
        <h3>需求与材料</h3>
        <form onSubmit={prepare}>
          <fieldset disabled={Boolean(busy)}>
            {inputs.project_id && <div className="proposal-project">
              <span>已带入项目</span><strong>{projectLabel || inputs.project_id}</strong>
              <button type="button" onClick={() => setInputs(previous => ({ ...previous, project_id: null, project_revision: null }))}>移除</button>
            </div>}
            <label className="workbench-field">合作需求<textarea value={inputs.brief} rows={5} required maxLength={4000}
              onChange={event => setInputs(previous => ({ ...previous, brief: event.target.value }))} /></label>
            <label className="workbench-field">合作对象<input value={inputs.partner} maxLength={160} placeholder="待确认"
              onChange={event => setInputs(previous => ({ ...previous, partner: event.target.value }))} /></label>
            <label className="workbench-field">建议主责学院<input value={inputs.college} maxLength={160} placeholder="待确认"
              onChange={event => setInputs(previous => ({ ...previous, college: event.target.value }))} /></label>
            <label className="workbench-field">文稿要求<textarea value={inputs.writing_requirements} rows={3} maxLength={1600}
              onChange={event => setInputs(previous => ({ ...previous, writing_requirements: event.target.value }))}
              placeholder="使用场景、必含内容、篇幅要求" /></label>
            <label className="workbench-field">指定章节（可选，每行一章）<textarea value={titles} rows={3}
              onChange={event => setTitles(event.target.value)} placeholder="留空时根据需求拟大纲，最多 8 章" /></label>
            {specified.length > 8 && <p role="alert">最多 8 章，请合并或删减后再提交。</p>}
            <div className="proposal-material-upload">
              <strong>补充参考材料</strong><p>可拖入申请要求、合作协议或技术需求。</p>
              <label className="proposal-file-pick">选择文档
                <input type="file" multiple accept={attachmentAllowedExts.join(",")} onChange={event => {
                  const files = Array.from(event.currentTarget.files ?? []);
                  event.currentTarget.value = "";
                  void uploadFiles(files);
                }} /></label>
              <small>最多 {materialLimit} 份，每份 20 MB 内</small>
            </div>
            {materials.length > 0 && <ul className="proposal-material-list" aria-label="已上传材料">
              {materials.map(item => <li key={item.attachment_id}>
                <span title={item.filename}>{item.filename}</span>
                <small>{item.status === "ready" ? "已就绪" : item.status === "parsing" ? "解析中" : item.message || "解析失败"}</small>
                <button type="button" aria-label={`移除 ${item.filename}`}
                  onClick={() => setMaterials(previous => previous.filter(other => other.attachment_id !== item.attachment_id))}>×</button>
              </li>)}
            </ul>}
            {busy === "uploading" && <p role="status">正在上传材料…</p>}
            <button type="submit" className="workbench-action" disabled={!currentInput.brief || Boolean(editing) || materialBlocked || specified.length > 8}>
              {busy === "planning" ? "正在拟定…" : outline ? "重新拟定大纲" : "拟定大纲"}
            </button>
          </fieldset>
        </form>
      </aside>
      <div className="proposal-document">
        <div className="proposal-document-toolbar">
          {detail && detail.versions.length > 0 && conversationId ? <label>文稿版本
            <select value={draft?.revision} disabled={Boolean(busy) || Boolean(editing)} onChange={event => {
              void openDraft(conversationId, Number(event.target.value)).catch(failure => report(failure, "读取文稿版本失败。"));
            }}>
              {detail.versions.map(item => <option key={item.revision} value={item.revision}>
                第 {item.revision} 版{item.revision === detail.current_revision ? "（当前）" : ""}
              </option>)}
            </select></label> : <span>{busy === "generating" ? "正在整理材料与方案章节" : "待生成文稿"}</span>}
          {draft && (editing ? <div className="proposal-editor-actions">
            <button type="button" disabled={Boolean(busy)} onClick={() => setEditing(null)}>取消</button>
            <button type="button" disabled={Boolean(busy) || !editing.title.trim() || editing.sections.some(item => !item.markdown.trim())}
              onClick={() => void saveEdits()}>保存正文</button>
          </div> : <button type="button" disabled={Boolean(busy) || Boolean(outline) || !draftIsCurrent || dirtyInputs}
            onClick={() => setEditing({ title: draft.title, sections: draft.sections })}>编辑正文</button>)}
        </div>
        {dirtyInputs && <p className="workbench-status">需求或材料已变更，重新生成后可导出。</p>}
        {outline && busy !== "generating" && <fieldset className="proposal-paper proposal-outline-editor" disabled={Boolean(busy)}>
          <legend>确认写作大纲</legend>
          <p>共 {chapters.length} / 8 章。可修改标题和写作要点，确认后开始写正文。</p>
          {chapters.map((chapter, i) => <section key={i}>
            <label className="workbench-field">第 {i+1} 章标题<input value={chapter.title} maxLength={100}
              onChange={e => setChapters(chapters.map((c,j) => j === i ? {...c,title:e.target.value} : c))} /></label>
            <label className="workbench-field">写作要点<textarea value={chapter.point} maxLength={400}
              onChange={e => setChapters(chapters.map((c,j) => j === i ? {...c,point:e.target.value} : c))} /></label>
            <div>{[-1, 1].map(d => <button type="button" key={d} disabled={!chapters[i+d]} onClick={() => {
              const next = [...chapters]; [next[i], next[i+d]] = [next[i+d], next[i]]; setChapters(next);
            }}>{d < 0 ? "上移" : "下移"}</button>)}
            <button type="button" disabled={chapters.length === 1} onClick={() => setChapters(chapters.filter((_,j) => j !== i))}>删除本章</button></div>
          </section>)}
          <button type="button" disabled={chapters.length >= 8} onClick={() => setChapters([...chapters,{title:"",point:""}])}>添加章节</button>
          <button type="button" disabled={!validOutline || !outlineDirty || outlineChanged || Boolean(titles.trim())} onClick={() => void saveOutline()}>保存大纲</button>
          <button type="button" className="workbench-action" disabled={!validOutline || outlineChanged || Boolean(titles.trim()) || materialBlocked}
            onClick={() => void generate()}>确认大纲，生成正文</button>
          {(outlineChanged || titles.trim()) && <p role="status">需求或材料有变化，请重新拟定大纲。</p>}
        </fieldset>}
        {busy === "generating" ? <article className="proposal-paper proposal-live" aria-label="方案生成预览">
          <p className="proposal-stream-status" role="status">{stageLabels[stage] ?? "正在生成方案"}
            {writing && (stage === "generate" || stage === "regenerate" || stage === "revise") && " · " + headings.find(([id]) => id === writing)?.[1]}</p>
          {headings.map(([id, title], index) => {
            const body = live[id as ProposalSectionId];
            if (!body) return null;
            return <section key={id}><h4>{index + 1}. {title}</h4>
              <div className="proposal-stream-body" data-writing={writing === id && (stage === "generate" || stage === "regenerate" || stage === "revise")}>
                {body}
              </div></section>;
          })}
        </article> : document ? <article className="proposal-paper" aria-label="对接方案文稿">
          <p className="proposal-paper-label">合作对接方案 · 讨论稿</p>
          {editing ? <label className="workbench-field">方案标题<input value={editing.title} maxLength={160}
            onChange={event => setEditing(previous => previous && { ...previous, title: event.target.value })} /></label> : <h3>{document.title}</h3>}
          {document.sections.map((section, index) => <section key={section.section_id} id={`proposal-${section.section_id}`}>
            <h4>{index + 1}. {section.heading || proposalSectionTitles[section.section_id] || section.section_id}</h4>
            {editing ? <textarea aria-label={`${section.heading || proposalSectionTitles[section.section_id] || section.section_id}正文`} value={section.markdown} rows={5} maxLength={3500}
              onChange={event => setEditing(previous => previous && { ...previous, sections: previous.sections.map(item => (
                item.section_id === section.section_id ? { ...item, markdown: event.target.value } : item
              )) })} /> : <AnswerText text={section.markdown} />}
            {section.evidence_ids.length > 0 && <p className="proposal-refs">资料依据 {section.evidence_ids.map(id => <a key={id}
              href={`#proposal-evidence-${id}`} onClick={() => {
                const source = window.document.getElementById(`proposal-evidence-${id}`);
                if (source instanceof HTMLDetailsElement) source.open = true;
              }}>{id}</a>)}</p>}
          </section>)}
          {draft && draft.sources.length > 0 && <section className="proposal-sources"><h4>资料依据</h4>
            {draft.sources.map(source => <details key={source.evidence_id} id={`proposal-evidence-${source.evidence_id}`}>
              <summary>{source.evidence_id} · {source.title}</summary><p>{source.excerpt}</p>
              {source.url && <a href={source.url} target="_blank" rel="noreferrer">查看原文</a>}
            </details>)}
          </section>}
        </article> : outline ? null : <div className="proposal-empty workbench-empty">
          <strong>{inputs.project_id ? "项目已带入，待生成文稿" : "待生成方案草稿"}</strong>
          <p>核对左侧合作需求和参考材料，生成后可以继续编辑。</p>
        </div>}
      </div>
      <aside className="proposal-outline" aria-label="方案目录">
        <h3>方案目录</h3>
        {headings.map(([id, title], index) => <button type="button" key={id}
          aria-current={activeSection === id ? "location" : undefined} disabled={!draft || busy === "generating"}
          onClick={() => { setActiveSection(id); window.document.getElementById(`proposal-${id}`)?.scrollIntoView({ block: "start" }); }}>
          <span>{index + 1}</span>{title}</button>)}
      </aside>
    </div>
    </div></div>
  </section>;
}
