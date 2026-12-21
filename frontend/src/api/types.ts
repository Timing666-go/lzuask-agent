export interface ApiEnvelope<T> {
  request_id: string;
  data: T;
}

export interface ErrorEnvelope {
  request_id: string;
  error: {
    code: string;
    message: string;
  };
}

export interface User {
  user_id: string;
  display_name: string;
  /** 为 true 表示用的还是管理员发的初始密码，界面应提示尽快改掉。 */
  must_change_password?: boolean;
  role?: "user" | "admin";
}

/** 本部署启用了哪些登录入口。未登录页面据此决定画表单还是"统一身份认证"按钮。 */
export interface AuthMethods {
  password: boolean;
  cas: boolean;
}

export interface Teacher {
  teacher_id: string;
  name: string;
  college: string;
  title: string | null;
  email: string | null;
  phone: string | null;
  office: string | null;
  research_interests: string | null;
  biography: string | null;
  /**
   * 个人主页。**可能为 null** —— 化工有 58 位教师只在学院名单页出现，
   * 官网没有个人主页。此时不得渲染"教师主页"链接（那是假的），
   * 只能展示 source_url 指向的名单来源页。
   */
  profile_url: string | null;
  /** 始终存在的可追溯官网来源页：有主页时同 profile_url，否则是名单页。 */
  source_url: string;
  /** 资料粒度：homepage=有个人主页；list_only=仅名单页。 */
  source_level: "homepage" | "list_only";
  fetched_at: string;
}

export interface Citation {
  citation_id: string;
  teacher_id: string;
  source_url: string;
  title: string;
  excerpt: string;
  fetched_at: string;
  /**
   * 来源类别：teacher=教师库资料；attachment=用户上传内容。
   *
   * 参考来源只会是 teacher；attachment 永远不该出现在 citations 里。
   * 字段标可选是为了兼容服务端历史数据（老库没有这个字段），
   * 前端渲染时缺省按教师来源处理，不据此过滤。
   */
  source_type?: string;
}

export interface Filters {
  college?: string;
  teacher_ids?: string[];
}

/**
 * 提问链路。省略时后端按 auto 处理（先让模型分类）。
 * mixed 在首版按 rag 执行，因此响应里的 route 才是"实际走的哪条路"。
 */
export type AskMode = "auto" | "general" | "rag" | "mixed";

export type AnswerRoute = "general" | "rag" | "mixed";

/**
 * 上一轮的摘要，供后端消解"刚才那几位老师"这类指代，并让普通聊天记住上文。
 * 只传问答与教师范围：chunks / 引用全文会把上下文炸掉，而且上一轮的 [cN] 在本轮无效。
 */
export interface AskHistoryTurn {
  question: string;
  /** 该轮回答的正文。没有回答的轮次传空串，后端会整轮丢掉。 */
  answer: string;
  /** 该轮实际走过的链路。后端据此判断"这是不是闲聊的追问"。 */
  route: AnswerRoute;
  teacher_ids: string[];
}

/**
 * 附件的解析状态。上传接口立刻返回 parsing，之后靠轮询状态接口 ——
 * 解析是异步的，实测一页扫描件要 38 秒。
 */
export type AttachmentStatus = "parsing" | "ready" | "failed";

export interface Attachment {
  attachment_id: string;
  filename: string;
  status: AttachmentStatus;
  ready: boolean;
  /** 只在解析失败时有值。 */
  message?: string;
}

/**
 * 一张已经上传好的图片。
 *
 * 与附件是两条独立的路，别混用：
 * - 附件（docx/pptx/pdf）交给 RAGFlow 解析成文本片段，再拼进生成；
 * - 图片不解析，原始字节直接作为视觉输入交给模型 —— 解析反而会把表格和版式弄丢。
 *
 * 所以图片是**同步**的：uploadImage 返回时就可用，没有状态可轮询。
 */
export interface UploadedImage {
  image_id: string;
  filename: string;
  content_type: string;
  bytes: number;
  /**
   * 取图地址。
   *
   * 不要自己拼 `/api/v1/images/${id}` —— 前缀由服务端给，
   * 将来加版本号或换成带签名的地址时前端才不用动。
   */
  url: string;
}

export interface AskRequest {
  question: string;
  mode?: AskMode;
  filters?: Filters;
  /** 最近几轮，按时间正序。省略表示这是一次独立提问。 */
  history?: AskHistoryTurn[];
  /**
   * 服务端会话 id。带上它之后 `history` 会被后端**整个忽略**，改用服务端存的轮次。
   *
   * 双轨过渡期：不带就是老行为（信前端送的 history，也不落库）；
   * 带上才享受"刷新/换设备历史还在"以及"上文不可被伪造"。
   * id 失效（会话已删、或不属于当前用户）时后端回 404 CONVERSATION_NOT_FOUND。
   */
  conversation_id?: string;
  /** 首次提交时生成，同一次提问重发时沿用。 */
  client_turn_id?: string;
  /** 补入未落库的旧问题时，用后续已存在的轮次定位。 */
  before_client_turn_id?: string;
  /** 已落库轮次的固定 ID。 */
  turn_id?: number;
  /** 兼容只有轮次序号的旧响应。 */
  turn_index?: number;
  /** 本次携带的附件。产品上先只支持单附件，接口仍收数组。 */
  attachment_ids?: string[];
  /**
   * 本次携带的图片，按顺序排列，一次最多 4 张。
   *
   * 与 `attachment_ids` 可以同时给：附件进检索、图片直接进模型。
   * 数量超限（>4）后端回 400；某张图不存在或已过期回 404 —— 那时这一轮
   * **压根不会开始**，也不会在会话里留下任何记录。
   */
  image_ids?: string[];
}

/** 会话列表项。侧边栏只需要这些，不带轮次正文。 */
export type ConversationModule = "ask" | "team" | "channel" | "project" | "proposal";

export interface ConversationSummary {
  conversation_id: string;
  module?: ConversationModule;
  title: string;
  created_at: string;
  updated_at: string;
  turn_count: number;
}

/**
 * 会话里一轮的状态。
 *
 * 比 /ask 的 status 多两个 —— 它们是**存储层**标的，不是生成结果：
 * - `pending`：已经问出去、结果还没回来（正常只存活一次生成的时间）
 * - `failed`：问了但没答成，具体原因在 `ConversationTurn.error` 里
 *
 * /ask 的 done 事件永远不会是这两个：那时答案已经定了。
 */
export type TurnStatus = "answered" | "insufficient_evidence" | "failed" | "pending";

/**
 * 会话里一轮的答案。与 /ask 返回的 Answer 同形，只是有两个字段的取值域更宽。
 */
export interface StoredAnswer extends Omit<Answer, "status" | "route"> {
  status: TurnStatus;
  /**
   * 实际走过的链路。
   *
   * 比 /ask 那份多一个空串：failed / pending 的轮次没有链路可言 ——
   * 它压根没从任何一条链路走出来（可能还没开始分类，可能上游直接挂了）。
   */
  route: AnswerRoute | "";
}

/**
 * 一轮问答里携带过的附件。
 *
 * 值与 `Attachment` 不是一回事：那份描述的是"这次上传的附件现在怎么样"
 * （还在解析、已就绪、失败），只在附件还活着的时候查得到；而这份是**快照**，
 * 只记 id 与文件名，随轮次一起长期保存。
 *
 * 为什么不直接复用 Attachment：附件本体活在服务端内存里（默认两小时 TTL、
 * 后端一重启就没了），而历史要长期回看 —— 用 Attachment 的话，第二天翻回
 * 这段对话，那个字段要么查不到、要么是空的。
 */
export interface AttachmentRef {
  attachment_id: string;
  filename: string;
}

/**
 * 一轮问答的完整快照。
 *
 * 与前端本地结构 ConversationTurnSnapshot 同形 —— 后端就是按"轮"存的，
 * 所以从 API 拿到的数据可以直接喂给现有的渲染逻辑。
 * 差别只有一处：这里多了 `answer.status` 这个存储层状态，本地结构没有，
 * 因为本地只可能存"已经有结果的轮次"（进行中的那一轮不落盘）。
 */
export interface ConversationTurn {
  turn_id?: number;
  client_turn_id?: string;
  question: string;
  college: string;
  /**
   * 正常作答、明确拒答、失败轮都有 answer —— 失败轮只是正文为空、status 为 failed。
   * 判"有没有结果"要看 `answer.status`，不要看 `answer` 是否存在。
   */
  answer?: StoredAnswer;
  /** 只在 status=failed 时非空，是那一轮没答成的原因。 */
  error?: string;
  /**
   * 这一轮携带的图片，值是**可直接放进 img src 的地址**。
   *
   * 服务端保证它一定存在（空数组而不是 undefined），所以渲染时不用判空。
   * 失败轮与进行中的轮也会有 —— 用户该看到"我贴的是哪张图"，哪怕那一轮没答成。
   */
  image_urls: string[];
  /**
   * 这一轮携带的附件快照。同样保证是数组而不是 undefined。
   *
   * 失败轮也有：用户该看到"我当时传的是哪份文档"，哪怕那一轮没答成。
   */
  attachments: AttachmentRef[];
  workflow_input?: TeamRecommendRequest | ChannelSearchRequest;
  workflow_result?: TeamPlan | ChannelSearchResult | null;
}

export interface ConversationDetail extends ConversationSummary {
  turns: ConversationTurn[];
}

/**
 * /ask 流式过程中的回调。只影响渲染进度，不改变返回值：
 * 无论是否提供回调，最终都以 done 事件里的 Answer 为准。
 */
export type AskStage = "retrieving" | "answering";

export interface AskStreamHandlers {
  onStart?: (route: AnswerRoute, turnId?: number) => void;
  onProgress?: (stage: AskStage) => void;
  /** done 中的最终回答会替换流式期间的正文。 */
  onDelta?: (text: string) => void;
}

export interface Answer {
  turn_id?: number;
  status: "answered" | "insufficient_evidence";
  /** 实际执行的链路。mixed 请求首版也会得到 rag。 */
  route: AnswerRoute;
  answer: string;
  teacher_ids: string[];
  citations: Citation[];
  /** 模型触及输出长度上限；缺省视为完整，保持旧历史兼容。 */
  output_incomplete?: boolean;
}

export interface TeacherPage {
  items: Teacher[];
  page: number;
  page_size: number;
  total: number;
}

export interface TeacherQuery {
  q?: string;
  college?: string;
  page: number;
  page_size: number;
}

export interface WorkflowRequestContext {
  conversation_id?: string;
  client_turn_id?: string;
  attachment_ids?: string[];
  image_ids?: string[];
}

export interface TeamRecommendRequest extends WorkflowRequestContext {
  requirement: string;
  attachment_ids?: string[];
  college?: string | null;
  count?: number;
  plan_count?: number;
  existing_teacher_ids?: string[];
  existing_capabilities?: string;
}

export interface TeamRole {
  role_id: number;
  name: string;
  task: string;
  query: string;
}

export interface TeamMember {
  role_id: number;
  teacher_id: string;
  name: string;
  college: string;
  title: string | null;
  role: string;
  evidence_quote: string;
  reason: string;
  source_url: string;
}

export interface TeamPlanOption {
  members: TeamMember[];
  gaps: TeamRole[];
  note: string;
}

export interface TeamPlan extends TeamPlanOption {
  status: "ok" | "insufficient" | "clarify";
  state: {
    college: string | null;
    topic: string;
    count: number;
    last_recommended_ids: string[];
    plan_count?: number;
  };
  roles: TeamRole[];
  simulated: boolean;
  plans?: TeamPlanOption[];
}

export type TeamProgress =
  | { kind: "planning" | "reviewing" | "drafting" | "validating" | "repairing" }
  | { kind: "planned"; roles: TeamRole[] }
  | ({
      role_id: number;
      call_id: string;
      action: "search" | "profile";
      query?: string;
    } & (
      | { kind: "lookup_started" }
      | { kind: "lookup_finished"; candidates: number; with_evidence: number; incomplete?: boolean }
    ));

export interface TeamStreamOptions {
  onProgress: (progress: TeamProgress) => void;
  signal: AbortSignal;
}

export type ChannelArea = "opportunity" | "industry" | "regional";

export interface ChannelSearchRequest extends WorkflowRequestContext {
  requirement: string;
  purpose: "joint_application" | "technology_transfer" | "pilot_validation" | null;
  region: string;
}

export interface ChannelEvidence {
  title: string;
  url: string;
  quote: string;
  kind: "search_excerpt" | "award_notice";
  project_number: string;
  published_at: string;
}

export interface ChannelCompanyCheck {
  name: string;
  credit_code: string;
  registration_status: string;
  business_products: string[];
  risk_status: "clear" | "flagged" | "unverified";
  risk_items: string[];
  checked_at: string | null;
  note: string;
}

export interface ChannelLead {
  area: ChannelArea;
  status: "recommended" | "review";
  title: string;
  evidence: ChannelEvidence;
  company_name: string;
  parent_group: string;
  parent_evidence_url: string;
  parent_evidence_quote: string;
  verification: ChannelCompanyCheck | null;
  fit: string;
  suggestion: string;
  deadline_quote: string;
  note: string;
}

interface LegacyChannelSearchResult {
  leads: ChannelLead[];
  warnings: string[];
}

export interface ChannelCompany {
  company_name: string;
  business_scope: string;
  research_need: string;
  parent_group: string;
  sources: { title: string; url: string }[];
}

export type ChannelSearchResult = LegacyChannelSearchResult | {
  companies: ChannelCompany[];
  expanded_requirement?: string;
  warnings: string[];
};

export type ProjectKind = "program_guide" | "framework_agreement" | "enterprise_challenge";

export interface ProjectCard {
  project_id: string;
  project_code?: string | null;
  project_level?: string | null;
  year?: number | null;
  guide_status?: "draft" | "guide" | null;
  page_start?: number | null;
  page_end?: number | null;
  guide_fields?: { research_content?: string; assessment_metrics?: string } | null;
  semantic_match?: boolean;
  kind: ProjectKind;
  title: string;
  organization: string;
  summary: string;
  tags: string[];
  conditions: string[];
  source_title: string;
  source_url: string;
  source_excerpt: string;
  source_revision: number;
  published_at: string | null;
  closes_at: string | null;
  status: "open" | "closed" | "review" | "cooperation";
  saved: boolean;
  matched_terms: string[];
}

export interface ProjectQuery {
  q: string;
  kind?: ProjectKind;
  saved_only: boolean;
  offset: number;
}

export interface ProjectSearchResult {
  notice?: string;
  items: ProjectCard[];
  total: number;
  saved_count: number;
}

export type ProposalSectionId = string;
export interface OutlineItem { title: string; point: string }
export interface PendingOutline {
  resume_client_turn_id?: string;
  outline_token: string; sections: OutlineItem[]; base_revision: number;
  inputs: ProposalInput; attachments: {attachment_id: string; filename: string}[];
}
export interface ConfirmOutline { outline_token: string; sections: OutlineItem[]; client_turn_id: string }
export interface PlanInput extends ProposalInput { base_revision: number; requested_titles: string[]; previous_token: string | null }

export interface ProposalInput {
  brief: string;
  partner: string;
  college: string;
  writing_requirements: string;
  project_id: string | null;
  project_revision: number | null;
  attachment_ids: string[];
}

export interface ProposalSection {
  heading?: string;
  section_id: ProposalSectionId;
  markdown: string;
  evidence_ids: string[];
}

export interface ProposalStream {
  onStage: (stage: string) => void;
  onDelta: (section: ProposalSectionId, text: string, reset: boolean) => void;
  signal: AbortSignal;
}

export interface ProposalContent {
  title: string;
  sections: ProposalSection[];
}

export interface ProposalEvidence {
  evidence_id: string;
  title: string;
  excerpt: string;
  url: string | null;
  attachment_id: string | null;
  source_revision: number | null;
}

export interface ProposalDraft extends ProposalContent {
  revision: number;
  inputs: ProposalInput;
  sources: ProposalEvidence[];
  attachments: AttachmentRef[];
}

export interface ProposalDetail {
  outline?: PendingOutline | null;
  conversation_id: string;
  current_revision: number;
  versions: { revision: number; base_revision: number; kind: "generated" | "edited"; became_current: boolean; created_at: string }[];
  draft: ProposalDraft | null;
}

export interface TeacherDocumentItem extends Attachment {
  updated_at: string;
  last_page: number;
  expired: boolean;
}

export interface TeacherNotes {
  page: number;
  pages: number;
  text: string;
  incomplete: boolean;
  notes: {
    quote: string;
    teachers: (Pick<Teacher, "teacher_id" | "name" | "title" | "college"> & { evidence: string })[];
  }[];
}

export interface ApiClient {
  searchProjects?(query: ProjectQuery, clientTurnId?: string): Promise<ProjectSearchResult>;
  getProject?(projectId: string): Promise<ProjectCard>;
  setProjectBookmark?(projectId: string, saved: boolean): Promise<void>;
  getProposal?(conversationId: string, revision?: number): Promise<ProposalDetail>;
  planProposal?(id: string, body: PlanInput): Promise<PendingOutline>;
  saveOutline?(id: string, body: Pick<PendingOutline, "outline_token" | "sections">): Promise<PendingOutline>;
  generateProposal?(conversationId: string, body: ConfirmOutline, stream?: ProposalStream): Promise<ProposalDetail>;
  saveProposal?(conversationId: string, body: ProposalContent & { base_revision: number }): Promise<ProposalDetail>;
  searchChannels?(request: ChannelSearchRequest): Promise<ChannelSearchResult>;
  recommendTeam?(request: TeamRecommendRequest): Promise<TeamPlan>;
  recommendTeamStream?(request: TeamRecommendRequest, options: TeamStreamOptions): Promise<TeamPlan>;
  currentUser(): Promise<User>;
  /** 登录方式探测。未登录时调用，失败不该阻断登录页渲染。 */
  authMethods(): Promise<AuthMethods>;
  /** 自建账号密码登录。成功即已建立会话，返回当前用户。 */
  login(username: string, password: string): Promise<User>;
  /**
   * CAS 登录。整页跳转出去，正常路径下不会返回 ——
   * 所以返回 void 而不是 Promise，避免调用方误以为能 await 到结果。
   */
  loginWithCAS(): void;
  /**
   * 修改密码。服务端成功后会作废当前会话，调用方必须回到登录页重新登录。
   * 旧密码错误返回 400（不是 401）——401 会被上层当成"会话失效"而误踢登录态。
   */
  changePassword(currentPassword: string, newPassword: string): Promise<void>;
  logout(): Promise<void>;
  listColleges(): Promise<string[]>;
  listTeachers(query: TeacherQuery): Promise<TeacherPage>;
  getTeacher(teacherId: string): Promise<Teacher>;
  ask(request: AskRequest, handlers?: AskStreamHandlers): Promise<Answer>;
  /** 上传附件。返回时解析通常还没完成（status 为 parsing），要靠 getAttachment 轮询。 */
  uploadAttachment(file: File, conversationId?: string, teacherDocument?: boolean): Promise<Attachment>;
  teacherHistory?(): Promise<{ items: TeacherDocumentItem[] }>;
  savedTeacherNotes?(id: string): Promise<Record<number, TeacherNotes>>;
  removeTeacherHistory?(id: string): Promise<void>;
  getAttachment(attachmentId: string): Promise<Attachment>;
  teacherNotes?(attachmentId: string, page: number): Promise<TeacherNotes>;
  teacherSource?(attachmentId: string): Promise<{ sections: string[] }>;
  getActiveAttachment(conversationId: string): Promise<Attachment | null>;
  deactivateAttachment(conversationId: string): Promise<void>;
  /**
   * 上传图片。返回即可用 —— 不解析，所以没有状态要轮询。
   *
   * 格式与大小由服务端**按字节内容**判定（不是按扩展名），
   * 所以本地拦一道只是省一次白跑，真正说了算的是服务端。
   */
  uploadImage(file: File): Promise<UploadedImage>;
  /** 会话历史。全部按当前登录用户隔离，别人的 id 一律 404。 */
  listConversations(module?: ConversationModule): Promise<ConversationSummary[]>;
  /** 新建空会话。标题留空时，后端会在第一轮问答落库时用问题补上。 */
  createConversation(title?: string, module?: ConversationModule): Promise<ConversationSummary>;
  getConversation(conversationId: string): Promise<ConversationDetail>;
  renameConversation(conversationId: string, title: string): Promise<void>;
  deleteConversation(conversationId: string): Promise<void>;
}
