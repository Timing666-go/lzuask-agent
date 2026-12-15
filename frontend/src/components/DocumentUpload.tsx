import { useEffect, useRef, useState } from "react";
import { ApiError } from "../api/client";
import type { ApiClient, Attachment } from "../api/types";

export const documentExtensions = [".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx", ".txt", ".md"];

export function useDocumentUpload(api: ApiClient, onUnauthorized: () => void, conversation?: (name: string) => Promise<string>) {
  const [attachment, setAttachment] = useState<Attachment | null>(null);
  const [error, setError] = useState("");
  const [uploading, setUploading] = useState(false);
  const generation = useRef(0);
  const pending = uploading || attachment?.status === "parsing";

  useEffect(() => () => { generation.current++; }, [api]);

  useEffect(() => {
    if (attachment?.status !== "parsing") return;
    const id = attachment.attachment_id;
    let active = true;
    let timer = window.setTimeout(poll, 2000);
    async function poll() {
      try {
        const result = await api.getAttachment(id);
        if (!active) return;
        if (result.status !== "parsing") {
          setAttachment(result);
          return;
        }
      } catch (failure) {
        if (!active) return;
        if (failure instanceof ApiError) {
          if (failure.status === 401) return onUnauthorized();
          if (failure.status === 404) {
            setAttachment(null);
            setError("文档已失效，请重新上传。");
            return;
          }
        }
      }
      timer = window.setTimeout(poll, 2000);
    }
    return () => { active = false; window.clearTimeout(timer); };
  }, [api, attachment, onUnauthorized]);

  function clear() {
    generation.current++;
    setAttachment(null);
    setUploading(false);
    setError("");
  }

  async function upload(file: File, teacherDocument = false) {
    if (pending) return;
    if (!documentExtensions.some(ext => file.name.toLowerCase().endsWith(ext))) {
      setError("支持 PDF / Word / PPT / Excel / TXT / Markdown 格式的附件。");
      return;
    }
    if (file.size > 20 * 1024 * 1024) {
      setError("附件不能超过 20 MB。");
      return;
    }
    const current = ++generation.current;
    setError("");
    setUploading(true);
    try {
      const id = await conversation?.(file.name);
      if (generation.current !== current) return;
      const result = teacherDocument ? await api.uploadAttachment(file, id, true) : await api.uploadAttachment(file, id);
      if (generation.current === current) setAttachment(result);
    } catch (failure) {
      if (generation.current !== current) return;
      if (failure instanceof ApiError && failure.status === 401) onUnauthorized();
      else setError(failure instanceof Error ? failure.message : "文档上传失败，请重试。");
    } finally {
      if (generation.current === current) setUploading(false);
    }
  }

  const failed = attachment?.status === "failed";
  return { attachment, setAttachment, clear, upload, uploading, pending, failed, setError,
    feedback: error || (failed ? attachment.message || "附件处理失败" : "") };
}

export function DocumentPicker({ field, disabled }: { field: ReturnType<typeof useDocumentUpload>; disabled: boolean }) {
  const input = useRef<HTMLInputElement>(null);
  return <>
    <button type="button" className="composer-attach-btn" onClick={() => input.current?.click()}
      disabled={disabled || field.pending} title="上传文档附件" aria-label="上传附件">+</button>
    <input type="file" ref={input} accept={documentExtensions.join(",")} hidden onChange={event => {
      const file = event.target.files?.[0];
      event.target.value = "";
      if (file) void field.upload(file);
    }} />
    {field.uploading && <span role="status">上传中…</span>}
  </>;
}

export function DocumentChip({ file, onRemove, disabled }: { file: Attachment; onRemove: () => void; disabled?: boolean }) {
  const ext = file.filename.split(".").pop()?.toLowerCase() || "file";
  const tone = ({ docx: "doc", pptx: "ppt", xlsx: "xls", md: "txt" } as Record<string, string>)[ext] || ext;
  const status = file.status === "parsing" ? "解析中…" : file.status === "ready" ? "已就绪" : file.message || "附件处理失败";
  return <div className={`composer-file-pill status-${file.status}`}>
    <span className={`file-ext-badge tone-${tone}`} aria-hidden="true">{ext.toUpperCase()}</span>
    <span className="composer-file-name" title={file.filename}>{file.filename}</span>
    <span className={`composer-file-dot ${file.status}`} title={status} role="img" aria-label={status} />
    <button type="button" className="composer-pill-remove" disabled={disabled} onClick={onRemove}
      aria-label={`移除附件「${file.filename}」`}>×</button>
  </div>;
}
