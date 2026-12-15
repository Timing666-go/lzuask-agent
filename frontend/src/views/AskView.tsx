import {
  ClipboardEvent,
  DragEvent,
  FormEvent,
  KeyboardEvent,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { ApiError } from "../api/client";
import { WORKBENCH_NAMES } from "../branding";
import { DocumentChip, DocumentPicker, documentExtensions, useDocumentUpload } from "../components/DocumentUpload";
import { AnswerText } from "../components/AnswerText";
import { AnswerLengthNotice } from "../components/AnswerLengthNotice";
import { dragHasFiles, imageAllowedTypes, imageMaxBytes, imageMaxCount } from "../utils/chatUploads";
import { createClientTurnId, formatConversationTime } from "../utils/conversations";
import type {
  Answer,
  AnswerRoute,
  ApiClient,
  AttachmentRef,
  Citation,
  ConversationSummary,
  ConversationTurn as StoredTurn,
  UploadedImage,
} from "../api/types";

interface AskViewProps {
  api: ApiClient;
  colleges: string[];
  active: boolean;
  onUnauthorized: () => void;
  /** 会话是否已开始：外层据此把顶部横幅收起（"弹"出整屏聊天窗口）。 */
  onConversationChange?: (active: boolean) => void;
  /** 当前用户 id：会话历史按用户隔离，换人时列表要重拉。 */
  userId: string;
}

/**
 * 界面里的一轮问答。
 *
 * 与接口返回的 ConversationTurn 是**两个类型**，不是同一个：
 * 本地这一份多一个 `partial`（流式中的临时文本，只在内存里），
 * 而接口那一份的 `answer.status` 取值域更宽（多了 failed / pending）。
 * 两者之间靠 toLocalTurn 转换 —— 转换的职责正是把后两个状态
 * 折叠成本地的 `error`，让下面的渲染逻辑只面对两种答案。
 */
interface ConversationTurn {
  turnId?: number;
  clientTurnId?: string;
  question: string;
  college: string;
  /** 流式过程中的临时文本；收到 done 后由 answer 整体取代。 */
  partial?: string;
  progress?: "retrieving" | "answering";
  answer?: Answer;
  error?: string;
  /**
   * 这一轮贴的图，值是可直接给 img src 用的地址。
   *
   * 与 `partial` 不同，它不是临时的：提交那一刻就挂上去（本地有 url），
   * 之后从服务端读历史时也带着同一批地址。
   */
  imageUrls?: string[];
  /**
   * 这一轮带的文档附件快照（id + 文件名）。
   *
   * 与 imageUrls 同一类：提交那一刻挂上去，之后从服务端读历史时也带着。
   * 服务端没给（老数据、或这一轮没带附件）时是空数组或 undefined，
   * 两种情况都不该渲染 —— 所以渲染处判的是 length。
   */
  attachments?: AttachmentRef[];
}

/**
 * 把接口返回的一轮转成界面用的那一轮。
 *
 * 关键在 status 的收敛：
 * - `pending` —— 已经问出去、结果没回来。**不该出现在已结束的会话里**
 *   （正常路径下它只存活一次生成的时间，只有服务端进程在生成途中被杀才会残留）。
 *   当成"没完成"处理，而不是渲染一个空回答 —— 后者看起来像模型答了个寂寞。
 * - `failed` —— 有 error 文案就是它；没有也给一句兜底，别让用户看到一行空白。
 * - 其余（answered / insufficient_evidence）才是真正的答案。
 */
function toLocalTurn(turn: StoredTurn): ConversationTurn {
  // 图与附件要在每一条 return 上都带上 —— 失败轮与进行中的轮同样有，
  // 用户该看到"我贴的是哪张图、带了哪份文档"，哪怕那一轮没答成。
  const base = {
    turnId: turn.turn_id,
    clientTurnId: turn.client_turn_id,
    question: turn.question,
    college: turn.college,
    imageUrls: turn.image_urls,
    attachments: turn.attachments,
  };
  const answer = turn.answer;
  const missing = turn.error || "这一轮没有完成（服务端未返回结果）。";
  if (!answer) return { ...base, error: missing };

  // 把 status 取出来单独收窄，而不是直接判 `answer.status`。
  // StoredAnswer 的 status 是"继承 Omit 之后又重声明"的，直接判属性时
  // TypeScript 收窄不到那个联合的子集，赋值给 Answer 会报类型不兼容。
  // 对局部变量收窄是最可靠的形式。
  const { status } = answer;
  if (status === "pending" || status === "failed") {
    return { ...base, error: missing };
  }
  // route 在这里一定是非空的：落库的 route 由服务端在发 done 之前填好，
  // 空串只可能出现在刚说的那两种状态上。类型上表达不了这层关联，只能断言。
  return { ...base, answer: { ...answer, status, route: answer.route as AnswerRoute } };
}

/**
 * 从取图地址里取出图片 id。
 *
 * 只在"重试"这一条路上用得到：服务端给的是地址（渲染要用），而重试要把
 * 这一轮原来的图重新发一遍，而 /ask 收的是 id。
 *
 * 依赖服务端给出的地址形如 `/api/v1/images/{id}` —— 那是它统一的拼法
 * （见后端 httpapi 的 imagePathPrefix）。取最后一段而不是做正则，
 * 是为了将来前缀里多一段路径时这里不用跟着改。
 */
function imageIdFromUrl(url: string): string {
  return url.split("/").filter(Boolean).pop() ?? "";
}

const examples = [
  "有哪些老师研究机器学习？",
  "谁的研究方向涉及知识图谱？",
  "生态与气候变化方向有哪些教师？",
];

/**
 * 从剪贴板里挑出图片文件。
 *
 * `items` 与 `files` 两条路都查，因为各浏览器给的字段不一样：截图粘贴时
 * `files` 通常有值，但它并非所有来源都填 —— `items` 里 `kind === "file"`
 * 的那几条是更可靠的一路。
 *
 * 只认声明了 `image/*` 的条目；`type` 为空的照收。前端拿不到字节，
 * 在这里凭空类型或扩展名猜会误杀，而真正的判据在服务端（它按字节内容判）。
 */
function imageFilesFromClipboard(data: DataTransfer | null): File[] {
  if (!data) return [];
  const fromItems: File[] = [];
  for (const item of Array.from(data.items ?? [])) {
    if (item.kind !== "file") continue;
    const file = item.getAsFile();
    if (file && (!file.type || file.type.startsWith("image/"))) fromItems.push(file);
  }
  if (fromItems.length > 0) return fromItems;
  return Array.from(data.files ?? []).filter((file) => !file.type || file.type.startsWith("image/"));
}

/**
 * 提问长度上限，必须与服务端 httpapi 的 maxQuestionRunes 一致。
 * 超过 9 成时把计数器标黄，而不是等到顶格才提示。
 */
const maxQuestionLength = 500;
const questionWarningLength = Math.floor(maxQuestionLength * 0.9);

/**
 * 会话标题长度上限，必须与服务端 conversation.TitleMaxRunes 一致。
 * 服务端会自动把超长标题截断，这里再卡一道只是为了别让用户白输。
 */
const titleMaxLength = 16;

/**
 * 时间格式化。无效或缺失的时间返回空串，由调用方决定要不要渲染这一行。
 *
 * 这里必须容错，不能让它抛错：`Intl.DateTimeFormat.format` 收到 Invalid Date 会抛
 * RangeError，而渲染期抛错会卸载整棵树 —— 界面直接白屏。附件引用就没有采集时间
 * （"采集于"对上传的文档本来也不成立），实测会把整个问答界面崩掉。
 */
function formatDate(value: string): string {
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return "";
  return new Intl.DateTimeFormat("zh-CN", { year: "numeric", month: "short", day: "numeric" }).format(parsed);
}

/**
 * 把异常翻成给人看的一句话。
 *
 * fallback 只在"不是 API 错误"时用（网络断了、代码 bug 之类）。
 * 会话操作要传自己的文案 —— 在重命名失败时看到"提问失败"会让人以为点错了地方。
 */
function errorMessage(error: unknown, fallback = "提问失败，请稍后重试。"): string {
  if (!(error instanceof ApiError)) return fallback;
  const wait = error.retryAfter ? ` 请在 ${error.retryAfter} 秒后重试。` : "";
  const trace = error.requestId ? `（请求编号：${error.requestId}）` : "";
  return `${error.message}${wait}${trace}`;
}

function groupTeacherSources(citations: Citation[]): Citation[] {
  const cards: Citation[] = [];
  const seenTeachers = new Set<string>();
  for (const citation of citations) {
    // 同名、同一官网页面也可能属于不同学院；只有教师 ID 相同才能合并。
    if (citation.teacher_id && seenTeachers.has(citation.teacher_id)) continue;
    cards.push(citation);
    if (citation.teacher_id) seenTeachers.add(citation.teacher_id);
  }
  return cards;
}

function publicSourceExcerpt(excerpt: string): string {
  // 教师编号是内部关联字段，历史回答中的来源摘要也不向用户展示它。
  return excerpt
    .replace(/(?:^|\s)(?:[-*]\s*)?教师编号\s*[：:]\s*[A-Za-z0-9_-]+(?=\s|$)/g, " ")
    .replace(/(^|\s)#{1,6}\s*/g, "$1")
    .replace(/\s+/g, " ")
    .trim();
}


/**
 * 来源卡片。
 *
 * 教师引用能跳回公开主页，附件引用没有可跳转的地址 —— 后者必须渲染成非链接，
 * 否则 `href=""` 会让点击把当前页面整个刷掉。同理，"采集于 X" 只在确实有采集
 * 时间时才显示（附件是刚上传的文档，没有采集时间这个概念）。
 */
/**
 * 一轮问答里的缩略图。
 *
 * 用 <a> 包住而不是纯 <img>：点一下能在新标签打开原图 ——
 * 截图里的字往往要放大才看得清，而为此做一个灯箱组件不值得
 * （多一份键盘焦点管理、多一套遮罩样式）。
 */
function TurnImage({ url, index }: { url: string; index: number }) {
  const [broken, setBroken] = useState(false);

  // 图没了（被清理、或换了账号）时给一行说明，而不是让浏览器画一个破图标：
  // 破图标看起来像"页面坏了"，而这里其实是"那张图不在了"。
  if (broken) {
    return (
      <span className="turn-image broken" role="img" aria-label={`第 ${index + 1} 张图片已不可用`}>
        图片已失效
      </span>
    );
  }
  return (
    <a className="turn-image" href={url} target="_blank" rel="noreferrer">
      {/* lazy：历史长的时候不要把几十张图一起拉下来。
          onError 是必须的 —— 图片的失效是**静默**的（清理任务不通知前端），
          没有它就只剩浏览器默认的破图标。 */}
      <img src={url} alt={`第 ${index + 1} 张附图`} loading="lazy" onError={() => setBroken(true)} />
    </a>
  );
}

function CitationCard({ citation, turnIndex }: { citation: Citation; turnIndex: number }) {
  const id = `citation-${turnIndex}-${citation.citation_id}`;
  const fetched = formatDate(citation.fetched_at);
  const excerpt = publicSourceExcerpt(citation.excerpt);
  const body = (
    <>
      <span className="source-body">
        <strong>{citation.title}</strong>
        {excerpt && <span>{excerpt}</span>}
        {fetched && <small>采集于 {fetched}</small>}
      </span>
    </>
  );

  if (!citation.source_url) {
    // tabIndex=-1 是为了让上面"跳转到来源"的滚动定位仍能聚焦到这里。
    return <div className="source-card static" id={id} tabIndex={-1}>{body}</div>;
  }
  return (
    <a className="source-card" id={id} href={citation.source_url} target="_blank" rel="noreferrer">
      {body}
      <span aria-hidden="true" className="source-arrow">查看来源</span>
    </a>
  );
}

export function AskView({ api, colleges, active, onUnauthorized, onConversationChange, userId }: AskViewProps) {
  const [question, setQuestion] = useState("");
  const [college, setCollege] = useState("");
  const [turns, setTurns] = useState<ConversationTurn[]>([]);
  const [pendingTurn, setPendingTurn] = useState<number | null>(null);
  const [awayFromBottom, setAwayFromBottom] = useState(false);
  /**
   * 这一轮要带的图。
   *
   * 与附件不同，它不是单个槽位而是数组：一次最多 4 张，用户贴图常常是
   * "主页截图 + 那张表"一起给。顺序有意义，提交时按这个顺序发给服务端。
   */
  const [images, setImages] = useState<UploadedImage[]>([]);
  const [imageError, setImageError] = useState("");
  const [imageUploading, setImageUploading] = useState(false);
  /**
   * 是否有文件正被拖在整个聊天区上方。
   *
   * 配套的 dragDepth 是**计数器而不是布尔值**：dragenter / dragleave 会在
   * 每个子元素上进进出出（鼠标划过一张图、一个段落都算一次），
   * 布尔值会被最后一次 leave 立刻清掉，覆盖层于是闪一下就没了。
   * 计数器的语义是"鼠标还在容器内部的层数 > 0"。
   */
  const [dragging, setDragging] = useState(false);
  const dragDepth = useRef(0);

  // 侧边栏的历史对话，真源在服务端 —— 本地不再存一份。
  const [history, setHistory] = useState<ConversationSummary[]>([]);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [historyError, setHistoryError] = useState("");
  const [historyQuery, setHistoryQuery] = useState("");
  /** 正在行内重命名的会话 id。null 表示没有。 */
  const [renamingId, setRenamingId] = useState<string | null>(null);
  /**
   * 与 renamingId 同步的"当前编辑目标"，用来防重复提交。
   *
   * 需要它是因为提交有两个入口（回车触发 form submit、点别处触发 blur），
   * 而 renamingId 是渲染时捕获的，两次提交落在同一轮渲染里就都读到同一个值、
   * 拦截不住。ref 是即时的，能真正保证只发一次 PATCH。
   */
  const renamingRef = useRef<string | null>(null);
  /** 正在从服务端拉取正文的会话 id —— 切换时会短暂有值，用来给那一行加个等待态。 */
  const [openingId, setOpeningId] = useState<string | null>(null);
  /**
   * 当前会话的服务端 id。null 表示"这一段还没在服务端落过库"。
   *
   * 懒创建：点「新对话」不建会话，首次提问或上传文档时才建。
   */
  const [conversationId, setConversationId] = useState<string | null>(null);

  const inputRef = useRef<HTMLTextAreaElement>(null);
  const messagesRef = useRef<HTMLDivElement>(null);
  const followLatest = useRef(true);
  const scrollPosition = useRef(0);
  const requestPending = useRef(false);
  const loading = pendingTurn !== null;

  // 会话一旦开始（或点了"新对话"清空），通知外层收起/展开顶部横幅。
  useEffect(() => {
    onConversationChange?.(turns.length > 0);
  }, [turns.length, onConversationChange]);

  /**
   * 重拉侧边栏列表。
   *
   * 每次打开侧边栏都重拉，不做"脏标记 + 增量"那一套：后端就是本地 SQLite，
   * 这个请求是毫秒级的，而增量同步要维护的"本地改动何时算已同步"是 bug 温床。
   * 宁可多一次请求，也不要一个和真相不一致的列表。
   */
  const refreshHistory = useCallback(async () => {
    setHistoryLoading(true);
    try {
      const items = await api.listConversations();
      // 文档上传会先创建会话；即使尚未提问，也必须能从历史重新打开。
      setHistory(items);
      setHistoryError("");
    } catch (caught) {
      if (caught instanceof ApiError && caught.status === 401) {
        onUnauthorized();
        return;
      }
      setHistoryError("历史对话加载失败，请重试。");
    } finally {
      setHistoryLoading(false);
    }
  }, [api, onUnauthorized]);

  // 打开侧边栏时才拉列表：不开就一个请求都不发。
  useEffect(() => {
    if (!historyOpen) return;
    void refreshHistory();
  }, [historyOpen, refreshHistory]);

  // 换用户时清干净并重拉（同一页面内换账号不会发生，但保持幂等）。
  useEffect(() => {
    setHistory([]);
    setHistoryQuery("");
    setConversationId(null);
    setTurns([]);
  }, [userId]);

  /**
   * 关掉侧边栏就放弃在编辑的重命名。
   *
   * 不这么做的话，下次打开时那一行会直接是编辑态并 autoFocus，
   * 而用户随手点一下别处就会触发 blur 提交 —— 把一个他早就忘了的改动写回去。
   */
  useEffect(() => {
    if (historyOpen) return;
    renamingRef.current = null;
    setRenamingId(null);
  }, [historyOpen]);

  /**
   * 懒创建：拿到这一段对话的服务端 id，没有就建一个。
   *
   * 失败时抛出去，由 submit 的 catch 统一收成"这一轮失败"——
   * 用户看到的是自己那个问题下面一条错误行，而不是一个问题凭空消失。
   */
  const ensureConversation = useCallback(async (title = ""): Promise<string> => {
    if (conversationId) return conversationId;
    // 首次提问由服务端补标题；仅上传文档时用文件名标明这个会话。
    const created = await api.createConversation(title);
    setConversationId(created.conversation_id);
    return created.conversation_id;
  }, [api, conversationId]);

  const documentUpload = useDocumentUpload(api, onUnauthorized, ensureConversation);
  const { attachment, pending: attachmentPending, failed: attachmentFailed, feedback: attachmentFeedback,
    clear: clearAttachment, setError: setAttachmentError } = documentUpload;

  function scrollToLatest() {
    const messages = messagesRef.current;
    if (!messages) return;
    messages.scrollTop = messages.scrollHeight;
    scrollPosition.current = messages.scrollTop;
    followLatest.current = true;
    setAwayFromBottom(false);
  }

  function handleScroll() {
    const messages = messagesRef.current;
    if (!messages || !active) return;
    scrollPosition.current = messages.scrollTop;
    followLatest.current = messages.scrollHeight - messages.scrollTop - messages.clientHeight < 80;
    setAwayFromBottom(!followLatest.current);
  }

  useLayoutEffect(() => {
    if (!active || !inputRef.current) return;
    const input = inputRef.current;
    input.style.height = "auto";
    input.style.height = `${Math.min(input.scrollHeight, 168)}px`;
    if (followLatest.current) scrollToLatest();
  }, [question, active]);

  useLayoutEffect(() => {
    if (!active) return;
    if (followLatest.current) {
      scrollToLatest();
    } else if (messagesRef.current) {
      messagesRef.current.scrollTop = scrollPosition.current;
    }
  }, [turns, active]);

  async function submit(value = question, retryIndex?: number) {
    const normalized = value.trim();
    if (!normalized || normalized.length > maxQuestionLength || requestPending.current) return;
    const turnIndex = retryIndex ?? turns.length;
    const original = retryIndex === undefined ? undefined : turns[retryIndex];
    if (!original && (retryIndex !== undefined || attachmentPending || attachmentFailed)) return;
    const clientTurnId = original ? original.clientTurnId : createClientTurnId();
    const followingTurnId = original && !original.turnId && clientTurnId
      ? turns.slice(turnIndex + 1).find((turn) => turn.clientTurnId && (turn.turnId || turn.answer))?.clientTurnId
      : undefined;
    const requestCollege = original?.college ?? college;
    const requestImageIds = original
      ? (original.imageUrls ?? []).map(imageIdFromUrl).filter(Boolean)
      : images.map((item) => item.image_id);
    const requestAttachments: AttachmentRef[] = original
      ? original.attachments ?? []
      : attachment?.status === "ready"
        ? [{ attachment_id: attachment.attachment_id, filename: attachment.filename }] : [];

    requestPending.current = true;
    if (retryIndex === undefined) {
      setQuestion("");
      // 发送瞬间立刻把输入区内的图片与附件胶囊清空（它们已展示在上方刚发出的消息气泡里），
      // 不再悬浮在输入框上方；后端仍会自动记住该会话的已上传文档供后续追问。
      clearImages();
      if (requestAttachments.length > 0) {
        clearAttachment();
      }
      followLatest.current = true;
      setTurns((current) => [...current, {
        clientTurnId,
        question: normalized,
        college: requestCollege,
        imageUrls: images.map((item) => item.url),
        attachments: requestAttachments,
      }]);
    } else {
      setTurns((current) => current.map((turn, index) => (
        index === retryIndex ? { ...turn, answer: undefined, error: undefined, partial: undefined, progress: undefined } : turn
      )));
    }
    setPendingTurn(turnIndex);

    const patchTurn = (patch: Partial<ConversationTurn>) => {
      setTurns((current) => current.map((turn, index) => (
        index === turnIndex ? { ...turn, ...patch } : turn
      )));
    };

    try {
      // 先确保会话已创建，服务端据此读取历史和写回目标轮次。
      const target = await ensureConversation();
      const identity = original?.turnId !== undefined
        ? { turn_id: original.turnId }
        : clientTurnId ? { client_turn_id: clientTurnId } : { turn_index: retryIndex };

      const result = await api.ask(
        {
          question: normalized,
          // 带上 id 之后，上文一律以服务端库里那份为准，请求体里的 history 会被整个丢掉。
          // 所以这里也不再送 history —— 送了也是白送，而"能靠请求体影响上文"本身就是个入口。
          conversation_id: target,
          ...identity,
          ...(followingTurnId ? { before_client_turn_id: followingTurnId } : {}),
          ...(requestCollege ? { filters: { college: requestCollege } } : {}),
          // 只带已就绪的文档；解析中或失败时发送按钮禁用。
          ...(requestAttachments.length > 0
            ? { attachment_ids: requestAttachments.map((item) => item.attachment_id) }
            : {}),
          ...(requestImageIds.length > 0 ? { image_ids: requestImageIds } : {}),
        },
        {
          onStart: (_route, turnId) => {
            if (turnId !== undefined) patchTurn({ turnId });
          },
          onProgress: (progress) => patchTurn({ progress }),
          onDelta: (text) => setTurns((current) => current.map((turn, index) => (
            index === turnIndex ? { ...turn, partial: (turn.partial ?? "") + text } : turn
          ))),
        },
      );
      // done 里的 answer 才是权威版本，整体替换流式期间的临时文本
      patchTurn({ answer: result, partial: undefined, ...(result.turn_id ? { turnId: result.turn_id } : {}) });
    } catch (caught) {
      if (caught instanceof ApiError && caught.status === 401) {
        onUnauthorized();
        return;
      }
      // 图片可能已过期（被清理或换了账号）。与附件同理：必须把本地这份也清掉，
      // 否则"重新尝试"会带着同一个失效的 id 再失败一遍。
      if (caught instanceof ApiError && caught.code === "IMAGE_NOT_FOUND") {
        patchTurn({
          error: "图片已失效（可能已被清理），请重新上传后再提问。",
          partial: undefined,
        });
        return;
      }
      // 文档可能被另一个页面删除；同步清掉本地过期状态。
      if (caught instanceof ApiError && caught.code === "ATTACHMENT_NOT_FOUND") {
        if (!original && attachment) {
          if (conversationId) await api.deactivateAttachment(conversationId).catch(() => undefined);
          clearAttachment();
        }
        patchTurn({
          error: "附件已失效，请重新上传后再提问。",
          partial: undefined,
        });
        return;
      }
      // 失败时丢弃未写完的临时文本，避免留下半句
      patchTurn({ error: errorMessage(caught), partial: undefined });
    } finally {
      requestPending.current = false;
      setPendingTurn(null);
    }
  }

  function handleSubmit(event: FormEvent) {
    event.preventDefault();
    void submit();
  }

  async function removeAttachment() {
    if (conversationId) {
      try {
        await api.deactivateAttachment(conversationId);
      } catch (error) {
        setAttachmentError(errorMessage(error, "移除文档失败，请重试。"));
        return;
      }
    }
    clearAttachment();
  }

  /**
   * 把一批文件收进图片槽位。
   *
   * 三个入口共用这一段：点「图片」按钮、粘贴、拖拽。校验规则**只能有一份** ——
   * 抄成三份的话，迟早出现"从文件对话框选能过、拖进来被拒"这种自相矛盾的行为，
   * 而用户只会得出"这功能坏了"。
   *
   * 支持一次给多张：结果都是往后追加，直到顶到 imageMaxCount。
   * 超出或不合格的**当场说清**，而不是静默丢掉。
   */
  async function uploadImages(picked: File[]) {
    if (picked.length === 0) return;

    setImageError("");
    const room = imageMaxCount - images.length;
    if (room <= 0) {
      setImageError(`一次最多 ${imageMaxCount} 张图片，请先移除一张。`);
      return;
    }
    const accepted = picked.slice(0, room);
    if (accepted.length < picked.length) {
      setImageError(`一次最多 ${imageMaxCount} 张图片，超出的没有加上。`);
    }

    // 本地先筛一遍格式与大小，省掉把 20MB 的文件传完才被拒的白等。
    // 但真正的判据在服务端 —— 它是按字节内容判的，这里只看 File.type。
    const valid = accepted.filter((file) => {
      if (file.type && !imageAllowedTypes.includes(file.type)) return false;
      // size 为 0 的多半是"被拖进来的文件夹"（浏览器会塞一个空条目），也可能是空文件。
      // 传上去也会被服务端按字节拒掉，不如当场拦下，省一次白等。
      if (file.size === 0) return false;
      return file.size <= imageMaxBytes;
    });
    if (valid.length < accepted.length) {
      setImageError("有文件不是支持的图片，或超过了 5 MB，已跳过。");
    }
    if (valid.length === 0) return;

    setImageUploading(true);
    try {
      // 逐张上传并保持选择顺序：并发上传回来的顺序不保证，
      // 而顺序在提交时是有意义的（用户按他贴的顺序问"第一张/第二张"）。
      const uploaded: UploadedImage[] = [];
      for (const file of valid) {
        uploaded.push(await api.uploadImage(file));
      }
      setImages((current) => [...current, ...uploaded].slice(0, imageMaxCount));
    } catch (error) {
      // 部分成功就保留成功的那几张：整批丢掉会让用户看不出是哪张出了问题。
      setImageError(errorMessage(error, "图片上传失败，请重试。"));
    } finally {
      setImageUploading(false);
    }
  }

  /**
   * 粘贴。截图之后直接 Ctrl+V 是最短的一条路。
   *
   * 挂在 textarea 上而不是 document 上：焦点在输入框里才粘，才不会误伤
   * 侧边栏那个重命名的输入框（在那儿粘一张图，用户的本意显然不是上传）。
   *
   * 只在真有图的时候才拦截默认行为。没有图就完全不干预 —— 那是普通文字粘贴，
   * 拦下来会让用户打不了字。
   *
   * 剪贴板里字和图都有时（从 Word 或网页复制），**只要图**：随文字一起进来的
   * 那坨带格式的 HTML 对提问毫无用处，塞进输入框还得用户自己清。
   */
  function handlePaste(event: ClipboardEvent<HTMLTextAreaElement>) {
    const files = imageFilesFromClipboard(event.clipboardData);
    if (files.length === 0) return;
    event.preventDefault();
    void uploadImages(files);
  }

  function handleDragEnter(event: DragEvent<HTMLElement>) {
    if (!dragHasFiles(event.dataTransfer)) return;
    dragDepth.current += 1;
    setDragging(true);
  }

  function handleDragOver(event: DragEvent<HTMLElement>) {
    if (!dragHasFiles(event.dataTransfer)) return;
    // 🔴 这一句是**防事故**的，不是为了显示效果。
    //
    // 不拦截的话，浏览器的默认行为是"用这张图替换整个页面"：
    // 对话记录、输入框里打了一半的问题，松手那一刻全没，而且**没有撤销**。
    // 注意必须在 dragover 上拦 —— 只在 drop 里拦已经太晚了。
    event.preventDefault();
    event.dataTransfer.dropEffect = "copy";
  }

  function handleDragLeave() {
    // 只在真的处于拖拽态时才递减：拖一段文字经过也会触发 leave，
    // 那种情况没计过数，减下去会把计数搞乱、让覆盖层提前消失。
    if (!dragging) return;
    dragDepth.current = Math.max(0, dragDepth.current - 1);
    if (dragDepth.current === 0) setDragging(false);
  }

  function handleDrop(event: DragEvent<HTMLElement>) {
    if (!dragHasFiles(event.dataTransfer)) return;
    // drop 也要拦一次：dragover 拦过就够浏览器不打开这张图，但显式拦下更稳，
    // 而且能挡住"拖进输入框时浏览器往 textarea 里插路径"这类附带行为。
    event.preventDefault();
    dragDepth.current = 0;
    setDragging(false);

    const files = Array.from(event.dataTransfer.files ?? []);
    if (files.length === 0) {
      setImageError("没有读到文件。请从本地拖入图片或文档，或直接截图后粘贴。");
      return;
    }
    // 支持同时拖拽图片与文档，自动分流上传
    const docFile = files.find((f) =>
      documentExtensions.some((ext) => f.name.toLowerCase().endsWith(ext)),
    );
    const imgFiles = files.filter((f) => f !== docFile);
    if (docFile) {
      void documentUpload.upload(docFile);
    }
    if (imgFiles.length > 0) {
      void uploadImages(imgFiles);
    }
  }

  function removeImage(imageId: string) {
    setImages((current) => current.filter((item) => item.image_id !== imageId));
    setImageError("");
  }

  function clearImages() {
    setImages([]);
    setImageError("");
  }

  function handleKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.nativeEvent.isComposing) return;
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      void submit();
    }
  }

  function chooseExample(value: string) {
    setQuestion(value);
    inputRef.current?.focus();
  }

  /** 清空当前这一段：点「新对话」、或删掉的正好是当前这段时用。 */
  function resetConversation() {
    setConversationId(null);
    setTurns([]);
    setQuestion("");
    setCollege("");
    setPendingTurn(null);
    // 附件是会话级的：开新会话不该继续带着上一份文档。
    clearAttachment();
    clearImages();
    followLatest.current = true;
    setAwayFromBottom(false);
  }

  function startNewConversation() {
    if (requestPending.current) return;
    // 只清本地，**不**在服务端建会话 —— 懒创建，首次提问时才建。
    resetConversation();
    setHistoryOpen(false);
    inputRef.current?.focus();
  }

  /** 从侧边栏切到某段历史对话：正文从服务端拉，本地只留一份渲染用的副本。 */
  async function openConversation(id: string) {
    if (requestPending.current) return;
    if (id === conversationId) {
      setHistoryOpen(false);
      return;
    }

    setOpeningId(id);
    try {
      const detail = await api.getConversation(id);
      const activeDocument = await api.getActiveAttachment(id);
      setConversationId(detail.conversation_id);
      setTurns(detail.turns.map(toLocalTurn));
      setQuestion("");
      setCollege("");
      setPendingTurn(null);
      clearAttachment();
      // 仅当历史会话里有尚未解析完的附件时才放回输入区显示进度，已发送过的不再悬浮占位
      if (activeDocument?.status === "parsing") {
        documentUpload.setAttachment(activeDocument);
      }
      clearImages();
      followLatest.current = true;
      setAwayFromBottom(false);
      setHistoryError("");
      // 关侧边栏放在**成功之后**：失败时得让用户看到那句错误，
      // 不然就是"点了历史、抽屉消失、什么都没发生"，他只会以为界面坏了。
      setHistoryOpen(false);
    } catch (caught) {
      if (caught instanceof ApiError && caught.status === 401) {
        onUnauthorized();
        return;
      }
      // 404 = 这段对话已经不在了（多半是别处删的）。本地列表是过期的，
      // 重拉一遍把它清掉 —— 比留一行"点进去就报错"的条目强。
      //
      // ⚠️ 必须先 await 刷新、再写这句提示。顺序反了的话，刷新成功时
      // refreshHistory 内部的 setHistoryError("") 会把刚写上来的话擦掉，
      // 界面上就真的成了"点了历史、什么都没发生"。
      if (caught instanceof ApiError && caught.status === 404) {
        await refreshHistory();
        setHistoryError("这段对话已不存在，列表已更新。");
        return;
      }
      setHistoryError(errorMessage(caught, "打开对话失败，请稍后重试。"));
    } finally {
      setOpeningId(null);
    }
  }

  async function deleteConversation(id: string) {
    try {
      await api.deleteConversation(id);
    } catch (caught) {
      if (caught instanceof ApiError && caught.status === 401) {
        onUnauthorized();
        return;
      }
      // 404 说明它已经没了（别处删的），本地跟着移掉就行，不该拦着用户。
      if (!(caught instanceof ApiError && caught.status === 404)) {
        setHistoryError(errorMessage(caught, "删除对话失败，请稍后重试。"));
        return;
      }
    }
    setHistory((prev) => prev.filter((item) => item.conversation_id !== id));
    // 删掉的正好是当前这段，就退回一个空白会话。
    if (id === conversationId) resetConversation();
  }

  /** 开始行内重命名。 */
  function beginRename(id: string) {
    renamingRef.current = id;
    setRenamingId(id);
  }

  /**
   * 提交重命名。
   *
   * 空标题或没改动就直接返回：空标题服务端会拒（400），而"点开又原样关掉"
   * 是最常见的操作 —— 不该为它发一个注定失败的请求，更不该因此弹一条错误。
   */
  async function commitRename(id: string, title: string) {
    // 回车和失焦都会走到这里，只有第一个算数（第二个可能是同一个动作的连带效应）。
    if (renamingRef.current !== id) return;
    renamingRef.current = null;
    setRenamingId(null);

    const trimmed = title.trim();
    const current = history.find((item) => item.conversation_id === id);
    if (!trimmed || trimmed === current?.title) return;

    try {
      await api.renameConversation(id, trimmed);
      setHistory((prev) => prev.map((item) => (
        item.conversation_id === id ? { ...item, title: trimmed } : item
      )));
      setHistoryError("");
    } catch (caught) {
      if (caught instanceof ApiError && caught.status === 401) {
        onUnauthorized();
        return;
      }
      if (caught instanceof ApiError && caught.status === 404) {
        setHistoryError("这段对话已不存在，列表已更新。");
        void refreshHistory();
        return;
      }
      setHistoryError(errorMessage(caught, "重命名失败，请稍后重试。"));
    }
  }

  // 搜索是纯本地的：列表本来就在手里（最多几十条），为过滤再发一次请求
  // 只会让输入框卡一下 —— 而"搜索"这个动作要的就是即时反馈。
  const visibleHistory = useMemo(() => {
    const keyword = historyQuery.trim().toLocaleLowerCase();
    if (!keyword) return history;
    return history.filter((item) => item.title.toLocaleLowerCase().includes(keyword));
  }, [history, historyQuery]);

  const hasConversation = turns.length > 0 || loading;

  return (
    <section
      className="ask-view"
      aria-labelledby="ask-title"
      onDragEnter={handleDragEnter}
      onDragOver={handleDragOver}
      onDragLeave={handleDragLeave}
      onDrop={handleDrop}
    >
      <header className="chat-toolbar">
        <div className="chat-toolbar-lead">
          <button
            type="button"
            className="history-toggle"
            aria-label="历史对话"
            aria-expanded={historyOpen}
            onClick={() => setHistoryOpen((value) => !value)}
          >
            <span className="history-bars" aria-hidden="true" />
          </button>
          <h1 id="ask-title">{WORKBENCH_NAMES.ask}</h1>
        </div>
        <button className="new-conversation" type="button" disabled={loading} onClick={startNewConversation}>
          <span aria-hidden="true">＋</span> 新对话
        </button>
      </header>

      {historyOpen && (
        <div className="history-layer">
          <button
            className="history-backdrop"
            type="button"
            aria-label="关闭历史对话"
            onClick={() => setHistoryOpen(false)}
          />
          <aside className="history-panel" role="dialog" aria-modal="true" aria-label="历史对话">
            <header className="history-head">
              <span>历史对话</span>
              <button type="button" className="history-close" aria-label="关闭历史对话" onClick={() => setHistoryOpen(false)}>×</button>
            </header>
            <button type="button" className="history-new" onClick={startNewConversation}>
              <span aria-hidden="true">＋</span> 开启新对话
            </button>
            {/* 一条都没有时不画搜索框：搜一个空列表只会让人以为界面坏了。 */}
            {history.length > 0 && (
              <div className="history-search">
                <input
                  type="search"
                  value={historyQuery}
                  onChange={(event) => setHistoryQuery(event.target.value)}
                  placeholder="搜索历史对话"
                  aria-label="搜索历史对话"
                />
              </div>
            )}
            {historyError && <p className="history-error" role="alert">{historyError}</p>}
            {historyLoading && history.length === 0 ? (
              <p className="history-empty">正在加载…</p>
            ) : visibleHistory.length === 0 ? (
              <p className="history-empty">
                {history.length === 0 ? "还没有历史对话。提问后会自动保存在这里。" : "没有匹配的对话。"}
              </p>
            ) : (
              <ul className="history-list">
                {visibleHistory.map((item) => (
                  <li
                    key={item.conversation_id}
                    className={item.conversation_id === conversationId ? "history-item active" : "history-item"}
                  >
                    {renamingId === item.conversation_id ? (
                      <form
                        className="history-rename"
                        onSubmit={(event) => {
                          event.preventDefault();
                          const value = new FormData(event.currentTarget).get("title");
                          void commitRename(item.conversation_id, typeof value === "string" ? value : "");
                        }}
                      >
                        <input
                          name="title"
                          defaultValue={item.title}
                          maxLength={titleMaxLength}
                          aria-label={`重命名对话「${item.title}」`}
                          autoFocus
                          onKeyDown={(event) => {
                            if (event.key === "Escape") {
                              renamingRef.current = null;
                              setRenamingId(null);
                            }
                          }}
                          onBlur={(event) => void commitRename(item.conversation_id, event.currentTarget.value)}
                        />
                      </form>
                    ) : (
                      <>
                        <button
                          type="button"
                          className="history-open"
                          aria-label={`打开对话「${item.title}」`}
                          onClick={() => void openConversation(item.conversation_id)}
                        >
                          <strong>{item.title || "（无标题）"}</strong>
                          <small>
                            {openingId === item.conversation_id
                              ? "正在打开…"
                              : `${item.turn_count} 条 · ${formatConversationTime(item.updated_at)}`}
                          </small>
                        </button>
                        <button
                          type="button"
                          className="history-rename-open"
                          aria-label={`重命名对话「${item.title}」`}
                          onClick={() => beginRename(item.conversation_id)}
                        >✎</button>
                        <button
                          type="button"
                          className="history-delete"
                          aria-label={`删除对话「${item.title}」`}
                          onClick={() => void deleteConversation(item.conversation_id)}
                        >×</button>
                      </>
                    )}
                  </li>
                ))}
              </ul>
            )}
          </aside>
        </div>
      )}

      <div className="chat-messages" ref={messagesRef} onScroll={handleScroll} role="region" aria-label="对话消息" tabIndex={0}>
        <div className={hasConversation ? "conversation active" : "conversation"} aria-live="polite" aria-relevant="additions text">
          {!hasConversation && (
            <section className="empty-ask" aria-labelledby="examples-heading">
              <div className="empty-intro">
                <span className="welcome-mark" aria-hidden="true">问</span>
                <h2 id="examples-heading">从一个问题，发现研究的方向</h2>
                <p>了解教师、探索研究方向，从这里开始。</p>
              </div>
              <div className="example-list" aria-label="示例问题">
                {examples.map((example) => (
                  <button type="button" onClick={() => chooseExample(example)} key={example}>
                    <span>{example}</span>
                    <span aria-hidden="true">↗</span>
                  </button>
                ))}
              </div>
            </section>
          )}

          {turns.map((turn, turnIndex) => {
            // 参考来源只收教师库资料：附件引用即使混进来也过滤掉，不渲染成"参考来源"卡片。
            //
            // 新数据用 source_type 显式区分；老会话历史没有这个字段，退一步用 teacher_id
            // 是否为空判断（教师库资料必有 teacher_id，附件引用必然没有）—— 这是结构信号，
            // 不是拿标题或文件名去猜。
            const sources = (turn.answer?.citations ?? []).filter(
              (citation) => citation.source_type !== "attachment" && Boolean(citation.source_type || citation.teacher_id),
            );
            const groupedSources = groupTeacherSources(sources);
            return (
            <section className="conversation-turn" key={`${turn.question}-${turnIndex}`}>
              <article className="question-block">
                <h2 className="sr-only">你的问题</h2>
                <p>{turn.question}</p>
                {/* 图挂在问题下面，不挂在答案里：它是**用户给的输入**，
                    与答案的来源卡片不是一类东西。失败轮也要显示 ——
                    用户该看到"我贴的是哪张图、这一轮没成"。 */}
                {turn.imageUrls && turn.imageUrls.length > 0 && (
                  <div className="turn-images">
                    {turn.imageUrls.map((url, imageIndex) => (
                      <TurnImage url={url} index={imageIndex} key={url} />
                    ))}
                  </div>
                )}
                {/* 附件与图同一位置、同一道理：它是**用户给的输入**，
                    不是答案的来源。和图片一起放在问题下方，一起右对齐 ——
                    它们都属于"用户说的那一侧"。
                    失败轮同样渲染：用户该看到"我当时传的是哪份文档"。 */}
                {turn.attachments && turn.attachments.length > 0 && (
                  <ul className="turn-attachments" aria-label="本条消息携带的附件">
                    {turn.attachments.map((item) => (
                      <li className="turn-attachment" key={item.attachment_id}>
                        <span className="turn-attachment-mark" aria-hidden="true" />
                        {/* filename 理论上一定有值（服务端会跳过查不到的），
                            但真为空时也得给点东西看，不能渲染一个空条目。 */}
                        <span className="turn-attachment-name" title={item.filename}>
                          {item.filename || "附件"}
                        </span>
                      </li>
                    ))}
                  </ul>
                )}
              </article>

              {turnIndex === pendingTurn && !turn.partial && (
                <div className="answer-loading" role="status">
                  <span className="loading-indicator" aria-hidden="true" />
                  <div>
                    <strong>思考中</strong>
                    <p>{turn.progress === "retrieving" ? "正在查证教师资料"
                      : turn.progress === "answering" ? "正在组织回答" : "正在处理提问"}</p>
                  </div>
                </div>
              )}

              {/* 流式过程中按累计文本渲染 Markdown，内部引用编号不展示。
                  aria-live 关掉，免得流式更新被读屏反复朗读；done 之后由下方的答案块整体朗读。 */}
              {turn.partial && !turn.answer && (
                <article className="answer-block streaming" aria-live="off">
                  <header>
                    <span className="answer-kicker">{WORKBENCH_NAMES.ask}</span>
                    <span>正在生成…</span>
                  </header>
                  <AnswerText text={turn.partial} isStreaming />
                </article>
              )}

              {turn.error && (
                <div className="answer-error" role="alert">
                  <strong>这次没有完成检索</strong>
                  <p>{turn.error}</p>
                  <button type="button" disabled={loading} onClick={() => void submit(turn.question, turnIndex)}>重新尝试</button>
                </div>
              )}

              {turn.answer && (
                <article className={turn.answer.status === "answered" ? "answer-block" : "answer-block insufficient"}>
                  <header>
                    <span className="answer-kicker">
                      {turn.answer.status === "answered" ? WORKBENCH_NAMES.ask : "证据不足"}
                    </span>
                    {/* 没有引用来源时连"来源 0 条"也不显示 —— 那只是一行无信息量的噪音，
                        真正的信号是下面整个"参考来源"区块的缺席。 */}
                    {groupedSources.length > 0 && (
                      <span>来源 {groupedSources.length} 条</span>
                    )}
                  </header>
                  <AnswerText text={turn.answer.answer} />
                  {turn.answer.output_incomplete && !turn.error && (
                    <AnswerLengthNotice
                      incomplete={turn.answer.output_incomplete}
                      hasError={Boolean(turn.error)}
                    />
                  )}
                  {groupedSources.length > 0 && (
                    <section className="sources" aria-labelledby={`sources-heading-${turnIndex}`}>
                      <h3 id={`sources-heading-${turnIndex}`}>参考来源</h3>
                      {groupedSources.map((citation) => (
                        <CitationCard citation={citation} turnIndex={turnIndex} key={citation.citation_id} />
                      ))}
                    </section>
                  )}
                </article>
              )}
            </section>
            );
          })}
        </div>
      </div>

      <footer className="chat-composer">
        {awayFromBottom && hasConversation && (
          <button className="latest-message" type="button" onClick={scrollToLatest}>↓ 回到最新</button>
        )}
        {attachmentFeedback && <p className="attachment-error" role="alert">{attachmentFeedback}</p>}
        {imageError && <p className="attachment-error" role="alert">{imageError}</p>}
        <form className="search-form" onSubmit={handleSubmit}>
          {(images.length > 0 || attachment) && (
            <div className="composer-context-tray" aria-label="待发送的附件与图片">
              {attachment && <DocumentChip file={attachment} onRemove={removeAttachment} />}
              {images.map((item, index) => (
                <div className="composer-image-pill" key={item.image_id}>
                  <img src={item.url} alt={item.filename || `第 ${index + 1} 张图片`} />
                  <button
                    type="button"
                    className="composer-image-remove"
                    onClick={() => removeImage(item.image_id)}
                    aria-label={`移除图片「${item.filename || `第 ${index + 1} 张`}」`}
                  >
                    ×
                  </button>
                </div>
              ))}
            </div>
          )}
          <textarea
            ref={inputRef}
            value={question}
            onChange={(event) => setQuestion(event.target.value)}
            onKeyDown={handleKeyDown}
            onPaste={handlePaste}
            maxLength={maxQuestionLength}
            placeholder="输入研究方向、科研问题或教师姓名，可粘贴/拖入图片与文档…"
            aria-label="问题"
            rows={2}
          />
          <div className="search-actions">
            <div className="composer-tools-left">
              <DocumentPicker field={documentUpload} disabled={loading} />
              <div className="search-scope">
                <label className="sr-only" htmlFor="college-filter">学院范围</label>
                <select id="college-filter" value={college} onChange={(event) => setCollege(event.target.value)}>
                  <option value="">全部学院</option>
                  {colleges.map((item) => <option value={item} key={item}>{item}</option>)}
                </select>
              </div>
            </div>
            <div className="composer-tools-right">
              <span className={question.length > questionWarningLength ? "character-count warning" : "character-count"}>
                {question.length} / {maxQuestionLength}
              </span>
              <button
                className="search-submit"
                type="submit"
                disabled={!question.trim() || loading || attachmentPending || attachmentFailed || imageUploading}
                aria-label={
                  attachmentPending ? "附件解析中" : attachmentFailed ? "附件处理失败，请移除或重新上传" : imageUploading ? "图片上传中" : "发送问题"
                }
              >
                {loading ? <span className="loading-indicator" aria-hidden="true" /> : <span aria-hidden="true">↑</span>}
              </button>
            </div>
          </div>
        </form>
        <div className="composer-caption">
          <span>回答供参考，请以教师公开主页为准</span>
          <span className="keyboard-hint">Enter 发送 · Shift + Enter 换行 · 支持粘贴/拖入图片与文档</span>
        </div>
      </footer>

      {dragging && (
        <div className="drop-overlay" aria-hidden="true">
          <p className="drop-overlay-title">松开即上传图片或文档</p>
          <p className="drop-overlay-hint">支持图片（最多 {imageMaxCount} 张）及 PDF / Word / PPT / Excel / TXT</p>
        </div>
      )}
    </section>
  );
}
