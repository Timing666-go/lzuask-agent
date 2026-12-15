import { useEffect, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import { ApiError } from "../../api/client";
import type { ApiClient, ConversationModule, ConversationSummary, ConversationTurn } from "../../api/types";
import { formatConversationTime } from "../../utils/conversations";
import "./workflow.css";

interface WorkflowHistoryProps {
  api: ApiClient;
  module: Exclude<ConversationModule, "ask">;
  conversationId: string | null;
  disabled: boolean;
  onUnauthorized: () => void;
  onStartNew: () => void;
  onOpen: (id: string) => Promise<void>;
  children: ReactNode;
}

export function WorkflowHistory({
  api, module, conversationId, disabled, onUnauthorized, onStartNew, onOpen, children,
}: WorkflowHistoryProps) {
  const [open, setOpen] = useState(false);
  const [items, setItems] = useState<ConversationSummary[]>([]);
  const [query, setQuery] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [editing, setEditing] = useState<string | null>(null);
  const toggleRef = useRef<HTMLButtonElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    if (!open) return;
    const toggle = toggleRef.current;
    closeRef.current?.focus();
    return () => {
      if (toggle?.isConnected) toggle.focus();
    };
  }, [open]);

  async function run(action: () => Promise<void>) {
    setError("");
    setPending(true);
    try {
      await action();
    } catch (failure) {
      if (failure instanceof ApiError && failure.status === 401) onUnauthorized();
      else setError(failure instanceof Error ? failure.message : "无法读取会话，请重试。");
    } finally {
      setPending(false);
    }
  }

  function close() {
    setOpen(false);
    setEditing(null);
  }

  function handlePanelKey(event: KeyboardEvent<HTMLElement>) {
    if (event.key === "Escape") {
      event.preventDefault();
      close();
      return;
    }
    if (event.key !== "Tab") return;
    const controls = event.currentTarget.querySelectorAll<HTMLElement>(
      "button:not(:disabled), input:not(:disabled), a[href]",
    );
    const first = controls[0];
    const last = controls[controls.length - 1];
    const boundary = event.shiftKey ? first : last;
    if (event.target === boundary) {
      event.preventDefault();
      (event.shiftKey ? last : first)?.focus();
    }
  }

  function newConversation() {
    onStartNew();
    close();
  }

  async function rename(id: string, title: string) {
    await api.renameConversation(id, title);
    setItems(previous => previous.map(item => item.conversation_id === id ? { ...item, title } : item));
    setEditing(null);
  }

  function remove(id: string) {
    if (!window.confirm("删除这段历史对话及其结果？")) return;
    void run(async () => {
      await api.deleteConversation(id);
      setItems(previous => previous.filter(item => item.conversation_id !== id));
      if (conversationId === id) onStartNew();
    });
  }

  const visible = items.filter(item => (item.title || "未命名会话").toLowerCase().includes(query.trim().toLowerCase()));
  return (
    <>
      <div className="workflow-toolbar">
        <div className="chat-toolbar-lead">
          <button ref={toggleRef} type="button" className="history-toggle" aria-label="历史对话" aria-expanded={open}
            disabled={disabled} onClick={() => {
              if (open) { close(); return; }
              setOpen(true);
              setQuery("");
              if (!pending) void run(async () => setItems(await api.listConversations(module)));
            }}>
            <span className="history-bars" aria-hidden="true" />
          </button>
          {children}
        </div>
        <button type="button" className="new-conversation" disabled={disabled || pending} onClick={newConversation}>＋ 新对话</button>
      </div>
      {open && <div className="history-layer">
        <button type="button" className="history-backdrop" aria-label="关闭历史对话" tabIndex={-1} onClick={close} />
        <aside className="history-panel" role="dialog" aria-modal="true" aria-label="历史对话"
          onKeyDown={handlePanelKey}>
          <header className="history-head">
            <span>历史对话</span>
            <button ref={closeRef} type="button" className="history-close" aria-label="关闭历史对话" onClick={close}>×</button>
          </header>
          <button type="button" className="history-new" disabled={disabled || pending} onClick={newConversation}>＋ 开启新对话</button>
          {items.length > 0 && <div className="history-search">
            <input type="search" aria-label="搜索历史对话" placeholder="搜索历史对话" value={query}
              onChange={event => setQuery(event.target.value)} />
          </div>}
          {error && <p className="history-error" role="alert">{error}</p>}
          {pending && <p className="history-empty" role="status">正在加载…</p>}
          {!pending && !error && !visible.length && <p className="history-empty">{query ? "没有匹配的对话。" : "暂无历史对话。"}</p>}
          <ul className="history-list">
            {visible.map(item => {
              const id = item.conversation_id;
              return <li key={id} className={`history-item${id === conversationId ? " active" : ""}`}>
                {editing === id ? (
                  <form className="workflow-rename" onSubmit={event => {
                    event.preventDefault();
                    const title = String(new FormData(event.currentTarget).get("title") ?? "").trim();
                    if (title) void run(() => rename(id, title));
                  }}>
                    <input name="title" defaultValue={item.title} aria-label="对话名称" maxLength={200} required />
                    <button type="submit" disabled={pending}>保存</button>
                    <button type="button" disabled={pending} onClick={() => setEditing(null)}>取消</button>
                  </form>
                ) : (
                  <>
                    <button type="button" className="history-open" disabled={disabled || pending}
                      onClick={() => void run(async () => { await onOpen(id); close(); })}>
                      <strong>{item.title || "未命名会话"}</strong>
                      <small>{item.turn_count} 条 · {formatConversationTime(item.updated_at)}</small>
                    </button>
                    <button type="button" className="history-rename-open" aria-label={`重命名 ${item.title || "未命名会话"}`}
                      disabled={disabled || pending} onClick={() => setEditing(id)}>✎</button>
                    <button type="button" className="history-delete" aria-label={`删除 ${item.title || "未命名会话"}`}
                      disabled={disabled || pending} onClick={() => remove(id)}>×</button>
                  </>
                )}
              </li>;
            })}
          </ul>
        </aside>
      </div>}
    </>
  );
}

export function WorkflowTurns({ turns, onSelect }: { turns: ConversationTurn[]; onSelect: (turn: ConversationTurn) => void }) {
  if (!turns.length) return null;
  return <details className="workflow-turns">
    <summary>本会话记录（{turns.length} 轮）</summary>
    <ol>
      {turns.map((turn, index) => <li key={turn.client_turn_id ?? turn.turn_id ?? index}>
        <button type="button" onClick={() => onSelect(turn)}>{turn.question}</button>
        {turn.error && <p>{turn.error}</p>}
        {turn.attachments.length > 0 && <p>{turn.attachments.map(item => item.filename).join("、")}</p>}
        {turn.image_urls.length > 0 && <div className="workflow-thumbnails">
          {turn.image_urls.map((url, imageIndex) => <img key={`${url}-${imageIndex}`} src={url}
            loading="lazy" alt={`第 ${index + 1} 轮图片 ${imageIndex + 1}`} />)}
        </div>}
      </li>)}
    </ol>
  </details>;
}
