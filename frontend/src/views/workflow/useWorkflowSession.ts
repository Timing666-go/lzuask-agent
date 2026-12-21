import { useEffect, useRef, useState, type DragEvent } from "react";
import { ApiError } from "../../api/client";
import type {
  ApiClient, Attachment, ChannelSearchRequest, ChannelSearchResult, ConversationTurn,
  TeamPlan, TeamRecommendRequest, UploadedImage, WorkflowRequestContext,
} from "../../api/types";
import {
  attachmentAllowedExts, attachmentMaxBytes, dragHasFiles, imageAllowedTypes, imageMaxBytes, imageMaxCount,
} from "../../utils/chatUploads";
import { createClientTurnId } from "../../utils/conversations";

export type WorkflowModule = "team" | "channel";

function requestKey(input: TeamRecommendRequest | ChannelSearchRequest, files: string[], images: string[]) {
  const fields = "purpose" in input
    ? [input.purpose, input.region]
    : [input.college || null, input.plan_count ?? 3, input.existing_capabilities ?? "",
       input.count, input.existing_teacher_ids ?? []];
  return JSON.stringify([input.requirement, fields, files, images]);
}

export function useWorkflowSession(api: ApiClient, module: WorkflowModule, onUnauthorized: () => void, busy: boolean) {
  const [conversationId, setConversationId] = useState<string | null>(null);
  const [turns, setTurns] = useState<ConversationTurn[]>([]);
  const [attachment, setAttachment] = useState<Attachment | null>(null);
  const [images, setImages] = useState<Pick<UploadedImage, "image_id" | "filename" | "url">[]>([]);
  const pending = useRef<{ fingerprint: string; key: string } | null>(null);
  const [mediaError, setMediaError] = useState("");
  const [uploading, setUploading] = useState(false);
  const [opening, setOpening] = useState(false);
  const [dragging, setDragging] = useState(false);
  const dragDepth = useRef(0);
  const transferActive = useRef(false);
  const creation = useRef<Promise<string> | null>(null);
  const version = useRef(0);
  useEffect(() => () => { version.current += 1; }, []);

  const attachmentId = attachment?.attachment_id;
  const parsing = attachment?.status === "parsing";
  useEffect(() => {
    if (!attachmentId || !parsing) return;
    const id = attachmentId;
    let stopped = false;
    let timer: number;
    let attempts = 0;

    async function poll() {
      try {
        const state = await api.getAttachment(id);
        if (stopped) return;
        setAttachment(state);
        if (state.status !== "parsing") return;
      } catch (error) {
        if (stopped) return;
        if (error instanceof ApiError && error.status === 401) {
          onUnauthorized();
          return;
        }
        if (error instanceof ApiError && error.status === 404) {
          setAttachment(null);
          setMediaError("文档已失效，请重新上传。");
          return;
        }
      }
      if (++attempts < 210) {
        timer = window.setTimeout(poll, 2000);
      } else {
        setAttachment(current => current && { ...current, status: "failed", ready: false, message: "解析等待超时。" });
      }
    }

    timer = window.setTimeout(poll, 2000);
    return () => {
      stopped = true;
      window.clearTimeout(timer);
    };
  }, [api, attachmentId, onUnauthorized, parsing]);

  function ensureConversation(): Promise<string> {
    if (conversationId) return Promise.resolve(conversationId);
    if (!creation.current) {
      const started = version.current;
      creation.current = api.createConversation("", module).then(item => {
        if (started !== version.current) throw new Error("会话已切换，请重新提交。");
        setConversationId(item.conversation_id);
        return item.conversation_id;
      }).finally(() => { creation.current = null; });
    }
    return creation.current;
  }

  async function openConversation(id: string) {
    const started = ++version.current;
    setOpening(true);
    try {
      const [detail, activeDocument] = await Promise.all([api.getConversation(id), api.getActiveAttachment(id)]);
      if (started !== version.current) return null;
      if (detail.module !== module) throw new Error("无法在此板块打开该会话。");
      setConversationId(id);
      setTurns(detail.turns);
      setAttachment(activeDocument);
      setImages([]);
      setMediaError("");
      return detail.turns[detail.turns.length - 1] ?? null;
    } finally {
      if (started === version.current) setOpening(false);
    }
  }

  function startNew() {
    pending.current = null;
    version.current += 1;
    setOpening(false);
    setConversationId(null);
    setTurns([]);
    setAttachment(null);
    setImages([]);
    setMediaError("");
  }

  function selectRetry(turn: ConversationTurn | null) {
    pending.current = null;
    if (!turn?.client_turn_id || !turn.workflow_input || turn.workflow_result ||
        !(turn.error || turn.answer?.status === "pending" || turn.answer?.status === "failed")) return;
    const restored = turn.image_urls.map((url, i) => ({
      image_id: url.split("/").pop()!, url, filename: "图片 " + (i + 1),
    }));
    setImages(restored);
    pending.current = {
      fingerprint: requestKey(turn.workflow_input, turn.attachments.map(a => a.attachment_id),
                              restored.map(item => item.image_id)),
      key: turn.client_turn_id,
    };
  }

  async function requestContext(input: TeamRecommendRequest | ChannelSearchRequest): Promise<WorkflowRequestContext> {
    const id = await ensureConversation();
    const files = attachment?.status === "ready" ? [attachment.attachment_id] : [];
    const imageIds = images.map(item => item.image_id);
    const fingerprint = requestKey(input, files, imageIds);
    if (pending.current?.fingerprint !== fingerprint) {
      pending.current = { fingerprint, key: createClientTurnId() };
    }
    return { conversation_id: id, client_turn_id: pending.current.key, attachment_ids: files, image_ids: imageIds };
  }

  function recordTurn(input: TeamRecommendRequest | ChannelSearchRequest, result: TeamPlan | ChannelSearchResult) {
    pending.current = null;
    setTurns(current => {
      const index = current.findIndex(turn => turn.client_turn_id === input.client_turn_id);
      const completed: ConversationTurn = {
        turn_id: current[index]?.turn_id,
        client_turn_id: input.client_turn_id,
        question: input.requirement,
        college: "college" in input ? input.college || "" : "",
        attachments: attachment?.status === "ready" ? [{
          attachment_id: attachment.attachment_id, filename: attachment.filename,
        }] : [],
        image_urls: images.map(item => item.url),
        workflow_input: input,
        workflow_result: result,
      };
      return index < 0 ? [...current, completed] : current.map((turn, i) => i === index ? completed : turn);
    });
    setImages([]);
  }

  async function addFiles(files: File[]) {
    if (!files.length || busy || opening || transferActive.current) return;
    const document = files.find(file => file.size > 0 && file.size <= attachmentMaxBytes
      && attachmentAllowedExts.some(ext => file.name.toLowerCase().endsWith(ext)));
    const pictures = files.filter(file => (
      file.size > 0 && file.size <= imageMaxBytes && (imageAllowedTypes.includes(file.type)
        || (!file.type && /\.(jpe?g|png|gif|webp)$/i.test(file.name)))
    )).slice(0, imageMaxCount - images.length);
    const skipped = files.length > pictures.length + Number(Boolean(document));
    const warnings = skipped ? ["有文件格式、大小或数量不符合要求。每次可带 1 份文档（20 MB 内）及最多 4 张图片（每张 5 MB 内）。"] : [];
    setMediaError(warnings.join(" "));
    if (!document && !pictures.length) return;

    transferActive.current = true;
    setUploading(true);
    const started = version.current;
    try {
      // 图片与文档走不同接口。文档需要先绑定会话，图片可以同时上传。
      const [newDocument, ...newPictures] = await Promise.allSettled([
        document ? ensureConversation().then(id => api.uploadAttachment(document, id)) : Promise.resolve(null),
        ...pictures.map(file => api.uploadImage(file)),
      ] as [Promise<Attachment | null>, ...Promise<UploadedImage>[]]);
      if (started !== version.current) return;
      if (newDocument.status === "fulfilled" && newDocument.value) setAttachment(newDocument.value);
      const uploaded = newPictures.flatMap(item => item.status === "fulfilled" ? [item.value] : []);
      setImages(current => [...current, ...uploaded]);
      for (const result of [newDocument, ...newPictures]) {
        if (result.status !== "rejected") continue;
        if (result.reason instanceof ApiError && result.reason.status === 401) { onUnauthorized(); return; }
        warnings.push(result.reason instanceof Error ? result.reason.message : "上传失败，请重试。");
      }
      setMediaError([...new Set(warnings)].join(" "));
    } finally {
      transferActive.current = false;
      if (started === version.current) setUploading(false);
    }
  }

  async function removeAttachment() {
    if (!conversationId || busy || transferActive.current) return;
    transferActive.current = true;
    setUploading(true);
    try {
      await api.deactivateAttachment(conversationId);
      setAttachment(null);
      setMediaError("");
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) onUnauthorized();
      else setMediaError(error instanceof Error ? error.message : "移除文档失败，请重试。");
    } finally {
      transferActive.current = false;
      setUploading(false);
    }
  }

  const dropHandlers = {
    onDragEnter(event: DragEvent<HTMLElement>) {
      if (dragHasFiles(event.dataTransfer)) {
        dragDepth.current += 1;
        setDragging(true);
      }
    },
    onDragOver(event: DragEvent<HTMLElement>) {
      if (dragHasFiles(event.dataTransfer)) {
        event.preventDefault();
        event.dataTransfer.dropEffect = busy || opening || uploading ? "none" : "copy";
      }
    },
    onDragLeave() {
      dragDepth.current = Math.max(0, dragDepth.current - 1);
      if (!dragDepth.current) setDragging(false);
    },
    onDrop(event: DragEvent<HTMLElement>) {
      if (!dragHasFiles(event.dataTransfer)) return;
      event.preventDefault();
      dragDepth.current = 0;
      setDragging(false);
      void addFiles(Array.from(event.dataTransfer.files));
    },
  };

  return {
    conversationId, turns, attachment, images, uploading, opening, dragging, mediaError, dropHandlers,
    blocked: uploading || opening || parsing || attachment?.status === "failed",
    startNew, openConversation, selectRetry, requestContext, recordTurn, addFiles, removeAttachment,
    removeImage: (id: string) => setImages(items => items.filter(item => item.image_id !== id)),
  };
}
