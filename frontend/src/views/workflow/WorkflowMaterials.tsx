import { useRef } from "react";
import { attachmentAllowedExts, imageAllowedTypes } from "../../utils/chatUploads";
import type { useWorkflowSession } from "./useWorkflowSession";

type MaterialsSession = Pick<ReturnType<typeof useWorkflowSession>,
  "attachment" | "images" | "uploading" | "mediaError" | "addFiles" | "removeAttachment" | "removeImage">;

export function WorkflowMaterials({ session, disabled }: { session: MaterialsSession; disabled: boolean }) {
  const input = useRef<HTMLInputElement>(null);
  const { attachment, images, uploading, mediaError } = session;
  return <div className="workflow-materials">
    <div className="workflow-material-actions">
      <button type="button" disabled={disabled || uploading} onClick={() => input.current?.click()}>添加文档或图片</button>
      <span>可直接拖入页面</span>
    </div>
    <input ref={input} type="file" aria-label="上传文档或图片" hidden multiple
      accept={[...attachmentAllowedExts, ...imageAllowedTypes].join(",")} onChange={event => {
        const picked = Array.from(event.currentTarget.files ?? []);
        event.currentTarget.value = "";
        void session.addFiles(picked);
      }} />
    {uploading && <p role="status">正在上传或更新附件…</p>}
    {attachment && <div className="workflow-material-tag">
      <span title={attachment.filename}>{attachment.filename}</span>
      <small role={attachment.status === "failed" ? "alert" : "status"}>
        {attachment.status === "ready" ? "已就绪" : attachment.status === "parsing" ? "解析中" : (attachment.message || "解析失败")}
      </small>
      <button type="button" disabled={disabled || uploading} aria-label={`移除文档 ${attachment.filename}`}
        onClick={() => void session.removeAttachment()}>×</button>
    </div>}
    {images.length > 0 && <div className="workflow-thumbnails">
      {images.map(item => <div key={item.image_id} className="workflow-material-tag">
        <img src={item.url} alt={item.filename} />
        <button type="button" disabled={disabled || uploading} aria-label={`移除图片 ${item.filename}`}
          onClick={() => session.removeImage(item.image_id)}>×</button>
      </div>)}
    </div>}
    {mediaError && <p className="workflow-material-error" role="alert">{mediaError}</p>}
  </div>;
}

export function WorkflowDropOverlay() {
  return <div className="drop-overlay" aria-hidden="true">
    <p className="drop-overlay-title">松开即上传图片或文档</p>
    <p className="drop-overlay-hint">一份文档和最多四张图片</p>
  </div>;
}
