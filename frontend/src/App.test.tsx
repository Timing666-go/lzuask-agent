import { act, createEvent, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { vi } from "vitest";
import { App } from "./App";
import { ApiError } from "./api/client";
import type {
  Answer,
  ApiClient,
  AskRequest,
  AskStreamHandlers,
  ConversationDetail,
  ConversationSummary,
  ConversationTurn as StoredTurn,
  Teacher,
  TeacherPage,
  UploadedImage,
  User,
} from "./api/types";

const user: User = { user_id: "student_1", display_name: "测试学生" };
const teacher: Teacher = {
  teacher_id: "teacher_1",
  name: "示例教师",
  college: "信息科学与工程学院",
  title: "教授",
  email: "teacher@example.edu.cn",
  phone: null,
  office: "飞云楼 101",
  research_interests: "机器学习与知识图谱",
  biography: "教师简介",
  profile_url: "https://example.edu.cn/teacher",
  source_url: "https://example.edu.cn/teacher",
  source_level: "homepage",
  fetched_at: "2026-09-19T05:00:00Z",
};
const page: TeacherPage = { items: [teacher], page: 1, page_size: 8, total: 1 };
const answered: Answer = {
  status: "answered",
  route: "rag",
  answer: "示例教师研究机器学习。[c1]",
  teacher_ids: [teacher.teacher_id],
  citations: [
    {
      citation_id: "c1",
      teacher_id: teacher.teacher_id,
      source_url: teacher.source_url,
      title: "示例教师主页",
      excerpt: "研究方向：机器学习。",
      fetched_at: teacher.fetched_at,
    },
  ],
};

function fakeApi(overrides: Partial<ApiClient> = {}): ApiClient {
  let imageCount = 0;
  return {
    currentUser: vi.fn().mockResolvedValue(user),
    // 默认只开自建登录：CAS 按钮不出现，测试里就不会误点到一个后端没配的入口。
    authMethods: vi.fn().mockResolvedValue({ password: true, cas: false }),
    login: vi.fn().mockImplementation((username: string) =>
      Promise.resolve({ ...user, display_name: username })),
    loginWithCAS: vi.fn(),
    changePassword: vi.fn().mockResolvedValue(undefined),
    logout: vi.fn().mockResolvedValue(undefined),
    listColleges: vi.fn().mockResolvedValue([teacher.college]),
    listTeachers: vi.fn().mockResolvedValue(page),
    getTeacher: vi.fn().mockResolvedValue(teacher),
    ask: vi.fn().mockResolvedValue(answered),
    // 用真实上传的文件名回填：写死一个名字会让"界面上显示的是不是刚选的那个文件"这类断言失去意义。
    uploadAttachment: vi.fn().mockImplementation((file: File) => Promise.resolve({
      attachment_id: "att_test",
      filename: file.name,
      status: "ready",
      ready: true,
    })),
    getAttachment: vi.fn().mockResolvedValue({
      attachment_id: "att_test",
      filename: "测试.docx",
      status: "ready",
      ready: true,
    }),
    getActiveAttachment: vi.fn().mockResolvedValue(null),
    deactivateAttachment: vi.fn().mockResolvedValue(undefined),
    // 图片上传：与真链路一样是同步可用的，没有状态可轮询。
    // id 递增而不是固定值：固定值会让"选了 4 张"变成 4 个同 id 的条目，
    // 移除、去重这类断言就都测不出东西了。
    uploadImage: vi.fn().mockImplementation((file: File) => {
      imageCount += 1;
      return Promise.resolve(uploadedImage(file.name, `img_${imageCount}`));
    }),
    // 会话历史接口：批次 2 只做了后端与契约，界面还没切过去（批次 3 才换数据源），
    // 所以这里给默认空实现，保证现有用例的行为一个字都不变。
    listConversations: vi.fn().mockResolvedValue([]),
    createConversation: vi.fn().mockResolvedValue({
      conversation_id: "cnv_test",
      title: "",
      created_at: "2026-09-23T00:00:00Z",
      updated_at: "2026-09-23T00:00:00Z",
      turn_count: 0,
    }),
    getConversation: vi.fn().mockResolvedValue({
      conversation_id: "cnv_test",
      title: "",
      created_at: "2026-09-23T00:00:00Z",
      updated_at: "2026-09-23T00:00:00Z",
      turn_count: 0,
      turns: [],
    }),
    renameConversation: vi.fn().mockResolvedValue(undefined),
    deleteConversation: vi.fn().mockResolvedValue(undefined),
    ...overrides,
  };
}

/** 侧边栏列表项。默认是一条"问过 3 轮"的对话。 */
function storedConversation(overrides: Partial<ConversationSummary> = {}): ConversationSummary {
  return {
    conversation_id: "cnv_a",
    title: "机器学习的老师",
    created_at: "2026-09-23T01:00:00Z",
    updated_at: "2026-09-23T02:00:00Z",
    turn_count: 3,
    ...overrides,
  };
}

/** 一张上传好的图片。地址照服务端的拼法给，前端不该自己拼。 */
function uploadedImage(name: string, id = "img_test"): UploadedImage {
  return {
    image_id: id,
    filename: name,
    content_type: "image/png",
    bytes: 128,
    url: `/api/v1/images/${id}`,
  };
}

/** 一轮存过的问答。字段与接口返回一致 —— 它比本地的轮次多一个 status 维度。 */
function storedTurn(overrides: Partial<StoredTurn> = {}): StoredTurn {
  return {
    question: "存过的问题",
    college: "",
    // 服务端保证这个字段存在（空数组而不是缺省），所以默认就给空数组 ——
    // 少了它，任何"这一轮有没有图"的断言都会因为 undefined 而提前通过。
    image_urls: [],
    // 附件快照同理：服务端也保证它一定存在，默认给空数组。
    attachments: [],
    answer: {
      status: "answered",
      route: "rag",
      answer: "存过的回答。[c1]",
      teacher_ids: [teacher.teacher_id],
      citations: answered.citations,
    },
    ...overrides,
  };
}

/** 会话详情的默认形状：一条对话，一轮成功问答。 */
function storedDetail(overrides: Partial<ConversationDetail> = {}): ConversationDetail {
  return {
    ...storedConversation({ turn_count: 1 }),
    turns: [storedTurn()],
    ...overrides,
  };
}

describe("App", () => {
  it("opens the admin route without loading the research views for a regular account", async () => {
    const previous = window.location.href;
    window.history.replaceState({}, "", "/admin/attachments");
    try {
      const api = fakeApi();
      render(<App api={api} />);
      expect(await screen.findByRole("heading", { name: "缺少管理员权限" })).toBeTruthy();
      expect(api.listColleges).not.toHaveBeenCalled();
      expect(screen.queryByRole("textbox", { name: "问题" })).toBeNull();
    } finally {
      window.history.replaceState({}, "", previous);
    }
  });

  /**
   * 附件相关的三个用例都走 fireEvent 触发文件选择：file input 是 hidden 的，
   * userEvent.upload 会以"元素不可交互"拒绝执行。
   */
  function pickFile(container: HTMLElement, file: File) {
    const input = container.querySelector('input[type="file"]') as HTMLInputElement;
    fireEvent.change(input, { target: { files: [file] } });
  }

  it("uploads an attachment and sends its id together with the question", async () => {
    const api = fakeApi();
    const interaction = userEvent.setup();
    const { container } = render(<App api={api} />);

    const input = await screen.findByRole("textbox", { name: "问题" });
    await interaction.type(input, "帮我总结一下");
    pickFile(container, new File(["content"], "调研报告.docx"));

    expect(await screen.findByText("调研报告.docx")).toBeTruthy();
    expect(screen.getByTitle("已就绪")).toBeTruthy();
    expect(api.createConversation).toHaveBeenCalledWith("调研报告.docx");

    await interaction.click(screen.getByRole("button", { name: "发送问题" }));

    expect(api.ask).toHaveBeenCalledWith(
      expect.objectContaining({ question: "帮我总结一下", attachment_ids: ["att_test"] }),
      expect.anything(),
    );
  });

  it("uploads and submits a project attachment without a parser selector", async () => {
    const api = fakeApi({
      recommendTeam: vi.fn().mockRejectedValue(new Error("测试结束")),
    });
    const interaction = userEvent.setup();
    render(<App api={api} />);
    await interaction.click(await screen.findByRole("button", { name: "组团队" }));
    const team = await screen.findByRole("region", { name: "组团队" });
    await interaction.type(within(team).getByLabelText("项目需求"), "按项目书组队");
    expect(within(team).queryByLabelText("文档解析方式")).toBeNull();
    const file = new File(["sample"], "项目书.pdf");
    pickFile(team, file);
    await within(team).findByText("已就绪");
    expect(api.createConversation).toHaveBeenCalledWith("", "team");
    expect(api.uploadAttachment).toHaveBeenCalledWith(file, "cnv_test");
    await interaction.click(within(team).getByRole("button", { name: "生成团队方案" }));
    expect(api.recommendTeam).toHaveBeenCalledWith(
      expect.objectContaining({ conversation_id: "cnv_test", attachment_ids: ["att_test"] }),
    );
  });

  /**
   * 提交时保存本轮文档快照。追问从会话获取已绑定的附件。
   */
  it("moves the attachment from the composer into the turn once sent", async () => {
    const api = fakeApi();
    const interaction = userEvent.setup();
    const { container } = render(<App api={api} />);

    const input = await screen.findByRole("textbox", { name: "问题" });
    await interaction.type(input, "帮我总结一下");
    pickFile(container, new File(["content"], "调研报告.docx"));
    expect(await screen.findByTitle("已就绪")).toBeTruthy();

    await interaction.click(screen.getByRole("button", { name: "发送问题" }));

    expect(container.querySelector(".composer-file-pill")).toBeNull();
    expect(container.querySelector(".turn-attachment-name")?.textContent).toBe("调研报告.docx");

    // 后端根据会话 ID 选择当前文档，追问无需重复传附件 ID。
    await interaction.type(input, "再说说第二点");
    await interaction.click(screen.getByRole("button", { name: "发送问题" }));

    await waitFor(() => expect(api.ask).toHaveBeenCalledTimes(2));
    expect(vi.mocked(api.ask).mock.calls[1][0].attachment_ids).toBeUndefined();
  });

  /**
   * 历史里的附件条要跟着轮次回来。
   *
   * 服务端只存快照（id + 文件名），因为它那份附件正文早就随 TTL 清掉了 ——
   * 界面不能依赖"附件还活着"，否则第二天打开这段对话，附件条会整片消失。
   */
  it("renders the attachments of every stored turn, including the failed one", async () => {
    const api = fakeApi({
      listConversations: vi.fn().mockResolvedValue([storedConversation()]),
      getConversation: vi.fn().mockResolvedValue({
        ...storedConversation(),
        turns: [
          storedTurn({
            attachments: [{ attachment_id: "att_a", filename: "开题报告.pdf" }],
          }),
          storedTurn({
            question: "没答成的那一轮",
            answer: undefined,
            error: "生成中断",
            attachments: [{ attachment_id: "att_b", filename: "参考文献.docx" }],
          }),
        ],
      }),
    });
    const interaction = userEvent.setup();
    const { container } = render(<App api={api} />);

    await openHistory(interaction);
    await interaction.click(await screen.findByRole("button", { name: "打开对话「机器学习的老师」" }));

    const names = Array.from(container.querySelectorAll(".turn-attachment-name")).map(
      (node) => node.textContent,
    );
    expect(names).toEqual(["开题报告.pdf", "参考文献.docx"]);
  });

  it("resumes polling an active document still parsing when opening a conversation", async () => {
    const api = fakeApi({
      listConversations: vi.fn().mockResolvedValue([storedConversation()]),
      getConversation: vi.fn().mockResolvedValue(storedDetail()),
      getActiveAttachment: vi.fn().mockResolvedValue({
        attachment_id: "att_saved", filename: "论文.pdf", status: "parsing", ready: false,
      }),
    });
    const interaction = userEvent.setup();
    render(<App api={api} />);
    await openHistory(interaction);
    await interaction.click(await screen.findByRole("button", { name: "打开对话「机器学习的老师」" }));
    expect(await screen.findByText("论文.pdf")).toBeTruthy();
    expect(screen.getByTitle("解析中…")).toBeTruthy();
  });

  it("retries a stored failed turn with its original document", async () => {
    const api = fakeApi({
      listConversations: vi.fn().mockResolvedValue([storedConversation()]),
      getConversation: vi.fn().mockResolvedValue(storedDetail({
        turns: [storedTurn({ turn_id: 77, question: "第二节是什么？", answer: undefined,
          error: "生成中断", attachments: [{ attachment_id: "att_saved", filename: "论文.pdf" }] })],
      })),
    });
    const interaction = userEvent.setup();
    render(<App api={api} />);
    await openHistory(interaction);
    await interaction.click(await screen.findByRole("button", { name: "打开对话「机器学习的老师」" }));
    await interaction.click(await screen.findByRole("button", { name: "重新尝试" }));
    await waitFor(() => expect(api.ask).toHaveBeenCalledWith(
      expect.objectContaining({ attachment_ids: ["att_saved"], turn_id: 77 }),
      expect.anything(),
    ));
  });

  it("keeps sending disabled while the attachment is still parsing", async () => {
    const parsing = {
      attachment_id: "att_parsing",
      filename: "大文件.pdf",
      status: "parsing" as const,
      ready: false,
    };
    const api = fakeApi({
      uploadAttachment: vi.fn().mockResolvedValue(parsing),
      getAttachment: vi.fn().mockResolvedValue(parsing),
    });
    const interaction = userEvent.setup();
    const { container } = render(<App api={api} />);

    const input = await screen.findByRole("textbox", { name: "问题" });
    await interaction.type(input, "总结一下");
    pickFile(container, new File(["x"], "大文件.pdf"));

    expect(await screen.findByTitle("解析中…")).toBeTruthy();
    // 解析没结束就发问，后端会回 409；按钮直接拦住这条路。
    const send = screen.getByRole("button", { name: "附件解析中" }) as HTMLButtonElement;
    expect(send.disabled).toBe(true);
  });

  /**
   * 往输入框里粘一批图。
   *
   * 界面已经**没有"选图片"按钮**了（图片只走粘贴与拖拽两条路），所以图片用例
   * 统一走粘贴 —— 三条入口共用同一个 uploadImages，覆盖是等价的，而这条在真实使用里最短。
   */
  function pasteImages(input: HTMLElement, files: File[]) {
    fireEvent.paste(input, { clipboardData: transferWith(files) });
  }

  /**
   * 造一份"剪贴板 / 拖拽携带的数据"。
   *
   * ⚠️ 必须手工造，不能 `new DataTransfer()`：**jsdom 29 里 DataTransfer、
   * ClipboardEvent、DragEvent 三个构造函数都不存在**（实测，只有 File 在），
   * 所以这三个事件在测试里都是退化成普通 Event 派发的。
   * 形状要对得上真实对象（files + items + types），因为被测代码两条路都查。
   */
  function transferWith(files: File[]) {
    return {
      files,
      items: files.map((file) => ({ kind: "file", getAsFile: () => file })),
      types: ["Files"],
    };
  }

  /** 拖拽挂在最外层那个容器上，取它就是取整个聊天主区。 */
  function askView(container: HTMLElement): HTMLElement {
    return container.querySelector(".ask-view") as HTMLElement;
  }

  it("uploads picked images and sends their ids together with the question", async () => {
    const api = fakeApi();
    const interaction = userEvent.setup();
    render(<App api={api} />);

    const input = await screen.findByRole("textbox", { name: "问题" });
    pasteImages(input, [new File(["a"], "主页截图.png"), new File(["b"], "课表.png")]);

    // 上传完立刻有预览（图片不解析，所以没有"解析中"这一态）。
    expect(await screen.findByAltText("主页截图.png")).toBeTruthy();
    expect(screen.getByAltText("课表.png")).toBeTruthy();

    await interaction.type(input, "这两张图里有什么？");
    await interaction.click(screen.getByRole("button", { name: "发送问题" }));

    // 顺序即用户选择的顺序 —— 他问"第一张/第二张"时，这个顺序就是答案的依据。
    expect(api.ask).toHaveBeenCalledWith(
      {
        question: "这两张图里有什么？",
        conversation_id: "cnv_test",
        client_turn_id: expect.any(String),
        image_ids: ["img_1", "img_2"],
      },
      expect.anything(),
    );

    // 发成功后清空槽位：图已经记在服务端那一轮上了，留着会让下一轮把它当成"新贴的"，
    // 同一张图发两遍。
    await waitFor(() => expect(screen.queryByAltText("主页截图.png")).toBeNull());
  });

  it("caps the picked images at four and says so", async () => {
    const api = fakeApi();
    const interaction = userEvent.setup();
    render(<App api={api} />);
    const input = await screen.findByRole("textbox", { name: "问题" });

    pasteImages(input, Array.from({ length: 5 }, (_, index) => new File(["x"], `图${index + 1}.png`)));

    expect(await screen.findByText(/一次最多 4 张图片/)).toBeTruthy();
    // 超出的那些**根本不发出去** —— 传完再被服务端拒是白等一场。
    await waitFor(() => expect(api.uploadImage).toHaveBeenCalledTimes(4));
  });

  it("skips files that are not images or are too large", async () => {
    const api = fakeApi();
    const interaction = userEvent.setup();
    render(<App api={api} />);
    const input = await screen.findByRole("textbox", { name: "问题" });

    pasteImages(input, [
      new File(["x"], "笔记.txt", { type: "text/plain" }),
      new File([new Uint8Array(6 << 20)], "大图.png", { type: "image/png" }),
    ]);

    expect(await screen.findByText(/不是支持的图片/)).toBeTruthy();
    expect(api.uploadImage).not.toHaveBeenCalled();
  });

  /**
   * 失败时不能清槽位：用户贴的图还得留着，点"重新尝试"要能原样再发一次。
   * 这与"成功后清空"是一对，改坏任一条都会让重试行为变得不可预期。
   */
  it("keeps submitted images with the failed turn", async () => {
    const api = fakeApi({
      ask: vi.fn().mockRejectedValue(new ApiError("上游服务错误", 502, "UPSTREAM_ERROR")),
    });
    const interaction = userEvent.setup();
    render(<App api={api} />);

    const input = await screen.findByRole("textbox", { name: "问题" });
    pasteImages(input, [new File(["a"], "主页截图.png")]);
    await screen.findByAltText("主页截图.png");

    await interaction.type(input, "这位老师是谁？");
    await interaction.click(screen.getByRole("button", { name: "发送问题" }));
    expect(await screen.findByText(/上游服务错误/)).toBeTruthy();

    expect(screen.getByAltText("第 1 张附图")).toBeTruthy();
  });

  /**
   * 粘贴这条路：截图之后直接 Ctrl+V，是最短的一条。
   * 没有它，用户得走"另存为 → 记住路径 → 点「图片」按钮 → 在系统对话框里翻到它"。
   */
  it("pastes an image from the clipboard", async () => {
    const api = fakeApi();
    render(<App api={api} />);

    const input = await screen.findByRole("textbox", { name: "问题" });
    fireEvent.paste(input, {
      clipboardData: transferWith([new File(["a"], "image.png", { type: "image/png" })]),
    });

    expect(await screen.findByAltText("image.png")).toBeTruthy();
    expect(api.uploadImage).toHaveBeenCalledTimes(1);
  });

  it("keeps the draft while pasting an image", async () => {
    const api = fakeApi();
    const interaction = userEvent.setup();
    render(<App api={api} />);

    const input = await screen.findByRole("textbox", { name: "问题" });
    await interaction.type(input, "这张图里的人是谁？");
    fireEvent.paste(input, {
      clipboardData: transferWith([new File(["a"], "image.png", { type: "image/png" })]),
    });

    expect(await screen.findByAltText("image.png")).toBeTruthy();
    // 拦掉 paste 的默认行为只该发生在"真有图"的时候。文字是用户打进去的，
    // 顺手清掉就是"粘一张图把我打的字弄没了"，而且不会有任何报错。
    expect((input as HTMLTextAreaElement).value).toBe("这张图里的人是谁？");
  });

  /**
   * 守的是"粘贴文字失效"这个退化：一旦在没图时也拦默认行为，
   * 用户从此粘不进任何文字，界面上**一点报错都没有**，只会觉得输入框坏了。
   */
  it("leaves a paste that carries no image alone", async () => {
    const api = fakeApi();
    render(<App api={api} />);

    const input = await screen.findByRole("textbox", { name: "问题" });
    const paste = createEvent.paste(input, {
      clipboardData: { files: [], items: [], types: ["text/plain"] },
    });
    fireEvent(input, paste);

    expect(paste.defaultPrevented).toBe(false);
    expect(api.uploadImage).not.toHaveBeenCalled();
  });

  it("uploads an image dropped onto the conversation", async () => {
    const api = fakeApi();
    const { container } = render(<App api={api} />);
    await screen.findByRole("textbox", { name: "问题" });

    const view = askView(container);
    const data = transferWith([new File(["a"], "拖进来的.png", { type: "image/png" })]);
    fireEvent.dragEnter(view, { dataTransfer: data });
    fireEvent.dragOver(view, { dataTransfer: data });
    fireEvent.drop(view, { dataTransfer: data });

    expect(await screen.findByAltText("拖进来的.png")).toBeTruthy();
  });

  /**
   * 守的是一个"不留痕迹"的事故：dragover 不拦的话，浏览器的默认行为是
   * **用这张图替换整个页面** —— 对话记录、输入框里打了一半的问题瞬间全没，
   * 而且浏览器不提供撤销。必须在 dragover 上拦，只在 drop 里拦已经晚了。
   */
  it("cancels the browser default while a file is dragged over", async () => {
    const api = fakeApi();
    const { container } = render(<App api={api} />);
    await screen.findByRole("textbox", { name: "问题" });

    const view = askView(container);
    const over = createEvent.dragOver(view, {
      dataTransfer: transferWith([new File(["a"], "x.png", { type: "image/png" })]),
    });
    fireEvent(view, over);

    expect(over.defaultPrevented).toBe(true);
  });

  /**
   * types 里没有 "Files" 就不是拖文件 —— 拖一段**选中的文字**同样会触发
   * dragenter / dragover，而那时该做的是让浏览器把文字插进输入框。
   */
  it("ignores a drag that carries no files", async () => {
    const api = fakeApi();
    const { container } = render(<App api={api} />);
    await screen.findByRole("textbox", { name: "问题" });

    const view = askView(container);
    const text = { files: [], items: [], types: ["text/plain"] };
    fireEvent.dragEnter(view, { dataTransfer: text });
    const over = createEvent.dragOver(view, { dataTransfer: text });
    fireEvent(view, over);

    expect(over.defaultPrevented).toBe(false);
    expect(container.querySelector(".drop-overlay")).toBeNull();
  });

  it("caps dropped images at four and says so", async () => {
    const api = fakeApi();
    const { container } = render(<App api={api} />);
    await screen.findByRole("textbox", { name: "问题" });

    const view = askView(container);
    const data = transferWith(
      Array.from({ length: 5 }, (_, index) => new File(["x"], `拖${index + 1}.png`, { type: "image/png" })),
    );
    fireEvent.dragEnter(view, { dataTransfer: data });
    fireEvent.drop(view, { dataTransfer: data });

    expect(await screen.findByText(/一次最多 4 张图片/)).toBeTruthy();
    await waitFor(() => expect(api.uploadImage).toHaveBeenCalledTimes(4));
  });

  it("says so when four images are already picked and another is pasted", async () => {
    const api = fakeApi();
    render(<App api={api} />);

    const input = await screen.findByRole("textbox", { name: "问题" });
    pasteImages(
      input,
      Array.from({ length: 4 }, (_, index) => new File(["x"], `图${index + 1}.png`, { type: "image/png" })),
    );
    await waitFor(() => expect(api.uploadImage).toHaveBeenCalledTimes(4));

    fireEvent.paste(input, {
      clipboardData: transferWith([new File(["y"], "又一张.png", { type: "image/png" })]),
    });

    // 说清而不是静默丢掉：静默的后果是用户以为第五张也传上去了，
    // 直到发送后看答案才发现只有 4 张，而那时已经无从对证。
    expect(await screen.findByText(/请先移除一张/)).toBeTruthy();
    expect(api.uploadImage).toHaveBeenCalledTimes(4);
  });

  it("shows the drop hint while dragging and hides it after dropping", async () => {
    const api = fakeApi();
    const { container } = render(<App api={api} />);
    await screen.findByRole("textbox", { name: "问题" });

    const view = askView(container);
    const data = transferWith([new File(["a"], "拖进来的.png", { type: "image/png" })]);
    fireEvent.dragEnter(view, { dataTransfer: data });
    // 没有这层提示，用户不知道这块区域能接 —— 拖到一半只能靠猜。
    expect(container.querySelector(".drop-overlay")).toBeTruthy();

    fireEvent.drop(view, { dataTransfer: data });
    await waitFor(() => expect(container.querySelector(".drop-overlay")).toBeNull());
  });

  /**
   * 剪贴板那两条路要**各测一次**。
   *
   * 截图粘贴时 `files` 通常有值，但它并非所有来源都填，所以代码里 `items`
   * 才是更可靠的那一路。只测"两者都有"的形态等于没测这条兜底 ——
   * 把 items 那段整个删掉，用例照样绿（这是突变验证发现的）。
   */
  it("pastes an image that only the item list carries", async () => {
    const api = fakeApi();
    render(<App api={api} />);

    const input = await screen.findByRole("textbox", { name: "问题" });
    const file = new File(["a"], "image.png", { type: "image/png" });
    fireEvent.paste(input, {
      clipboardData: {
        files: [],
        items: [{ kind: "file", getAsFile: () => file }],
        types: ["Files"],
      },
    });

    expect(await screen.findByAltText("image.png")).toBeTruthy();
  });

  /**
   * 拖进来的文件夹在 DataTransfer 里表现为一个**空条目**（size 为 0）。
   * 它会被服务端按字节拒掉，所以当场拦下更省事 —— 但必须让人知道"被跳过了"：
   * 静默无反应会让人以为拖拽整个功能坏了，然后反复重试。
   */
  it("skips a dropped entry that carries no bytes", async () => {
    const api = fakeApi();
    const { container } = render(<App api={api} />);
    await screen.findByRole("textbox", { name: "问题" });

    const view = askView(container);
    const data = transferWith([new File([], "某个文件夹", { type: "" })]);
    fireEvent.dragEnter(view, { dataTransfer: data });
    fireEvent.drop(view, { dataTransfer: data });

    expect(await screen.findByText(/已跳过/)).toBeTruthy();
    expect(api.uploadImage).not.toHaveBeenCalled();
  });

  it("renders the images of every stored turn, including the failed one", async () => {
    const api = fakeApi({
      listConversations: vi.fn().mockResolvedValue([storedConversation({ conversation_id: "cnv_a" })]),
      getConversation: vi.fn().mockResolvedValue(storedDetail({
        turns: [
          storedTurn({ question: "正常的一轮", image_urls: ["/api/v1/images/img_a"] }),
          // 失败轮也带图：用户该看到"我贴的是哪张图、这一轮没成"。
          storedTurn({
            question: "失败的一轮",
            answer: undefined,
            error: "生成中断",
            image_urls: ["/api/v1/images/img_b"],
          }),
        ],
      })),
    });
    const interaction = userEvent.setup();
    const { container } = render(<App api={api} />);

    await openHistory(interaction);
    await interaction.click(await screen.findByRole("button", { name: "打开对话「机器学习的老师」" }));

    const thumbnails = container.querySelectorAll(".turn-images img");
    expect(thumbnails).toHaveLength(2);
    expect(thumbnails[0].getAttribute("src")).toBe("/api/v1/images/img_a");
    expect(thumbnails[1].getAttribute("src")).toBe("/api/v1/images/img_b");
  });

  /**
   * 图片被清理后取图会 404，而这是**静默**的（服务端不会通知前端）。
   * 没有 onError 兜底的话，用户看到的只是浏览器默认的破图标。
   */
  it("shows a placeholder when a stored image is gone", async () => {
    const api = fakeApi({
      listConversations: vi.fn().mockResolvedValue([storedConversation({ conversation_id: "cnv_a" })]),
      getConversation: vi.fn().mockResolvedValue(storedDetail({
        turns: [storedTurn({ image_urls: ["/api/v1/images/img_gone"] })],
      })),
    });
    const interaction = userEvent.setup();
    const { container } = render(<App api={api} />);

    await openHistory(interaction);
    await interaction.click(await screen.findByRole("button", { name: "打开对话「机器学习的老师」" }));

    const thumbnail = container.querySelector(".turn-images img") as HTMLImageElement;
    expect(thumbnail).toBeTruthy();
    fireEvent.error(thumbnail);

    expect(await screen.findByText("图片已失效")).toBeTruthy();
  });

  /**
   * 重试要带上那一轮**原来**的图。
   *
   * 提交成功后槽位就清了，所以重试时槽位是空的 —— 不退回原轮的图，
   * 就成了"贴图问、失败了、重试，而这次模型看不到图了"。
   * 图 id 只能从服务端给的地址里取（接口给的是地址，渲染要用）。
   */
  it("retries a failed turn with the images it already had", async () => {
    const api = fakeApi({
      listConversations: vi.fn().mockResolvedValue([storedConversation({ conversation_id: "cnv_a" })]),
      getConversation: vi.fn().mockResolvedValue(storedDetail({
        turns: [storedTurn({
          question: "这两张图里的老师是谁？",
          answer: undefined,
          error: "生成中断",
          image_urls: ["/api/v1/images/img_a", "/api/v1/images/img_b"],
        })],
      })),
    });
    const interaction = userEvent.setup();
    render(<App api={api} />);

    await openHistory(interaction);
    await interaction.click(await screen.findByRole("button", { name: "打开对话「机器学习的老师」" }));
    await interaction.click(await screen.findByRole("button", { name: "重新尝试" }));

    await waitFor(() => expect(api.ask).toHaveBeenCalledWith(
      expect.objectContaining({
        turn_index: 0,
        image_ids: ["img_a", "img_b"],
      }),
      expect.anything(),
    ));
  });

  it("requires removing a failed attachment before asking", async () => {
    const api = fakeApi({
      uploadAttachment: vi.fn().mockResolvedValue({
        attachment_id: "att_failed",
        filename: "坏了.pdf",
        status: "failed",
        ready: false,
        message: "解析失败：文件损坏",
      }),
    });
    const interaction = userEvent.setup();
    const { container } = render(<App api={api} />);

    const input = await screen.findByRole("textbox", { name: "问题" });
    pickFile(container, new File(["x"], "坏了.pdf"));
    expect((await screen.findByRole("alert")).textContent).toContain("解析失败：文件损坏");

    await interaction.type(input, "你好");
    expect(screen.getByRole("button", { name: "附件处理失败，请移除或重新上传" }).hasAttribute("disabled")).toBe(true);
    await interaction.click(screen.getByRole("button", { name: "移除附件「坏了.pdf」" }));
    await interaction.click(screen.getByRole("button", { name: "发送问题" }));

    // 失败时不该把附件塞进请求：那会让后端直接 409。
    // 严格匹配是这里的关键 —— 换成 objectContaining 就检查不出"多带了一个字段"了。
    expect(api.ask).toHaveBeenCalledWith(
      { question: "你好", conversation_id: "cnv_test", client_turn_id: expect.any(String) },
      expect.anything(),
    );
  });

  /**
   * 服务端本来就会校验，本地提前拦一道的意义是：否则 30MB 的文件要传完才被拒绝，
   * 用户白等一场。所以这两条都断言"根本没发出去"。
   */
  it("rejects unsupported types and oversized files before uploading", async () => {
    const api = fakeApi();
    const interaction = userEvent.setup();
    const { container } = render(<App api={api} />);
    await screen.findByRole("textbox", { name: "问题" });

    pickFile(container, new File(["x"], "压缩包.zip"));
    expect(await screen.findByText(/支持 PDF \/ Word \/ PPT \/ Excel \/ TXT \/ Markdown/)).toBeTruthy();

    // 超大文件：只改 size，不真的分配 21MB 内存
    const oversized = new File(["x"], "巨无霸.pdf");
    Object.defineProperty(oversized, "size", { value: 21 * 1024 * 1024 });
    pickFile(container, oversized);
    expect(await screen.findByText(/附件不能超过 20 MB/)).toBeTruthy();

    expect(api.uploadAttachment).not.toHaveBeenCalled();
  });

  /**
   * 附件活在服务端内存里：后端重启、或超过两小时 TTL，客户端手里那份就失效了。
   * 界面必须跟着失效 —— 否则"已就绪"会一直挂着，而"重新尝试"带着同一个失效 id
   * 再发一次，只会再失败一遍。
   */
  it("clears a stale attachment when the server no longer knows it", async () => {
    const api = fakeApi({
      ask: vi.fn().mockRejectedValue(
        new ApiError("附件不存在或已过期，请重新上传", 404, "ATTACHMENT_NOT_FOUND"),
      ),
    });
    const interaction = userEvent.setup();
    const { container } = render(<App api={api} />);

    const input = await screen.findByRole("textbox", { name: "问题" });
    await interaction.type(input, "帮我总结一下");
    pickFile(container, new File(["x"], "过期了.docx"));
    expect(await screen.findByText("过期了.docx")).toBeTruthy();

    await interaction.click(screen.getByRole("button", { name: "发送问题" }));

    expect(await screen.findByText(/附件已失效/)).toBeTruthy();
    // 本地附件**槽位**必须一起清掉，否则"已就绪"会一直挂着，而"重新尝试"
    // 带着同一个失效 id 再发一次，只会再失败一遍。
    //
    // ⚠️ 这里判的是槽位（.attachment-chip），不能用 queryByText("过期了.docx")：
    // 附件在提交那一刻就挂进消息流了（.turn-attachments）—— 那个名字本来就该
    // 留在那一轮上，用户要看得见自己刚才传的是哪份文档。两件事必须分开断言。
    expect(container.querySelector(".attachment-chip")).toBeNull();
    expect(screen.queryByText("已就绪")).toBeNull();
    expect(container.querySelector(".turn-attachment-name")?.textContent).toBe("过期了.docx");
  });

  /**
   * 附件引用不得作为"参考来源"展示：即使服务端历史里混进一条 source_type=attachment
   * 的引用（老数据），前端也要把它过滤掉，只展示教师来源。
   */
  it("filters out attachment citations from the source list", async () => {
    const attachmentAnswer: Answer = {
      status: "answered",
      route: "rag",
      answer: "这份文档研究的是时变优化问题。[c1]",
      teacher_ids: [],
      citations: [
        {
          citation_id: "c1",
          teacher_id: "",
          source_url: "",
          title: "附件：论文汇报.pptx",
          excerpt: "摘要：本文研究时变凸二次规划的在线求解。",
          fetched_at: "",
          source_type: "attachment",
        },
      ],
    };
    const api = fakeApi({ ask: vi.fn().mockResolvedValue(attachmentAnswer) });
    const interaction = userEvent.setup();
    render(<App api={api} />);

    const input = await screen.findByRole("textbox", { name: "问题" });
    await interaction.type(input, "帮我总结一下");
    await interaction.click(screen.getByRole("button", { name: "发送问题" }));

    await screen.findByText(/这份文档研究的是时变优化问题/);
    // 附件来源被过滤，不该出现"参考来源"区块，也不该出现"来源 N 条"。
    expect(screen.queryByText("参考来源")).toBeNull();
    expect(screen.queryByText("附件：论文汇报.pptx")).toBeNull();
    expect(screen.queryByText(/来源 \d+ 条/)).toBeNull();
    // 正文里的孤立 [c1] 也不能留下 —— 它点不动、也没有卡片可跳。
    expect(screen.queryByText("[c1]")).toBeNull();
  });

  /**
   * 旧会话历史：服务端存着一条 source_type 缺失、teacher_id 为空的附件引用。
   * 前端既不能把这张卡片渲染成"参考来源"，正文里的孤立 [c1] 也不能残留。
   */
  it("hides orphan citation markers in stored history with attachment citations", async () => {
    const api = fakeApi({
      listConversations: vi.fn().mockResolvedValue([storedConversation({ turn_count: 1 })]),
      getConversation: vi.fn().mockResolvedValue(storedDetail({
        turns: [
          storedTurn({
            question: "总结一下附件",
            answer: {
              status: "answered",
              route: "rag",
              answer: "这份文档研究的是时变优化问题。[c1]",
              teacher_ids: [],
              citations: [
                {
                  citation_id: "c1",
                  teacher_id: "",
                  source_url: "",
                  title: "附件：论文汇报.pptx",
                  excerpt: "摘要：本文研究时变凸二次规划的在线求解。",
                  fetched_at: "",
                  // 旧数据没有 source_type 字段 —— 只能靠 teacher_id 为空兜底判断。
                },
              ],
            },
          }),
        ],
      })),
    });
    const interaction = userEvent.setup();
    render(<App api={api} />);

    await openHistory(interaction);
    await interaction.click(await screen.findByRole("button", { name: "打开对话「机器学习的老师」" }));

    expect(await screen.findByText(/这份文档研究的是时变优化问题/)).toBeTruthy();
    expect(screen.queryByText("参考来源")).toBeNull();
    expect(screen.queryByText("附件：论文汇报.pptx")).toBeNull();
    expect(screen.queryByText("[c1]")).toBeNull();
  });

  /**
   * 没有引用来源的回答（闲聊、图片描述、只依据附件）不显示"来源 0 条"。
   */
  it("hides the source count when an answer has no citations", async () => {
    const api = fakeApi({
      ask: vi.fn().mockResolvedValue({
        status: "answered",
        route: "rag",
        answer: "这份文档主要讲时变优化。",
        teacher_ids: [],
        citations: [],
      }),
    });
    const interaction = userEvent.setup();
    render(<App api={api} />);

    await interaction.type(await screen.findByRole("textbox", { name: "问题" }), "帮我总结一下");
    await interaction.click(screen.getByRole("button", { name: "发送问题" }));

    await screen.findByText("这份文档主要讲时变优化。");
    expect(screen.queryByText("参考来源")).toBeNull();
    expect(screen.queryByText(/来源 \d+ 条/)).toBeNull();
  });

  it("keeps teacher citations clickable and dated", async () => {
    const api = fakeApi();
    const interaction = userEvent.setup();
    render(<App api={api} />);

    const input = await screen.findByRole("textbox", { name: "问题" });
    await interaction.type(input, "有哪些老师研究机器学习？");
    await interaction.click(screen.getByRole("button", { name: "发送问题" }));

    const link = (await screen.findByText("示例教师主页")).closest("a");
    expect(link?.getAttribute("href")).toBe(teacher.profile_url);
    expect(screen.getByText(/采集于/)).toBeTruthy();
  });

  it("shows one clean source card per teacher without inline citation links", async () => {
    const api = fakeApi({
      ask: vi.fn().mockResolvedValue({
        status: "answered",
        route: "rag",
        answer: "信息学院兰剑的资料。[c1] 其他段落。[c2] 人工智能学院兰剑的资料。[c3]",
        teacher_ids: ["info_teacher", "ai_teacher"],
        citations: [
          { citation_id: "c1", teacher_id: "info_teacher", source_url: "https://example.edu.cn/lanjian", title: "兰剑 · 基本信息", excerpt: "# 教师：兰剑 ## 基本信息 - 教师编号：da85391eee626e660fc42fd83 - 姓名：兰剑", fetched_at: teacher.fetched_at, source_type: "teacher" },
          { citation_id: "c2", teacher_id: "info_teacher", source_url: "https://example.edu.cn/lanjian", title: "兰剑 · 科研方向", excerpt: "研究机器人。", fetched_at: teacher.fetched_at, source_type: "teacher" },
          { citation_id: "c3", teacher_id: "ai_teacher", source_url: "https://example.edu.cn/lanjian", title: "兰剑 · 基本信息", excerpt: "教师编号：T046UU36 学院：人工智能学院", fetched_at: teacher.fetched_at, source_type: "teacher" },
        ],
      }),
    });
    const interaction = userEvent.setup();
    const { container } = render(<App api={api} />);
    await interaction.type(await screen.findByRole("textbox", { name: "问题" }), "兰剑的资料");
    await interaction.click(screen.getByRole("button", { name: "发送问题" }));

    await screen.findByText("来源 2 条");
    const cards = container.querySelectorAll(".source-card");
    expect(cards).toHaveLength(2);
    expect(screen.queryByText(/教师编号/)).toBeNull();
    expect(screen.queryByText(/^c\d+$/)).toBeNull();
    expect(screen.queryByRole("link", { name: "查看参考来源" })).toBeNull();
    expect(container.querySelector(".answer-text")?.textContent).toBe("信息学院兰剑的资料。 其他段落。 人工智能学院兰剑的资料。");
    for (const card of cards) {
      expect(card.textContent).not.toContain("#");
      expect(card.getAttribute("href")).toBe("https://example.edu.cn/lanjian");
    }
  });

  async function signIn(interaction: ReturnType<typeof userEvent.setup>, password = "FixturePassword!46") {
    await interaction.type(await screen.findByRole("textbox", { name: "用户名" }), "admin");
    await interaction.type(screen.getByLabelText("密码"), password);
    await interaction.click(screen.getByRole("button", { name: "登录" }));
  }

  it("shows the account form and signs in without leaving the page", async () => {
    const api = fakeApi({
      currentUser: vi.fn().mockRejectedValue(new ApiError("请先登录", 401, "UNAUTHENTICATED")),
    });
    const interaction = userEvent.setup();

    render(<App api={api} />);
    await signIn(interaction);

    expect(api.login).toHaveBeenCalledWith("admin", "FixturePassword!46");
    // 登录成功后直接进主界面，不再有整页跳转。
    expect(await screen.findByRole("textbox", { name: "问题" })).toBeTruthy();
  });

  it("keeps the typed username and shows the error when credentials are rejected", async () => {
    const api = fakeApi({
      currentUser: vi.fn().mockRejectedValue(new ApiError("请先登录", 401, "UNAUTHENTICATED")),
      login: vi.fn().mockRejectedValue(new ApiError("用户名或密码不正确", 400, "BAD_CREDENTIALS")),
    });
    const interaction = userEvent.setup();

    render(<App api={api} />);
    await signIn(interaction, "wrong-password");

    expect((await screen.findByRole("alert")).textContent).toBe("用户名或密码不正确");
    // 登录失败不能切 loading 态：切了就卸载表单，用户刚打的字全没了。
    expect((screen.getByRole("textbox", { name: "用户名" }) as HTMLInputElement).value).toBe("admin");
  });

  it("shows the CAS entry only when the deployment enables it", async () => {
    const api = fakeApi({
      currentUser: vi.fn().mockRejectedValue(new ApiError("请先登录", 401, "UNAUTHENTICATED")),
      authMethods: vi.fn().mockResolvedValue({ password: true, cas: true }),
    });
    const interaction = userEvent.setup();

    render(<App api={api} />);
    const cas = await screen.findByRole("button", { name: /统一身份认证/ });
    await interaction.click(cas);

    expect(api.loginWithCAS).toHaveBeenCalledTimes(1);
  });

  it("warns while the account still uses the initial password", async () => {
    render(<App api={fakeApi({
      currentUser: vi.fn().mockResolvedValue({ ...user, must_change_password: true }),
    })} />);

    expect(await screen.findByText(/管理员分配的初始密码/)).toBeTruthy();
  });

  it("changes the password from the header and returns to the login screen", async () => {
    const changePassword = vi.fn().mockResolvedValue(undefined);
    const interaction = userEvent.setup();
    render(<App api={fakeApi({ changePassword })} />);

    await interaction.click(await screen.findByRole("button", { name: "修改密码" }));
    const dialog = await screen.findByRole("dialog", { name: "修改密码" });
    await interaction.type(within(dialog).getByLabelText("当前密码"), "FixturePassword!46");
    await interaction.type(within(dialog).getByLabelText("新密码"), "NewPass@2026");
    await interaction.type(within(dialog).getByLabelText("确认新密码"), "NewPass@2026");
    await interaction.click(within(dialog).getByRole("button", { name: "确认修改" }));

    expect(changePassword).toHaveBeenCalledWith("FixturePassword!46", "NewPass@2026");
    // 服务端改密后作废了会话，前端必须跟着回登录页。
    expect(await screen.findByRole("button", { name: "登录" })).toBeTruthy();
    expect(screen.getByRole("alert").textContent).toBe("密码已修改，请用新密码重新登录。");
  });

  it("submits one question and renders its cited answer", async () => {
    const api = fakeApi();
    const interaction = userEvent.setup();
    render(<App api={api} />);

    const input = await screen.findByRole("textbox", { name: "问题" });
    const send = screen.getByRole("button", { name: "发送问题" }) as HTMLButtonElement;
    expect(send.disabled).toBe(true);

    await interaction.type(input, "有哪些老师研究机器学习？");
    await interaction.click(send);

    expect(await screen.findByText(/示例教师研究机器学习/)).toBeTruthy();
    expect(screen.getByRole("link", { name: /示例教师主页/ }).getAttribute("href")).toBe(
      teacher.profile_url,
    );
    // 新的一轮刻意**不传** turn_index：序号交给服务端分配。
    // 传一个前端算出来的值，万一服务端少了一轮（上一轮落库被丢），
    // 这个值就越界，用户会收到一个和他操作无关的 400。
    expect(api.ask).toHaveBeenCalledWith(
      { question: "有哪些老师研究机器学习？", conversation_id: "cnv_test", client_turn_id: expect.any(String) },
      expect.anything(),
    );
  });

  it("renders the insufficient-evidence result as a business outcome", async () => {
    const api = fakeApi({
      ask: vi.fn().mockResolvedValue({
        status: "insufficient_evidence",
        answer: "现有公开资料不足以回答。",
        teacher_ids: [],
        citations: [],
      }),
    });
    const interaction = userEvent.setup();
    render(<App api={api} />);

    await interaction.type(await screen.findByRole("textbox", { name: "问题" }), "量子引力方向");
    await interaction.click(screen.getByRole("button", { name: "发送问题" }));

    expect(await screen.findByText("证据不足")).toBeTruthy();
    expect(screen.getByText("现有公开资料不足以回答。")).toBeTruthy();
  });

  it("uses Enter to submit, Shift+Enter to break lines, and keeps multiple turns", async () => {
    const secondAnswer = { ...answered, answer: "第二轮回答。[c1]" };
    const ask = vi.fn().mockResolvedValueOnce(answered).mockResolvedValueOnce(secondAnswer);
    const api = fakeApi({ ask });
    const interaction = userEvent.setup();
    render(<App api={api} />);

    const input = await screen.findByRole("textbox", { name: "问题" });
    await interaction.type(input, "第一轮");
    await interaction.keyboard("{Shift>}{Enter}{/Shift}");
    expect((input as HTMLTextAreaElement).value).toContain("第一轮\n");
    await interaction.type(input, "补充");
    await interaction.keyboard("{Enter}");
    expect(screen.getAllByText(/第一轮/).some((node) => node.textContent === "第一轮\n补充")).toBe(true);

    await interaction.type(input, "第二轮");
    await interaction.keyboard("{Enter}");
    expect(await screen.findByText("第二轮回答。")).toBeTruthy();
    expect(ask).toHaveBeenCalledTimes(2);
  });

  it("keeps every turn of one conversation under the same server-side conversation", async () => {
    const secondAnswer = { ...answered, answer: "第二轮回答。[c1]" };
    const ask = vi.fn().mockResolvedValueOnce(answered).mockResolvedValueOnce(secondAnswer);
    const api = fakeApi({ ask });
    const interaction = userEvent.setup();
    render(<App api={api} />);

    const input = await screen.findByRole("textbox", { name: "问题" });

    await interaction.type(input, "有哪些老师研究机器学习");
    await interaction.keyboard("{Enter}");
    expect(await screen.findByText("示例教师研究机器学习。")).toBeTruthy();

    await interaction.type(input, "他们的邮箱分别是什么");
    await interaction.keyboard("{Enter}");
    await waitFor(() => expect(ask).toHaveBeenCalledTimes(2));

    const first = ask.mock.calls[0][0] as AskRequest;
    const second = ask.mock.calls[1][0] as AskRequest;

    // 两轮挂在同一个服务端会话下，追问才有上文可用 ——
    // 上文现在由服务端从库里取（消解"他们"指的是谁），前端只负责把 id 传下去。
    expect(first.conversation_id).toBe("cnv_test");
    expect(second.conversation_id).toBe("cnv_test");
    expect(second.question).toBe("他们的邮箱分别是什么");

    // 关键：请求体里不该再有 history。
    // 带 conversation_id 时服务端会把它整个丢掉，所以它是个死字段 ——
    // 而"能靠请求体影响上文"本身就是那个要堵住的入口，不该留在前端代码里。
    expect(first.history).toBeUndefined();
    expect(second.history).toBeUndefined();
  });

  it("searches the directory and opens an accessible teacher drawer", async () => {
    const api = fakeApi();
    const interaction = userEvent.setup();
    render(<App api={api} />);

    await interaction.click(await screen.findByRole("button", { name: /教师目录/ }));
    const search = await screen.findByPlaceholderText("搜索姓名或研究方向");
    await interaction.type(search, "机器学习");
    await interaction.click(screen.getByRole("button", { name: "检索" }));

    await waitFor(() => {
      expect(api.listTeachers).toHaveBeenLastCalledWith({
        q: "机器学习",
        college: "",
        page: 1,
        page_size: 8,
      });
    });

    await interaction.click(await screen.findByRole("button", { name: /示例教师/ }));
    const dialog = await screen.findByRole("dialog", { name: "示例教师" });
    expect(dialog).toBeTruthy();
    expect(screen.getByRole("link", { name: "teacher@example.edu.cn" })).toBeTruthy();

    fireEvent.keyDown(document, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("shows the list page instead of a fake homepage link when profile_url is null", async () => {
    // 化工有 58 位教师只有学院名单页来源：既不能显示"查看教师主页"，也不能编造网址。
    const listOnly: Teacher = {
      ...teacher,
      teacher_id: "teacher_listonly",
      name: "名单页教师",
      profile_url: null,
      source_url: "https://chem.lzu.edu.cn/teacher/cid/116.html",
      source_level: "list_only",
    };
    const api = fakeApi({
      listTeachers: vi.fn().mockResolvedValue({ items: [listOnly], page: 1, page_size: 8, total: 1 }),
      getTeacher: vi.fn().mockResolvedValue(listOnly),
    });
    const interaction = userEvent.setup();
    render(<App api={api} />);

    await interaction.click(await screen.findByRole("button", { name: /教师目录/ }));
    await interaction.click(await screen.findByRole("button", { name: /名单页教师/ }));
    const dialog = await screen.findByRole("dialog", { name: "名单页教师" });
    expect(dialog).toBeTruthy();

    // 不得出现"查看教师主页"
    expect(screen.queryByRole("link", { name: /查看教师主页/ })).toBeNull();
    // 改为指向名单来源页，并说明暂无个人主页
    expect(screen.getByText(/该教师暂无个人主页/)).toBeTruthy();
    const listLink = screen.getByRole("link", { name: /查看学院名单页/ }) as HTMLAnchorElement;
    expect(listLink.getAttribute("href")).toBe("https://chem.lzu.edu.cn/teacher/cid/116.html");
  });

  it("keeps messages, draft and college across navigation, and resets only for a new conversation", async () => {
    const api = fakeApi();
    const interaction = userEvent.setup();
    render(<App api={api} />);
    const input = await screen.findByRole("textbox", { name: "问题" });
    await interaction.click(screen.getByRole("button", { name: /有哪些老师研究机器学习/ }));
    expect((input as HTMLTextAreaElement).value).toBe("有哪些老师研究机器学习？");
    expect(api.ask).not.toHaveBeenCalled();
    await screen.findByRole("option", { name: teacher.college });
    await interaction.selectOptions(screen.getByLabelText("学院范围"), teacher.college);
    await interaction.click(screen.getByRole("button", { name: "发送问题" }));
    await screen.findByText("示例教师研究机器学习。");
    await interaction.type(input, "下一条草稿");
    await interaction.click(screen.getByRole("button", { name: "教师目录" }));
    expect(screen.queryByRole("textbox", { name: "问题" })).toBeNull();
    await interaction.click(screen.getByRole("button", { name: "找教师" }));
    expect(screen.getByText("示例教师研究机器学习。")).toBeTruthy();
    expect((screen.getByRole("textbox", { name: "问题" }) as HTMLTextAreaElement).value).toBe("下一条草稿");
    expect((screen.getByLabelText("学院范围") as HTMLSelectElement).value).toBe(teacher.college);
    await interaction.click(screen.getByRole("button", { name: /新对话/ }));
    expect(screen.queryByText("示例教师研究机器学习。")).toBeNull();
    expect((input as HTMLTextAreaElement).value).toBe("");
    expect((screen.getByLabelText("学院范围") as HTMLSelectElement).value).toBe("");
  });

  it("blocks duplicate sends and resets while pending, keeps the next draft, and finishes while hidden", async () => {
    let resolveAnswer!: (answer: Answer) => void;
    const ask = vi.fn(() => new Promise<Answer>((resolve) => { resolveAnswer = resolve; }));
    const interaction = userEvent.setup();
    render(<App api={fakeApi({ ask })} />);
    const input = await screen.findByRole("textbox", { name: "问题" });
    await interaction.type(input, "第一条{Enter}");
    expect(screen.getByRole("status").textContent).toContain("思考中");
    expect((screen.getByRole("button", { name: /新对话/ }) as HTMLButtonElement).disabled).toBe(true);
    await interaction.type(input, "下一条草稿{Enter}");
    expect(ask).toHaveBeenCalledTimes(1);
    expect((screen.getByRole("button", { name: "发送问题" }) as HTMLButtonElement).disabled).toBe(true);
    await interaction.click(screen.getByRole("button", { name: "教师目录" }));
    await act(async () => { resolveAnswer(answered); });
    await interaction.click(screen.getByRole("button", { name: "找教师" }));
    expect(screen.getByText("示例教师研究机器学习。")).toBeTruthy();
    expect((input as HTMLTextAreaElement).value).toBe("下一条草稿");
    expect((screen.getByRole("button", { name: "发送问题" }) as HTMLButtonElement).disabled).toBe(false);
  });

  it("keeps one 思考中 indicator from request to first token, then streams deltas", async () => {
    let handlers: AskStreamHandlers | undefined;
    let resolveAnswer!: (answer: Answer) => void;
    const ask = vi.fn((_request: AskRequest, streamHandlers?: AskStreamHandlers) => {
      handlers = streamHandlers;
      return new Promise<Answer>((resolve) => { resolveAnswer = resolve; });
    });
    const interaction = userEvent.setup();
    render(<App api={fakeApi({ ask })} />);

    await interaction.type(await screen.findByRole("textbox", { name: "问题" }), "谁研究机器学习{Enter}");

    // 请求刚发出：检索与生成对用户是同一个等待过程，只该有一个提示
    expect(screen.getByRole("status").textContent).toContain("思考中");

    // start 只表示检索结束，不该再切一次文案（切换会让转圈动画闪断）
    await act(async () => { handlers?.onStart?.("rag"); });
    expect(screen.getByRole("status").textContent).toContain("思考中");

    await act(async () => { handlers?.onDelta?.("示例教师研究"); });
    expect(screen.getByText("示例教师研究")).toBeTruthy();
    expect(screen.queryByRole("status")).toBeNull();

    await act(async () => { handlers?.onDelta?.("机器学习。[c1]"); });
    expect(screen.getByText("示例教师研究机器学习。")).toBeTruthy();

    // done 到达后临时文本整体让位给权威答案，来源标记变为可跳转链接。
    await act(async () => { resolveAnswer(answered); });
    expect(screen.queryByText("正在生成…")).toBeNull();
    expect(screen.getByText("示例教师研究机器学习。")).toBeTruthy();
    expect(screen.queryByRole("link", { name: "查看参考来源" })).toBeNull();
  });

  it("supports cross-delta markdown streaming and renders properly closed bold text", async () => {
    let handlers: AskStreamHandlers | undefined;
    let resolveAnswer!: (answer: Answer) => void;
    const ask = vi.fn((_request: AskRequest, streamHandlers?: AskStreamHandlers) => {
      handlers = streamHandlers;
      return new Promise<Answer>((resolve) => { resolveAnswer = resolve; });
    });
    const interaction = userEvent.setup();
    const { container } = render(<App api={fakeApi({ ask })} />);

    await interaction.type(await screen.findByRole("textbox", { name: "问题" }), "谁是水土保持专家{Enter}");

    // delta 1: 收到未闭合的前缀 "**巩"
    await act(async () => { handlers?.onDelta?.("**巩"); });
    expect(container.textContent).toContain("**巩");
    expect(container.querySelector(".streaming strong")).toBeNull();

    // delta 2: 收到闭合的后缀 "杰** 是教授。[c1]"
    await act(async () => { handlers?.onDelta?.("杰** 是教授。[c1]"); });
    const streamingStrong = container.querySelector(".streaming strong");
    expect(streamingStrong).not.toBeNull();
    expect(streamingStrong?.textContent).toBe("巩杰");
    expect(container.querySelector(".streaming")?.textContent).toContain("巩杰 是教授。");
    expect(container.querySelector(".streaming")?.textContent).not.toContain("c1");

    // done: 权威答案返回
    await act(async () => {
      resolveAnswer({
        status: "answered",
        route: "rag",
        answer: "**巩杰** 是教授。[c1]",
        teacher_ids: [teacher.teacher_id],
        citations: [
          {
            citation_id: "c1",
            teacher_id: teacher.teacher_id,
            source_url: teacher.source_url,
            title: "巩杰教授主页",
            excerpt: "研究水土保持。",
            fetched_at: teacher.fetched_at,
          },
        ],
      });
    });

    const finalStrong = container.querySelector(".answer-block:not(.streaming) strong");
    expect(finalStrong?.textContent).toBe("巩杰");
    expect(container.querySelector(".answer-block:not(.streaming)")?.textContent).toContain("巩杰 是教授。");
  });

  it("renders markdown formatting when loading stored conversation history", async () => {
    const api = fakeApi({
      listConversations: vi.fn().mockResolvedValue([storedConversation({ turn_count: 1 })]),
      getConversation: vi.fn().mockResolvedValue(storedDetail({
        turns: [
          storedTurn({
            question: "水土保持专家是谁？",
            answer: {
              status: "answered",
              route: "rag",
              answer: "推荐 **巩杰** 教授，详情见下文列表：\n\n- **方向**：水土保持与生态\n- **学院**：资源环境学院[c1]",
              teacher_ids: [teacher.teacher_id],
              citations: [
                {
                  citation_id: "c1",
                  teacher_id: teacher.teacher_id,
                  source_url: teacher.source_url,
                  title: "教师主页",
                  excerpt: "研究方向：水土保持",
                  fetched_at: teacher.fetched_at,
                },
              ],
            },
          }),
        ],
      })),
    });
    const interaction = userEvent.setup();
    const { container } = render(<App api={api} />);

    // 打开历史会话抽屉并点击进入
    await openHistory(interaction);
    await interaction.click(await screen.findByRole("button", { name: "打开对话「机器学习的老师」" }));

    await screen.findByText("巩杰");
    const strongs = container.querySelectorAll(".answer-text strong");
    const strongTexts = Array.from(strongs).map((s) => s.textContent);
    expect(strongTexts).toContain("巩杰");
    expect(strongTexts).toContain("方向");
    expect(strongTexts).toContain("学院");
    expect(container.querySelector(".answer-text ul")).not.toBeNull();
    expect(container.querySelector(".answer-text")?.textContent).not.toContain("c1");
  });

  it("discards the partial text when the stream fails", async () => {
    let handlers: AskStreamHandlers | undefined;
    let rejectAnswer!: (error: unknown) => void;
    const ask = vi.fn((_request: AskRequest, streamHandlers?: AskStreamHandlers) => {
      handlers = streamHandlers;
      return new Promise<Answer>((_resolve, reject) => { rejectAnswer = reject; });
    });
    const interaction = userEvent.setup();
    render(<App api={fakeApi({ ask })} />);

    await interaction.type(await screen.findByRole("textbox", { name: "问题" }), "会失败的问题{Enter}");
    await act(async () => { handlers?.onDelta?.("写到一半"); });
    expect(screen.getByText("写到一半")).toBeTruthy();

    await act(async () => {
      rejectAnswer(new ApiError("上游超时", 504, "UPSTREAM_TIMEOUT", "req_fail"));
    });
    expect(screen.queryByText("写到一半")).toBeNull();
    expect(screen.getByRole("alert").textContent).toContain("上游超时");
  });

  it("shows how long to wait when the server rate-limits the user", async () => {
    // 服务端超限返回 429 + Retry-After，前端要把等待秒数讲清楚，
    // 否则用户只会看到"请求过于频繁"然后不停地重试。
    const ask = vi.fn().mockRejectedValue(
      new ApiError("请求过于频繁", 429, "RATE_LIMITED", "req_rate", 30),
    );
    const interaction = userEvent.setup();
    render(<App api={fakeApi({ ask })} />);

    await interaction.type(await screen.findByRole("textbox", { name: "问题" }), "问得太快了{Enter}");

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("请求过于频繁");
    expect(alert.textContent).toContain("请在 30 秒后重试");
    // 仍然要给出重试入口
    expect(within(alert).getByRole("button", { name: "重新尝试" })).toBeTruthy();
  });

  it("retries the failed turn with its original college and preserves later messages and draft", async () => {
    let resolveRetry!: (answer: Answer) => void;
    const ask = vi.fn()
      .mockRejectedValueOnce(new ApiError("稍后再试", 504, "UPSTREAM_TIMEOUT", "req_retry"))
      .mockResolvedValueOnce({ ...answered, answer: "后续回答。[c1]" })
      .mockImplementationOnce(() => new Promise<Answer>((resolve) => { resolveRetry = resolve; }));
    const interaction = userEvent.setup();
    render(<App api={fakeApi({ ask })} />);
    const input = await screen.findByRole("textbox", { name: "问题" });
    await screen.findByRole("option", { name: teacher.college });
    await interaction.selectOptions(screen.getByLabelText("学院范围"), teacher.college);
    await interaction.type(input, "原始问题{Enter}");
    await screen.findByRole("alert");
    await interaction.selectOptions(screen.getByLabelText("学院范围"), "");
    await interaction.type(input, "后续问题{Enter}");
    await screen.findByText("后续回答。");
    await interaction.type(input, "保留草稿");
    await interaction.click(screen.getByRole("button", { name: "重新尝试" }));
    const originalTurnId = ask.mock.calls[0][0].client_turn_id;
    const laterTurnId = ask.mock.calls[1][0].client_turn_id;
    expect(originalTurnId).toEqual(expect.any(String));
    expect(laterTurnId).toEqual(expect.any(String));
    expect(originalTurnId).not.toBe(laterTurnId);
    expect(ask).toHaveBeenLastCalledWith(
      {
        question: "原始问题",
        conversation_id: "cnv_test",
        // 未入库的原轮次应补在后续已保存的轮次之前。
        client_turn_id: originalTurnId,
        before_client_turn_id: laterTurnId,
        filters: { college: teacher.college },
      },
      expect.anything(),
    );
    const firstTurn = screen.getByText("原始问题").closest(".conversation-turn") as HTMLElement;
    expect(within(firstTurn).getByRole("status")).toBeTruthy();
    expect(screen.getByText("后续回答。")).toBeTruthy();
    expect((input as HTMLTextAreaElement).value).toBe("保留草稿");
    await act(async () => { resolveRetry(answered); });
    expect(screen.getAllByRole("heading", { name: "你的问题" })).toHaveLength(2);
    expect(screen.queryByRole("link", { name: "查看参考来源" })).toBeNull();
    const sourceCards = document.querySelectorAll(".source-card");
    expect(sourceCards).toHaveLength(2);
    expect(new Set(Array.from(sourceCards, (card) => card.id)).size).toBe(2);
  });

  it("does not submit while confirming Chinese composition or when the question is blank", async () => {
    const api = fakeApi();
    render(<App api={api} />);
    const input = await screen.findByRole("textbox", { name: "问题" });
    fireEvent.change(input, { target: { value: "研究方向" } });
    fireEvent.keyDown(input, { key: "Enter", isComposing: true });
    expect(api.ask).not.toHaveBeenCalled();
    fireEvent.change(input, { target: { value: "  \n " } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(api.ask).not.toHaveBeenCalled();
    expect(input.getAttribute("maxlength")).toBe("500");
  });

  it("does not pull readers away from older messages when a response arrives", async () => {
    let resolveAnswer!: (answer: Answer) => void;
    const ask = vi.fn(() => new Promise<Answer>((resolve) => { resolveAnswer = resolve; }));
    const interaction = userEvent.setup();
    render(<App api={fakeApi({ ask })} />);
    await interaction.type(await screen.findByRole("textbox", { name: "问题" }), "滚动测试{Enter}");
    const messages = screen.getByRole("region", { name: "对话消息" });
    Object.defineProperties(messages, { scrollHeight: { value: 2000 }, clientHeight: { value: 500 } });
    messages.scrollTop = 120;
    fireEvent.scroll(messages);
    await act(async () => { resolveAnswer(answered); });
    expect(messages.scrollTop).toBe(120);
    await interaction.click(screen.getByRole("button", { name: /回到最新/ }));
    expect(messages.scrollTop).toBe(2000);
    expect(screen.queryByRole("button", { name: /回到最新/ })).toBeNull();
  });

  it("clears the conversation after logging out and back in", async () => {
    const api = fakeApi();
    const interaction = userEvent.setup();
    render(<App api={api} />);
    await interaction.type(await screen.findByRole("textbox", { name: "问题" }), "退出前的问题{Enter}");
    await screen.findByText("示例教师研究机器学习。");
    await interaction.click(screen.getByRole("button", { name: "退出登录" }));
    await signIn(interaction);
    await screen.findByRole("textbox", { name: "问题" });
    expect(screen.queryByText("退出前的问题")).toBeNull();
    expect(screen.queryByText("示例教师研究机器学习。")).toBeNull();
  });

  /** 打开侧边栏。它关着的时候只有这一个按钮叫"历史对话"。 */
  async function openHistory(interaction: ReturnType<typeof userEvent.setup>) {
    await interaction.click(await screen.findByRole("button", { name: "历史对话" }));
  }

  it("lists document conversations even before their first question", async () => {
    const api = fakeApi({
      listConversations: vi.fn().mockResolvedValue([
        storedConversation(),
        // 上传文档会先建会话，尚未提问也要能从这里重新打开。
        storedConversation({ conversation_id: "cnv_empty", title: "", turn_count: 0 }),
      ]),
    });
    const interaction = userEvent.setup();
    render(<App api={api} />);

    await openHistory(interaction);

    expect(await screen.findByRole("button", { name: "打开对话「机器学习的老师」" })).toBeTruthy();
    expect(screen.getByText(/3 条/)).toBeTruthy();
    expect(screen.getByText("（无标题）")).toBeTruthy();
  });

  it("filters the history list locally instead of refetching per keystroke", async () => {
    const listConversations = vi.fn().mockResolvedValue([
      storedConversation(),
      storedConversation({ conversation_id: "cnv_b", title: "知识图谱方向" }),
    ]);
    const interaction = userEvent.setup();
    render(<App api={fakeApi({ listConversations })} />);

    await openHistory(interaction);
    await screen.findByRole("button", { name: "打开对话「知识图谱方向」" });

    await interaction.type(screen.getByRole("searchbox", { name: "搜索历史对话" }), "知识");

    expect(screen.getByRole("button", { name: "打开对话「知识图谱方向」" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "打开对话「机器学习的老师」" })).toBeNull();
    // 本地过滤：列表明明已经在手里，不该为每个按键发一次请求。
    expect(listConversations).toHaveBeenCalledTimes(1);
  });

  it("renames a conversation from the sidebar, submitting exactly once", async () => {
    const renameConversation = vi.fn().mockResolvedValue(undefined);
    const interaction = userEvent.setup();
    render(<App api={fakeApi({
      listConversations: vi.fn().mockResolvedValue([storedConversation()]),
      renameConversation,
    })} />);

    await openHistory(interaction);
    await interaction.click(await screen.findByRole("button", { name: "重命名对话「机器学习的老师」" }));

    const field = screen.getByRole("textbox", { name: "重命名对话「机器学习的老师」" });
    await interaction.clear(field);
    await interaction.type(field, "改过的标题{Enter}");

    await waitFor(() => expect(renameConversation).toHaveBeenCalledWith("cnv_a", "改过的标题"));
    // 回车与失焦都通向提交，防重的那道必须挡住第二次 ——
    // 不然同一次编辑会发两个 PATCH。
    expect(renameConversation).toHaveBeenCalledTimes(1);
    expect(await screen.findByRole("button", { name: "打开对话「改过的标题」" })).toBeTruthy();
  });

  it("does not send a rename request when the title is unchanged or blank", async () => {
    const renameConversation = vi.fn().mockResolvedValue(undefined);
    const interaction = userEvent.setup();
    render(<App api={fakeApi({
      listConversations: vi.fn().mockResolvedValue([storedConversation()]),
      renameConversation,
    })} />);

    await openHistory(interaction);
    await interaction.click(await screen.findByRole("button", { name: "重命名对话「机器学习的老师」" }));
    // 点开又原样回车，是最常见的操作 —— 不该发一个必然失败的请求。
    await interaction.keyboard("{Enter}");

    await waitFor(() => expect(screen.queryByRole("textbox", { name: /重命名对话/ })).toBeNull());
    expect(renameConversation).not.toHaveBeenCalled();
  });

  it("opens a stored conversation and folds failed and pending turns into error rows", async () => {
    const api = fakeApi({
      listConversations: vi.fn().mockResolvedValue([storedConversation({ turn_count: 3 })]),
      getConversation: vi.fn().mockResolvedValue(storedDetail({
        turn_count: 3,
        turns: [
          storedTurn(),
          storedTurn({
            question: "第二问",
            answer: {
              status: "failed",
              route: "rag",
              answer: "",
              teacher_ids: [],
              citations: [],
            },
            error: "上游模型过载",
          }),
          // pending 只会在服务端进程于生成途中被杀时残留。
          // 它没有正文，绝不能渲染成一个空回答 —— 那看起来像模型答了个寂寞。
          storedTurn({
            question: "第三问",
            answer: { status: "pending", route: "", answer: "", teacher_ids: [], citations: [] },
          }),
        ],
      })),
    });
    const interaction = userEvent.setup();
    render(<App api={api} />);

    await openHistory(interaction);
    await interaction.click(await screen.findByRole("button", { name: "打开对话「机器学习的老师」" }));

    expect(await screen.findByText("存过的回答。")).toBeTruthy();
    // 三问都在：一轮都不该被吞掉。
    expect(screen.getAllByRole("heading", { name: "你的问题" })).toHaveLength(3);

    const alerts = screen.getAllByRole("alert");
    expect(alerts).toHaveLength(2);
    expect(alerts[0].textContent).toContain("上游模型过载");
    expect(alerts[1].textContent).toContain("没有完成");
  });

  it("deletes a conversation and clears the view when it was the open one", async () => {
    const deleteConversation = vi.fn().mockResolvedValue(undefined);
    const api = fakeApi({
      listConversations: vi.fn().mockResolvedValue([storedConversation({ turn_count: 1 })]),
      getConversation: vi.fn().mockResolvedValue(storedDetail()),
      deleteConversation,
    });
    const interaction = userEvent.setup();
    render(<App api={api} />);

    await openHistory(interaction);
    await interaction.click(await screen.findByRole("button", { name: "打开对话「机器学习的老师」" }));
    expect(await screen.findByText("存过的回答。")).toBeTruthy();

    await openHistory(interaction);
    await interaction.click(await screen.findByRole("button", { name: "删除对话「机器学习的老师」" }));

    await waitFor(() => expect(deleteConversation).toHaveBeenCalledWith("cnv_a"));
    // 删掉的正是当前这段 → 退回空白会话，不能把已删的内容继续摆在屏幕上。
    expect(screen.queryByText("存过的回答。")).toBeNull();
  });

  it("refreshes the list when the conversation was deleted somewhere else", async () => {
    const listConversations = vi.fn()
      .mockResolvedValueOnce([storedConversation()])
      .mockResolvedValueOnce([]);
    const api = fakeApi({
      listConversations,
      getConversation: vi.fn().mockRejectedValue(
        new ApiError("会话不存在", 404, "CONVERSATION_NOT_FOUND", "req_gone"),
      ),
    });
    const interaction = userEvent.setup();
    render(<App api={api} />);

    await openHistory(interaction);
    await interaction.click(await screen.findByRole("button", { name: "打开对话「机器学习的老师」" }));

    // 侧边栏**不能**在这时候关掉：关了用户就什么都看不到，
    // 只会觉得"点了历史、抽屉消失、什么都没发生"。
    const notice = await screen.findByRole("alert");
    expect(notice.textContent).toContain("已不存在");

    await waitFor(() => expect(listConversations).toHaveBeenCalledTimes(2));
    expect(screen.queryByRole("button", { name: "打开对话「机器学习的老师」" })).toBeNull();
  });

  it("only creates a server-side conversation when the first question is asked", async () => {
    const createConversation = vi.fn().mockResolvedValue(storedConversation({
      conversation_id: "cnv_new",
      title: "",
      turn_count: 0,
    }));
    const api = fakeApi({ createConversation });
    const interaction = userEvent.setup();
    render(<App api={api} />);

    const input = await screen.findByRole("textbox", { name: "问题" });

    // 懒创建：点「新对话」不在服务端建会话。用户点一下又改主意是常态，
    // 每点一次就在库里留一行，纯属噪声。
    await interaction.click(screen.getByRole("button", { name: /新对话/ }));
    expect(createConversation).not.toHaveBeenCalled();

    await interaction.type(input, "第一个问题{Enter}");
    await screen.findByText("示例教师研究机器学习。");

    expect(createConversation).toHaveBeenCalledTimes(1);
    expect(api.ask).toHaveBeenCalledWith(
      expect.objectContaining({ conversation_id: "cnv_new" }),
      expect.anything(),
    );
  });
});

it("keeps the five workbenches in the main navigation and the directory separate", async () => {
  const interaction = userEvent.setup();
  const api = fakeApi({
    recommendTeam: vi.fn(), searchProjects: vi.fn(), generateProposal: vi.fn(), searchChannels: vi.fn(),
  });
  render(<App api={api} />);
  const nav = await screen.findByRole("navigation", { name: "主要导航" });
  expect(within(nav).getAllByRole("button").map(button => button.textContent))
    .toEqual(["找教师", "组团队", "接项目", "拟方案", "拓渠道"]);
  expect(screen.getByRole("heading", { name: "科研匹配协同智能体" })).toBeTruthy();
  const ask = within(nav).getByRole("button", { name: "找教师" });
  const directory = screen.getByRole("button", { name: "教师目录" });
  expect(ask.getAttribute("aria-current")).toBe("page");
  await interaction.click(directory);
  expect(directory.getAttribute("aria-current")).toBe("page");
  expect(ask.hasAttribute("aria-current")).toBe(false);
  expect(document.title).toBe("教师目录 · 科研匹配协同智能体");
  await interaction.click(ask);
  expect(screen.getByRole("heading", { name: "找教师" })).toBeTruthy();
  expect(document.title).toBe("找教师 · 科研匹配协同智能体");
});

it("opens the channel search from the authenticated navigation", async () => {
  const searchChannels = vi.fn().mockResolvedValue({ companies: [], warnings: [] });
  const browser = userEvent.setup();
  render(<App api={fakeApi({ searchChannels })} />);

  await browser.click(await screen.findByRole("button", { name: "拓渠道" }));
  await browser.type(await screen.findByLabelText("研究方向或领域"), "分布式光纤传感中试");
  await browser.click(screen.getByRole("button", { name: "查找合作企业" }));

  expect(await screen.findByText("本次未找到与该研究方向相关的企业。")).toBeTruthy();
  expect(searchChannels).toHaveBeenCalledTimes(1);
});
