import { ApiError } from "./client";
import type {
  Answer,
  AnswerRoute,
  ApiClient,
  AskRequest,
  AskStreamHandlers,
  ConversationDetail,
  ConversationSummary,
  Teacher,
  TeacherPage,
  TeacherQuery,
  UploadedImage,
  User,
} from "./types";

const FETCHED_AT = "2026-09-19T05:00:00Z";
const mockDeltaRuneLen = 8;
// 与后端 user.MinPasswordRunes 对齐：短于这个长度一律按凭据错误处理。
const mockMinPassword = 8;
// 与后端 conversation.TitleMaxRunes 对齐。
const mockTitleMax = 16;

const teachers: Teacher[] = [
  {
    teacher_id: "mock_teacher_001",
    name: "林知远",
    college: "信息科学与工程学院",
    title: "教授",
    email: "lin@example.edu.cn",
    phone: null,
    office: "飞云楼 427",
    research_interests: "机器学习、医学图像分析与可信人工智能",
    biography: "长期从事机器学习与医学信息交叉研究，关注可靠模型在真实科研场景中的应用。",
    profile_url: "https://example.edu.cn/teachers/lin",
    source_url: "https://example.edu.cn/teachers/lin",
    source_level: "homepage",
    fetched_at: FETCHED_AT,
  },
  {
    teacher_id: "mock_teacher_002",
    name: "周岚",
    college: "信息科学与工程学院",
    title: "副教授",
    email: "zhoulan@example.edu.cn",
    phone: null,
    office: "飞云楼 318",
    research_interests: "自然语言处理、知识图谱与科研智能",
    biography: "研究自然语言处理方法及其在知识组织、信息检索中的应用。",
    profile_url: "https://example.edu.cn/teachers/zhou",
    source_url: "https://example.edu.cn/teachers/zhou",
    source_level: "homepage",
    fetched_at: FETCHED_AT,
  },
  {
    teacher_id: "mock_teacher_003",
    name: "陈望舒",
    college: "物理科学与技术学院",
    title: "教授",
    email: "chen@example.edu.cn",
    phone: "0931-0000000",
    office: "格致楼 205",
    research_interests: "凝聚态物理与量子材料",
    biography: "围绕新型量子材料的制备、表征和物性开展研究。",
    profile_url: "https://example.edu.cn/teachers/chen",
    source_url: "https://example.edu.cn/teachers/chen",
    source_level: "homepage",
    fetched_at: FETCHED_AT,
  },
  {
    teacher_id: "mock_teacher_004",
    name: "许青禾",
    college: "生命科学学院",
    title: "青年研究员",
    email: "xu@example.edu.cn",
    phone: null,
    office: null,
    research_interests: "生态系统功能、生物多样性与气候变化",
    biography: "关注干旱区生态系统对全球变化的响应。",
    profile_url: "https://example.edu.cn/teachers/xu",
    source_url: "https://example.edu.cn/teachers/xu",
    source_level: "homepage",
    fetched_at: FETCHED_AT,
  },
  {
    teacher_id: "mock_teacher_005",
    name: "顾言川",
    college: "化学化工学院",
    title: "副教授",
    email: null,
    phone: null,
    office: "第二化学楼 112",
    research_interests: "功能高分子与能源材料",
    biography: "研究面向储能与环境应用的功能高分子材料。",
    profile_url: "https://example.edu.cn/teachers/gu",
    source_url: "https://example.edu.cn/teachers/gu",
    source_level: "homepage",
    fetched_at: FETCHED_AT,
  },
];

function pause<T>(value: T, delay = 180): Promise<T> {
  return new Promise((resolve) => window.setTimeout(() => resolve(value), delay));
}

function summaryOf(detail: ConversationDetail): ConversationSummary {
  const { conversation_id, module, title, created_at, updated_at, turn_count } = detail;
  return { conversation_id, module, title, created_at, updated_at, turn_count };
}

export function createMockApiClient(): ApiClient {
  let authenticated = true;
  const user: User = { user_id: "mock_student", display_name: "兰大学生" };
  // mock 的会话库放在内存里，字段和行为都照抄服务端。
  // 尤其是"没带 conversation_id 就不落库"这条必须在 mock 里同样成立 ——
  // 否则前端会在 mock 下测出真实链路里根本不存在的行为。
  const conversations = new Map<string, ConversationDetail>();
  let conversationSeq = 0;
  let turnSeq = 0;
  // 图片也留在内存里：mock 不模拟过期清理，只要别让"上传成功但取不到"这种
  // 真链路里不会出现的情况在这里发生就行。
  const images = new Map<string, UploadedImage>();
  let imageSeq = 0;
  // 附件只登记"id → 文件名"。真链路那边附件正文活在服务端内存里，
  // 而落到轮次上的从来只是这个快照 —— mock 照做，前端才不用区分两套形状。
  const attachments = new Map<string, string>();
	const activeAttachments = new Map<string, string>();
  let attachmentSeq = 0;

  function conversationOf(conversationId: string): ConversationDetail {
    const found = conversations.get(conversationId);
    if (!found) {
      throw new ApiError("会话不存在", 404, "CONVERSATION_NOT_FOUND", "req_mock_conversation");
    }
    return found;
  }

  function requireAuth(): void {
    if (!authenticated) {
      throw new ApiError("请先登录", 401, "UNAUTHENTICATED", "req_mock_auth");
    }
  }

  return {
    async currentUser() {
      requireAuth();
      return pause(user);
    },
    async authMethods() {
      // mock 只演示自建登录；CAS 入口为 false，登录页就不会画那个按钮。
      return pause({ password: true, cas: false });
    },
    async login(username: string, password: string) {
      // 与真实后端一致：凭据不对回 400 而不是 401。
      // 401 在前端的语义是"会话失效"，会把用户直接踢回登录页。
      if (!username.trim() || password.length < mockMinPassword) {
        await pause(undefined, 80);
        throw new ApiError("用户名或密码不正确", 400, "BAD_CREDENTIALS", "req_mock_login");
      }
      authenticated = true;
      await pause(undefined, 80);
      return { ...user, display_name: username.trim() };
    },
    loginWithCAS() {
      // mock 环境没有 CAS 入口（authMethods 里 cas 恒为 false），这里什么都不做。
    },
    async changePassword(currentPassword: string, newPassword: string) {
      requireAuth();
      if (currentPassword.length < mockMinPassword) {
        await pause(undefined, 80);
        throw new ApiError("当前密码不正确", 400, "PASSWORD_MISMATCH", "req_mock_password");
      }
      await pause(undefined, 80);
    },
    async logout() {
      authenticated = false;
      await pause(undefined, 80);
    },
    async listColleges() {
      requireAuth();
      return pause([...new Set(teachers.map((teacher) => teacher.college))].sort());
    },
    async listTeachers(query: TeacherQuery): Promise<TeacherPage> {
      requireAuth();
      const keyword = query.q?.trim().toLocaleLowerCase() ?? "";
      const filtered = teachers.filter((teacher) => {
        const matchesCollege = !query.college || teacher.college === query.college;
        const searchable = `${teacher.name} ${teacher.research_interests ?? ""}`.toLocaleLowerCase();
        return matchesCollege && (!keyword || searchable.includes(keyword));
      });
      const start = (query.page - 1) * query.page_size;
      return pause({
        items: filtered.slice(start, start + query.page_size),
        page: query.page,
        page_size: query.page_size,
        total: filtered.length,
      });
    },
    async getTeacher(teacherId: string) {
      requireAuth();
      const teacher = teachers.find((item) => item.teacher_id === teacherId);
      if (!teacher) {
        throw new ApiError("教师不存在", 404, "TEACHER_NOT_FOUND", "req_mock_teacher");
      }
      return pause(teacher);
    },
    async uploadAttachment(file: File, conversationId?: string) {
      requireAuth();
      // 与图片同款：每次上传一个新 id，而不是复用同一个 ——
      // 复用的话，连续传两份文档之后，早先那一轮的快照会指向后一份的名字。
      attachmentSeq += 1;
      const id = `att_mock_${attachmentSeq}`;
      attachments.set(id, file.name);
	  if (conversationId) activeAttachments.set(conversationId, id);
      // mock 直接给就绪态，省掉轮询；真链路上传后是 parsing。
      return pause({
        attachment_id: id,
        filename: file.name,
        status: "ready" as const,
        ready: true,
      });
    },
    async getAttachment(attachmentId: string) {
      requireAuth();
      return pause({
        attachment_id: attachmentId,
        filename: attachments.get(attachmentId) ?? "mock 附件.docx",
        status: "ready" as const,
        ready: true,
      });
    },
    async getActiveAttachment(conversationId: string) {
      requireAuth();
      const id = activeAttachments.get(conversationId);
      if (!id) return pause(null);
      return pause({ attachment_id: id, filename: attachments.get(id) ?? "mock 附件.docx",
        status: "ready" as const, ready: true });
    },
    async deactivateAttachment(conversationId: string) {
      requireAuth();
      activeAttachments.delete(conversationId);
      return pause(undefined);
    },
    async uploadImage(file: File) {
      requireAuth();
      // 与真链路一致：同步返回、没有状态可轮询。
      // URL 也照服务端的拼法给，前端要能直接塞进 img src。
      imageSeq += 1;
      const image: UploadedImage = {
        image_id: `img_mock_${imageSeq}`,
        filename: file.name,
        content_type: file.type || "image/png",
        bytes: file.size,
        url: `/api/v1/images/img_mock_${imageSeq}`,
      };
      images.set(image.image_id, image);
      return pause(image);
    },
    async listConversations(module = "ask") {
      requireAuth();
      // 按 updated_at 倒序，与后端一致：最近聊过的排在前面。
      const items = [...conversations.values()]
        .filter((item) => (item.module ?? "ask") === module)
        .sort((left, right) => right.updated_at.localeCompare(left.updated_at))
        .map(summaryOf);
      return pause(items);
    },
    async createConversation(title = "", module = "ask") {
      requireAuth();
      conversationSeq += 1;
      const now = new Date().toISOString();
      const detail: ConversationDetail = {
        conversation_id: `cnv_mock_${conversationSeq}`,
        module,
        title: title.trim().slice(0, mockTitleMax),
        created_at: now,
        updated_at: now,
        turn_count: 0,
        turns: [],
      };
      conversations.set(detail.conversation_id, detail);
      return pause(summaryOf(detail));
    },
    async getConversation(conversationId: string) {
      requireAuth();
      return pause(conversationOf(conversationId));
    },
    async renameConversation(conversationId: string, title: string) {
      requireAuth();
      const found = conversationOf(conversationId);
      if (!title.trim()) {
        throw new ApiError("会话标题不能为空", 400, "INVALID_ARGUMENT", "req_mock_conversation");
      }
      found.title = title.trim().slice(0, mockTitleMax);
      await pause(undefined, 80);
    },
    async deleteConversation(conversationId: string) {
      requireAuth();
      if (!conversations.delete(conversationId)) {
        throw new ApiError("会话不存在", 404, "CONVERSATION_NOT_FOUND", "req_mock_conversation");
      }
	  activeAttachments.delete(conversationId);
      await pause(undefined, 80);
    },
    async ask(request: AskRequest, handlers?: AskStreamHandlers): Promise<Answer> {
      requireAuth();
      // 带了 conversation_id 就按服务端语义走：这一轮要落库，id 不存在回 404
      // （刻意不静默当成新会话 —— 用户会以为自己在追问，实际一句上文都没有）。
      const target = request.conversation_id ? conversationOf(request.conversation_id) : null;
      if (target?.module && target.module !== "ask") {
        throw new ApiError("会话不存在或无权访问。", 404, "CONVERSATION_NOT_FOUND", "req_mock_conversation");
      }
      const stored = target?.turns ?? [];
      const index = request.turn_index ?? stored.findIndex((turn) => (
        request.turn_id !== undefined ? turn.turn_id === request.turn_id
          : Boolean(request.client_turn_id && turn.client_turn_id === request.client_turn_id)
      ));
      const original = stored[index];
      if (!original && (request.turn_index !== undefined || request.turn_id !== undefined)) {
        throw new ApiError("指定的重试轮次不存在。", 400, "INVALID_ARGUMENT");
      }
      const prior = original?.answer;
      if (request.turn_index === undefined && prior &&
          (prior.status === "answered" || prior.status === "insufficient_evidence")) {
        const replay = { ...prior, status: prior.status, route: prior.route || "rag", turn_id: original.turn_id };
        handlers?.onStart?.(replay.route, replay.turn_id);
        return replay;
      }
      const anchor = request.before_client_turn_id && !original
        ? stored.findIndex((turn) => turn.client_turn_id === request.before_client_turn_id) : stored.length;
      if (anchor < 0) {
        throw new ApiError("无法确定原问题的位置，请刷新会话后重试。", 409, "TURN_ANCHOR_NOT_FOUND");
      }
      const question = original?.question ?? request.question.trim();
      const college = original?.college ?? request.filters?.college ?? "";
      const candidates = teachers.filter(
        (teacher) => !college || teacher.college === college,
      );

      // 与真实后端一致：显式 general 走普通聊天，其余（含 auto / mixed）按 rag 处理。
      const route: AnswerRoute = request.mode === "general" ? "general" : "rag";

      let answer: Answer;
      if (route === "general") {
        answer = {
          status: "answered",
          route: "general",
          answer: "（演示数据）这是普通聊天链路的回答，没有使用教师资料。",
          teacher_ids: [],
          citations: [],
        };
      } else if (/未知|没有资料|量子引力/.test(question) || candidates.length === 0) {
        answer = {
          status: "insufficient_evidence",
          route: "rag",
          answer: "现有公开资料不足以回答，请补充教师姓名或更换研究方向关键词。",
          teacher_ids: [],
          citations: [],
        };
      } else {
        const teacher = candidates[0];
        answer = {
          status: "answered",
          route: "rag",
          answer: `${teacher.name}老师的公开研究方向包括${teacher.research_interests}。[c1]`,
          teacher_ids: [teacher.teacher_id],
          citations: [
            {
              citation_id: "c1",
              teacher_id: teacher.teacher_id,
              source_url: teacher.source_url,
              title: `${teacher.name}教师主页（演示数据）`,
              excerpt: `研究方向：${teacher.research_interests}。`,
              fetched_at: teacher.fetched_at,
            },
          ],
        };
      }

      await pause(null);
      const turnId = target ? (original?.turn_id ?? ++turnSeq) : undefined;
      answer.turn_id = turnId;
      handlers?.onStart?.(answer.route, turnId);

      if (target) {
        const turn = {
          turn_id: turnId,
          client_turn_id: original?.client_turn_id ?? request.client_turn_id,
          question,
          college,
          answer,
          image_urls: original?.image_urls ?? (request.image_ids ?? []).map(
            (id) => images.get(id)?.url ?? `/api/v1/images/${id}`,
          ),
          attachments: original?.attachments ?? (request.attachment_ids ?? []).map((id) => ({
            attachment_id: id,
            filename: attachments.get(id) ?? id,
          })),
        };
        if (original) stored[index] = turn;
        else stored.splice(anchor, 0, turn);
        target.turn_count = target.turns.length;
        target.updated_at = new Date().toISOString();
        if (!target.title) target.title = question.slice(0, mockTitleMax);
      }

      // 无证据时与真实链路一致：只有 start 和 done，不产生任何 delta。
      if (answer.status === "insufficient_evidence") return answer;

      const runes = [...answer.answer];
      for (let index = 0; index < runes.length; index += mockDeltaRuneLen) {
        handlers?.onDelta?.(runes.slice(index, index + mockDeltaRuneLen).join(""));
        await pause(null, 40);
      }
      return answer;
    },
  };
}
