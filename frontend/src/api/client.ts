import { createMockApiClient } from "./mock";
import type {
  Answer,
  ApiClient,
  ApiEnvelope,
  AskRequest,
  AskStreamHandlers,
  Attachment,
  TeacherNotes,
  TeacherDocumentItem,
  AuthMethods,
  ChannelSearchRequest,
  ChannelSearchResult,
  ConversationDetail,
  ConversationModule,
  ConversationSummary,
  ErrorEnvelope,
  ProjectCard,
  ProjectQuery,
  ProjectSearchResult,
  ProposalContent,
  ProposalStream,
  ProposalSectionId,
  ProposalDetail,
  PlanInput, PendingOutline, ConfirmOutline,
  Teacher,
  TeacherPage,
  TeacherQuery,
  TeamPlan,
  TeamProgress,
  TeamRecommendRequest,
  TeamStreamOptions,
  UploadedImage,
  User,
} from "./types";

const API_BASE = (import.meta.env.VITE_API_BASE_URL ?? "").replace(/\/$/, "");
const USE_MOCK =
  import.meta.env.VITE_USE_MOCK_API === "true" ||
  (import.meta.env.DEV && import.meta.env.MODE !== "test" && import.meta.env.VITE_USE_MOCK_API !== "false");

export class ApiError extends Error {
  constructor(
    message: string,
    public readonly status: number,
    public readonly code: string,
    public readonly requestId?: string,
    public readonly retryAfter?: number,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

function apiUrl(path: string): string {
  return `${API_BASE}${path}`;
}

function requestId(): string {
  const value = globalThis.crypto?.randomUUID?.() ?? `${Date.now()}_${Math.random()}`;
  return `web_${value}`;
}

/**
 * 空闲上限：超过这么久没收到**任何字节**（含 `: ping` 保活）就判定连接已死。
 *
 * 刻意不设"整体等待上限"：服务端总预算 75 秒，客户端若也设一个整体上限且更短，
 * 会先把连接掐断 —— 用户看到"超时"，而服务端其实还在生成。契约也是这么要求的：
 * 前端不设整体上限，只识别"长时间无数据"。
 *
 * 必须大于服务端 15 秒的 ping 间隔，否则长回答会被误判成断线。
 */
const ASK_IDLE_TIMEOUT_MS = 45_000;

interface SseFrame {
  event: string;
  data: string;
}

function parseFrame(raw: string): SseFrame | null {
  let event = "";
  const dataLines: string[] = [];
  for (const line of raw.split(/\r?\n/)) {
    if (!line || line.startsWith(":")) continue;
    if (line.startsWith("event:")) {
      event = line.slice("event:".length).trim();
    } else if (line.startsWith("data:")) {
      dataLines.push(line.slice("data:".length).replace(/^ /, ""));
    }
  }
  if (!event && dataLines.length === 0) return null;
  return { event: event || "message", data: dataLines.join("\n") };
}

function extractFrames(buffer: string): { frames: SseFrame[]; rest: string } {
  const frames: SseFrame[] = [];
  let rest = buffer;
  for (;;) {
    const lf = rest.indexOf("\n\n");
    const crlf = rest.indexOf("\r\n\r\n");
    let start = -1;
    let skip = 0;
    if (crlf !== -1 && (lf === -1 || crlf <= lf)) {
      start = crlf;
      skip = 4;
    } else if (lf !== -1) {
      start = lf;
      skip = 2;
    }
    if (start === -1) break;
    const frame = parseFrame(rest.slice(0, start));
    rest = rest.slice(start + skip);
    if (frame) frames.push(frame);
  }
  return { frames, rest };
}

function parseFrameData(frame: SseFrame): Record<string, unknown> | null {
  try {
    const value = JSON.parse(frame.data);
    return value && typeof value === "object" ? (value as Record<string, unknown>) : null;
  } catch {
    return null;
  }
}

function isTeamProgress(payload: Record<string, unknown>): payload is Record<string, unknown> & TeamProgress {
  switch (payload.kind) {
    case "planning":
    case "reviewing":
    case "drafting":
    case "validating":
    case "repairing":
      return true;
    case "planned":
      return Array.isArray(payload.roles) && payload.roles.every(role =>
        role && Number.isInteger(role.role_id) && typeof role.name === "string"
        && typeof role.task === "string" && typeof role.query === "string"
      );
    case "lookup_started":
    case "lookup_finished":
      return Number.isInteger(payload.role_id) && typeof payload.call_id === "string"
        && (payload.action === "search" || payload.action === "profile")
        && (payload.query === undefined || typeof payload.query === "string")
        && (payload.incomplete === undefined || typeof payload.incomplete === "boolean")
        && (payload.kind === "lookup_started"
          || (Number.isInteger(payload.candidates) && Number.isInteger(payload.with_evidence)));
    default:
      return false;
  }
}

async function* readSseFrames(body: ReadableStream<Uint8Array>, onBytes?: () => void): AsyncGenerator<SseFrame> {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) return;
      onBytes?.();
      buffer += decoder.decode(value, { stream: true });
      const extracted = extractFrames(buffer);
      buffer = extracted.rest;
      yield* extracted.frames;
    }
  } finally {
    reader.cancel().catch(() => undefined);
  }
}


function streamError(payload: Record<string, unknown>, fallbackMessage: string, fallbackRequestId?: string): ApiError {
  return new ApiError(
    typeof payload.message === "string" ? payload.message : fallbackMessage,
    typeof payload.status === "number" ? payload.status : 502,
    typeof payload.code === "string" ? payload.code : "UPSTREAM_ERROR",
    typeof payload.request_id === "string" ? payload.request_id : fallbackRequestId,
  );
}

class HttpApiClient implements ApiClient {
  private async request<T>(path: string, init: RequestInit = {}, timeoutMs = 15_000): Promise<T> {
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), timeoutMs);
    const hasBody = init.body !== undefined;

    try {
      const response = await fetch(apiUrl(path), {
        ...init,
        credentials: "include",
        signal: controller.signal,
        headers: {
          Accept: "application/json",
          "X-Request-ID": requestId(),
          ...(hasBody ? { "Content-Type": "application/json" } : {}),
          ...init.headers,
        },
      });

      if (response.status === 204) {
        return undefined as T;
      }

      const payload = (await response.json().catch(() => null)) as
        | ApiEnvelope<T>
        | ErrorEnvelope
        | null;

      if (!response.ok) {
        throw this.errorFrom(payload as ErrorEnvelope | null, response);
      }

      if (!payload || !("data" in payload)) {
        throw new ApiError("服务返回了无法识别的数据。", 502, "INVALID_RESPONSE");
      }
      return payload.data;
    } catch (error) {
      if (error instanceof ApiError) {
        throw error;
      }
      if (error instanceof DOMException && error.name === "AbortError") {
        throw new ApiError("请求超时，请稍后重试。", 0, "TIMEOUT");
      }
      throw new ApiError("无法连接服务，请检查网络后重试。", 0, "NETWORK_ERROR");
    } finally {
      window.clearTimeout(timeout);
    }
  }

  private errorFrom(payload: ErrorEnvelope | null, response: Response): ApiError {
    const retryAfter = Number(response.headers.get("Retry-After"));
    return new ApiError(
      payload?.error?.message ?? "服务暂时不可用，请稍后重试。",
      response.status,
      payload?.error?.code ?? "HTTP_ERROR",
      payload?.request_id,
      Number.isFinite(retryAfter) && retryAfter > 0 ? retryAfter : undefined,
    );
  }

  currentUser(): Promise<User> {
    return this.request<User>("/api/v1/auth/me");
  }

  authMethods(): Promise<AuthMethods> {
    return this.request<AuthMethods>("/api/v1/auth/methods");
  }

  login(username: string, password: string): Promise<User> {
    return this.request<User>("/api/v1/auth/login", {
      method: "POST",
      body: JSON.stringify({ username, password }),
    });
  }

  loginWithCAS(): void {
    window.location.assign(apiUrl("/api/v1/auth/login"));
  }

  changePassword(currentPassword: string, newPassword: string): Promise<void> {
    return this.request<void>("/api/v1/auth/password", {
      method: "PUT",
      body: JSON.stringify({ current_password: currentPassword, new_password: newPassword }),
    });
  }

  logout(): Promise<void> {
    return this.request<void>("/api/v1/auth/logout", { method: "POST" });
  }

  async listColleges(): Promise<string[]> {
    const data = await this.request<{ items: string[] }>("/api/v1/colleges");
    return data.items;
  }

  listTeachers(query: TeacherQuery): Promise<TeacherPage> {
    const params = new URLSearchParams({
      page: String(query.page),
      page_size: String(query.page_size),
    });
    if (query.q?.trim()) params.set("q", query.q.trim());
    if (query.college) params.set("college", query.college);
    return this.request<TeacherPage>(`/api/v1/teachers?${params}`);
  }

  getTeacher(teacherId: string): Promise<Teacher> {
    return this.request<Teacher>(`/api/v1/teachers/${encodeURIComponent(teacherId)}`);
  }

  teacherSource(attachmentId: string) {
    return this.request<{ sections: string[] }>(`/api/v1/attachments/${encodeURIComponent(attachmentId)}/teacher-source`);
  }

  teacherNotes(attachmentId: string, page: number): Promise<TeacherNotes> {
    return this.request<TeacherNotes>(
      `/api/v1/attachments/${encodeURIComponent(attachmentId)}/teacher-notes?page=${page}`,
      { method: "POST" }, 155_000,
    );
  }

  teacherHistory() {
    return this.request<{ items: TeacherDocumentItem[] }>("/api/v1/attachments/teacher-history");
  }

  savedTeacherNotes(id: string) {
    return this.request<Record<number, TeacherNotes>>(`/api/v1/attachments/teacher-history/${encodeURIComponent(id)}`);
  }

  removeTeacherHistory(id: string) {
    return this.request<void>(`/api/v1/attachments/teacher-history/${encodeURIComponent(id)}`, { method: "DELETE" });
  }

  /**
   * 上传附件。
   *
   * 与图片共用 uploadForm：两者的传输部分完全一样（multipart 单文件），
   * 差别只在路径和返回类型 —— 把它们各写一遍，将来改超时或加请求头必然漏一个。
   */
  async uploadAttachment(file: File, conversationId?: string, teacherDocument = false): Promise<Attachment> {
    return this.uploadForm<Attachment>("/api/v1/attachments", file, conversationId, teacherDocument);
  }

  /** 上传图片。返回即可用，不需要轮询 —— 图片不解析。 */
  async uploadImage(file: File): Promise<UploadedImage> {
    return this.uploadForm<UploadedImage>("/api/v1/images", file);
  }

  /**
   * 上传单个文件。
   *
   * 刻意不走 this.request：它会给带 body 的请求设 Content-Type: application/json，
   * 那会破坏 multipart 的 boundary，后端直接解析失败。超时也不复用它的 15 秒 ——
   * 上传本身很快（解析是后端异步做的），但不该被一个为 GET 设计的短超时卡住。
   */
  private async uploadForm<T>(path: string, file: File, conversationId?: string, teacherDocument = false): Promise<T> {
    const form = new FormData();
    if (teacherDocument) form.append("teacher_document", "true");
    form.append("file", file);
    if (conversationId) form.append("conversation_id", conversationId);

    const response = await fetch(apiUrl(path), {
      method: "POST",
      credentials: "include",
      headers: {
        Accept: "application/json",
        "X-Request-ID": requestId(),
      },
      body: form,
    });

    const payload = (await response.json().catch(() => null)) as
      | ApiEnvelope<T>
      | ErrorEnvelope
      | null;
    if (!response.ok) {
      throw this.errorFrom(payload as ErrorEnvelope | null, response);
    }
    if (!payload || !("data" in payload)) {
      throw new ApiError("服务返回了无法识别的数据。", 502, "INVALID_RESPONSE");
    }
    return payload.data;
  }

  getAttachment(attachmentId: string): Promise<Attachment> {
    return this.request<Attachment>(`/api/v1/attachments/${encodeURIComponent(attachmentId)}`);
  }

  async getActiveAttachment(conversationId: string): Promise<Attachment | null> {
    try {
      return await this.request<Attachment>(`/api/v1/conversations/${encodeURIComponent(conversationId)}/attachment`);
    } catch (error) {
      if (error instanceof ApiError && error.code === "ATTACHMENT_NOT_FOUND") return null;
      throw error;
    }
  }

  deactivateAttachment(conversationId: string): Promise<void> {
    return this.request<void>(`/api/v1/conversations/${encodeURIComponent(conversationId)}/attachment`, { method: "DELETE" });
  }

  listConversations(module: ConversationModule = "ask"): Promise<ConversationSummary[]> {
    const query = module === "ask" ? "" : `?module=${encodeURIComponent(module)}`;
    return this.request<ConversationSummary[]>(`/api/v1/conversations${query}`);
  }

  createConversation(title = "", module: ConversationModule = "ask"): Promise<ConversationSummary> {
    return this.request<ConversationSummary>("/api/v1/conversations", {
      method: "POST",
      body: JSON.stringify({ title, module }),
    });
  }

  getConversation(conversationId: string): Promise<ConversationDetail> {
    return this.request<ConversationDetail>(
      `/api/v1/conversations/${encodeURIComponent(conversationId)}`,
    );
  }

  renameConversation(conversationId: string, title: string): Promise<void> {
    return this.request<void>(`/api/v1/conversations/${encodeURIComponent(conversationId)}`, {
      method: "PATCH",
      body: JSON.stringify({ title }),
    });
  }

  deleteConversation(conversationId: string): Promise<void> {
    return this.request<void>(`/api/v1/conversations/${encodeURIComponent(conversationId)}`, {
      method: "DELETE",
    });
  }

  searchChannels(request: ChannelSearchRequest): Promise<ChannelSearchResult> {
    return this.request<ChannelSearchResult>("/api/v1/channel/search", {
      method: "POST",
      body: JSON.stringify(request),
    }, 80_000);
  }

  searchProjects(query: ProjectQuery, clientTurnId?: string): Promise<ProjectSearchResult> {
    if (clientTurnId) {
      return this.request("/api/v1/projects/search", {
        method: "POST", body: JSON.stringify({ q: query.q, kind: query.kind, saved_only: query.saved_only, client_turn_id: clientTurnId }),
      });
    }
    const params = new URLSearchParams({ q: query.q, saved_only: String(query.saved_only), offset: String(query.offset) });
    if (query.kind) params.set("kind", query.kind);
    return this.request(`/api/v1/projects?${params}`);
  }

  getProject(projectId: string): Promise<ProjectCard> {
    return this.request(`/api/v1/projects/${encodeURIComponent(projectId)}`);
  }

  setProjectBookmark(projectId: string, saved: boolean): Promise<void> {
    return this.request(`/api/v1/projects/${encodeURIComponent(projectId)}/bookmark`, { method: saved ? "PUT" : "DELETE" });
  }

  getProposal(conversationId: string, revision?: number): Promise<ProposalDetail> {
    const query = revision === undefined ? "" : `?revision=${encodeURIComponent(revision)}`;
    return this.request(`/api/v1/proposals/${encodeURIComponent(conversationId)}${query}`);
  }

  planProposal(id: string, body: PlanInput): Promise<PendingOutline> {
    return this.request(`/api/v1/proposals/${encodeURIComponent(id)}/outline`, { method: "POST", body: JSON.stringify(body) }, 90_000);
  }

  saveOutline(id: string, body: Pick<PendingOutline, "outline_token" | "sections">): Promise<PendingOutline> {
    return this.request(`/api/v1/proposals/${encodeURIComponent(id)}/outline`, { method: "PATCH", body: JSON.stringify(body) });
  }

  async generateProposal(conversationId: string, body: ConfirmOutline,
    stream?: ProposalStream): Promise<ProposalDetail> {
    const path = `/api/v1/proposals/${encodeURIComponent(conversationId)}/generate`;
    if (!stream) return this.request(path, { method: "POST", body: JSON.stringify(body) }, 120_000);
    const controller = new AbortController();
    const cancel = () => controller.abort();
    stream.signal.addEventListener("abort", cancel, { once: true });
    if (stream.signal.aborted) cancel();
    let timer = window.setTimeout(cancel, ASK_IDLE_TIMEOUT_MS);
    try {
      const response = await fetch(apiUrl(path), {
        method: "POST", credentials: "include", signal: controller.signal,
        headers: { Accept: "text/event-stream", "Content-Type": "application/json", "X-Request-ID": requestId() },
        body: JSON.stringify(body),
      });
      if (!response.ok) throw this.errorFrom(await response.json().catch(() => null), response);
      if (!response.headers.get("Content-Type")?.includes("text/event-stream")) {
        const envelope = await response.json() as ApiEnvelope<ProposalDetail>;
        if (envelope?.data?.draft) return envelope.data;
      } else if (response.body) {
        for await (const frame of readSseFrames(response.body, () => {
          window.clearTimeout(timer);
          timer = window.setTimeout(cancel, ASK_IDLE_TIMEOUT_MS);
        })) {
          const data = parseFrameData(frame);
          if (!data) continue;
          if (frame.event === "error") throw streamError(data, "方案生成失败，请重试。");
          if (frame.event === "progress" && typeof data.stage === "string") stream.onStage(data.stage);
          if (frame.event === "delta" && typeof data.section_id === "string" && typeof data.text === "string"
              && /^[A-Za-z][A-Za-z0-9_-]{0,47}$/.test(data.section_id)) {
            stream.onDelta(data.section_id as ProposalSectionId, data.text, data.reset === true);
          }
          if (frame.event === "done" && data.conversation_id === conversationId && data.draft
              && Array.isArray(data.versions)) return data as unknown as ProposalDetail;
        }
      }
      throw new ApiError("方案连接提前结束，请重试。", 502, "INVALID_RESPONSE");
    } catch (error) {
      if (error instanceof ApiError) throw error;
      throw new ApiError(controller.signal.aborted ? "等待方案超时或已取消。" : "方案连接中断，请重试。", 0, "NETWORK_ERROR");
    } finally {
      window.clearTimeout(timer);
      stream.signal.removeEventListener("abort", cancel);
    }
  }

  saveProposal(conversationId: string, body: ProposalContent & { base_revision: number }): Promise<ProposalDetail> {
    return this.request(`/api/v1/proposals/${encodeURIComponent(conversationId)}`, {
      method: "PATCH", body: JSON.stringify(body),
    });
  }

  recommendTeam(request: TeamRecommendRequest): Promise<TeamPlan> {
    return this.request<TeamPlan>("/api/v1/team/recommend", {
      method: "POST",
      body: JSON.stringify(request),
    }, 125_000);
  }

  // 在 SSE 模式下，progress 帧驱动进度展示，done 帧携带最终组队方案。
  async recommendTeamStream(request: TeamRecommendRequest, options: TeamStreamOptions): Promise<TeamPlan> {
    const controller = new AbortController();
    const abort = () => controller.abort();
    if (options.signal.aborted) abort();
    options.signal.addEventListener("abort", abort, { once: true });
    const timeout = window.setTimeout(abort, 125_000);
    try {
      const response = await fetch(apiUrl("/api/v1/team/recommend"), {
        method: "POST",
        credentials: "include",
        signal: controller.signal,
        headers: {
          Accept: "text/event-stream",
          "Content-Type": "application/json",
          "X-Request-ID": requestId(),
        },
        body: JSON.stringify(request),
      });
      if (!response.ok) {
        throw this.errorFrom(await response.json().catch(() => null), response);
      }
      if (!response.headers.get("Content-Type")?.includes("text/event-stream")) {
        const envelope = await response.json().catch(() => null) as ApiEnvelope<TeamPlan> | null;
        if (envelope?.data) return envelope.data;
        throw new ApiError("服务返回了无法识别的团队方案。", 502, "INVALID_RESPONSE");
      }
      if (!response.body) throw new ApiError("组队服务未返回进度。", 502, "INVALID_RESPONSE");

      for await (const frame of readSseFrames(response.body)) {
        const payload = parseFrameData(frame);
        if (!payload) continue;
        if (frame.event === "progress" && isTeamProgress(payload)) options.onProgress(payload);
        if (frame.event === "error") {
          throw streamError(payload, "组队服务暂时不可用。");
        }
        if (frame.event === "done") {
          const candidate = payload as Partial<TeamPlan>;
          if (
            (candidate.status === "ok" || candidate.status === "insufficient" || candidate.status === "clarify")
            && Array.isArray(candidate.roles) && Array.isArray(candidate.members) && Array.isArray(candidate.gaps)
          ) return candidate as TeamPlan;
          throw new ApiError("服务返回了无法识别的团队方案。", 502, "INVALID_RESPONSE");
        }
      }
      throw new ApiError("组队连接提前结束，请重试。", 502, "INVALID_RESPONSE");
    } catch (error) {
      if (error instanceof ApiError) throw error;
      if (controller.signal.aborted) {
        throw new ApiError("组队等待超时，请重试。", 0, "TIMEOUT");
      }
      throw new ApiError("无法连接组队服务，请检查网络后重试。", 0, "NETWORK_ERROR");
    } finally {
      options.signal.removeEventListener("abort", abort);
      window.clearTimeout(timeout);
    }
  }

  async ask(request: AskRequest, handlers?: AskStreamHandlers): Promise<Answer> {
    const controller = new AbortController();
    // 每次收到字节都重置：保活的 `: ping` 也算，所以只要服务端还在说话就不会被掐断。
    let idleTimer = window.setTimeout(() => controller.abort(), ASK_IDLE_TIMEOUT_MS);
    const keepAlive = () => {
      window.clearTimeout(idleTimer);
      idleTimer = window.setTimeout(() => controller.abort(), ASK_IDLE_TIMEOUT_MS);
    };

    try {
      const response = await fetch(apiUrl("/api/v1/ask"), {
        method: "POST",
        credentials: "include",
        signal: controller.signal,
        headers: {
          Accept: "text/event-stream",
          "Content-Type": "application/json",
          "X-Request-ID": requestId(),
        },
        body: JSON.stringify(request),
      });

      if (!response.ok) {
        const payload = (await response.json().catch(() => null)) as ErrorEnvelope | null;
        throw this.errorFrom(payload, response);
      }

      const contentType = response.headers.get("Content-Type") ?? "";
      if (!contentType.includes("text/event-stream")) {
        const payload = (await response.json().catch(() => null)) as ApiEnvelope<Answer> | null;
        if (payload && "data" in payload) return payload.data;
        throw new ApiError("服务返回了无法识别的数据。", 502, "INVALID_RESPONSE");
      }

      if (!response.body) {
        throw new ApiError("服务返回了无法识别的数据。", 502, "INVALID_RESPONSE");
      }

      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      let answer: Answer | null = null;
      let streamRequestId: string | undefined;
      let failure: ApiError | null = null;

      try {
        read: while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          // 先续期再解析：哪怕这一块只是 `: ping`，也说明连接活着。
          keepAlive();
          buffer += decoder.decode(value, { stream: true });
          const extracted = extractFrames(buffer);
          buffer = extracted.rest;
          for (const frame of extracted.frames) {
            const payload = parseFrameData(frame);
            if (!payload) continue;

            if (frame.event === "start") {
              if (typeof payload.request_id === "string") streamRequestId = payload.request_id;
              const route = payload.route === "general" || payload.route === "mixed" ? payload.route : "rag";
              const turnId = payload.turn_id;
              if (typeof turnId === "number" && Number.isSafeInteger(turnId) && turnId > 0) {
                handlers?.onStart?.(route, turnId);
              } else {
                handlers?.onStart?.(route);
              }
              continue;
            }

            // delta 只是生成中的临时片段，可能被后续 done 覆盖，
            // 所以这里只回调给调用方渲染，不参与最终结果的拼装。
            if (frame.event === "progress") {
              const stage = payload.stage;
              if (stage === "retrieving" || stage === "answering") handlers?.onProgress?.(stage);
              continue;
            }

            if (frame.event === "delta") {
              if (typeof payload.text === "string" && payload.text) handlers?.onDelta?.(payload.text);
              continue;
            }

            if (frame.event === "done") {
              const candidate = payload as Partial<Answer>;
              const route = candidate.route;
              if (
                (candidate.status === "answered" || candidate.status === "insufficient_evidence") &&
                (route === "general" || route === "rag" || route === "mixed") &&
                typeof candidate.answer === "string" &&
                Array.isArray(candidate.teacher_ids) &&
                Array.isArray(candidate.citations) &&
                (candidate.output_incomplete === undefined || typeof candidate.output_incomplete === "boolean")
              ) {
                answer = candidate as Answer;
              } else {
                failure = new ApiError("服务返回了无法识别的数据。", 502, "INVALID_RESPONSE", streamRequestId);
              }
              break read;
            }

            if (frame.event === "error") {
              failure = streamError(payload, "问答服务暂时不可用。", streamRequestId);
              break read;
            }
          }
        }
      } finally {
        reader.cancel().catch(() => undefined);
      }

      if (failure) {
        throw failure;
      }
      if (!answer) {
        throw new ApiError("问答服务提前结束了响应。", 502, "INVALID_RESPONSE");
      }
      return answer;
    } catch (error) {
      if (error instanceof ApiError) {
        throw error;
      }
      if (error instanceof DOMException && error.name === "AbortError") {
        // 这里是空闲超时，不是整体超时：措辞要说清"连接没动静"，别让用户以为是问题太难。
        throw new ApiError("连接长时间没有响应，请重试。", 0, "TIMEOUT");
      }
      throw new ApiError("无法连接服务，请检查网络后重试。", 0, "NETWORK_ERROR");
    } finally {
      window.clearTimeout(idleTimer);
    }
  }
}

export const apiClient: ApiClient = USE_MOCK ? createMockApiClient() : new HttpApiClient();
