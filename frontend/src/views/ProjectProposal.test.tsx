import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { ProposalView } from "./ProposalView";
import { App } from "../App";
import { createMockApiClient } from "../api/mock";
import type { ApiClient, ProjectCard, ProjectQuery, ProposalContent, ProposalDetail, ConfirmOutline, PlanInput, ProposalInput } from "../api/types";
import { downloadProposalDocx } from "../utils/proposalDocx";

vi.mock("../utils/proposalDocx", () => ({ downloadProposalDocx: vi.fn() }));

afterEach(() => { window.history.replaceState(null, "", "/"); });

const project: ProjectCard = {
  project_id: "storage-guide", kind: "program_guide", title: "面向智能储能的技术攻关指南", organization: "科研项目主管部门",
  summary: "围绕储能控制和系统验证。", tags: ["智能储能"], conditions: ["申报须核对依托单位条件。"],
  source_title: "项目原文", source_url: "https://example.test/guide", source_excerpt: "研究方向包括储能控制。",
  source_revision: 2, published_at: null, closes_at: null, status: "review", saved: false, matched_terms: ["智能储能"],
};

it("opens a bookmarked project as a draft, then exports the saved edit", async () => {
  const api: ApiClient = createMockApiClient();
  let bookmarked = false;
  let last: ProposalDetail;
  const searchProjects = vi.fn(async (query: ProjectQuery, _clientTurnId?: string) => {
    const items = !query.saved_only || bookmarked ? [{ ...project, saved: bookmarked }] : [];
    return { items, total: items.length, saved_count: Number(bookmarked) };
  });
  const setProjectBookmark = vi.fn(async (_id: string, saved: boolean) => { bookmarked = saved; });
  let inputs: ProposalInput;
  const planProposal = vi.fn(async (_id: string, body: PlanInput) => {
    const {requested_titles, previous_token, base_revision, ...values} = body;
    inputs = values;
    return { inputs, base_revision, outline_token:"plan", attachments: [], sections: [{title:"待编辑标题", point:""}] };
  });
  const generateProposal = vi.fn(async (conversationId: string, body: ConfirmOutline) => {
    const detail: ProposalDetail = {
      conversation_id: conversationId, current_revision: 1,
      versions: [{ revision: 1, base_revision: 0, kind: "generated", became_current: true, created_at: "2026-12-01" }],
      draft: {
        revision: 1, title: "智能储能合作讨论稿", inputs, attachments: [],
        sections: body.sections.map((part, index) => ({
          section_id: "s"+(index+1), heading:part.title, markdown:part.title+"内容。", evidence_ids:["P1"],
        })),
        sources: [{ evidence_id: "P1", title: project.source_title, excerpt: project.source_excerpt,
          url: project.source_url, attachment_id: null, source_revision: project.source_revision }],
      },
    };
    last = detail;
    return detail;
  });
  const saveProposal = vi.fn(async (_id: string, body: ProposalContent & { base_revision: number }) => {
    const { base_revision, ...content } = body;
    last = {
      ...last, current_revision: 2,
      versions: [{ revision: 2, base_revision, kind: "edited", became_current: true, created_at: "2026-12-01" }, ...last.versions],
      draft: { ...last.draft!, ...content, revision: 2 },
    };
    return last;
  });
  const getProposal = vi.fn(async () => last);
  Object.assign(api, { searchProjects, setProjectBookmark, planProposal, generateProposal, saveProposal, getProposal });
  const user = userEvent.setup();
  render(<App api={api} />);

  await user.click(await screen.findByRole("button", { name: "接项目" }));
  const query = await screen.findByRole("searchbox", { name: "研究方向或项目关键词" });
  await user.type(query, "智能储能");
  await user.click(screen.getByRole("button", { name: "匹配项目" }));
  await waitFor(() => expect(searchProjects).toHaveBeenCalledWith(expect.objectContaining({ q: "智能储能" }), expect.any(String)));
  await user.click(await screen.findByRole("button", { name: "加入备选" }));
  expect(setProjectBookmark).toHaveBeenCalledWith(project.project_id, true);
  await user.click(await screen.findByRole("button", { name: "项目备选（1）" }));
  await waitFor(() => expect(searchProjects).toHaveBeenCalledWith(expect.objectContaining({ saved_only: true }), undefined));
  expect(searchProjects.mock.calls.filter(([, turnId]) => turnId)).toHaveLength(1);
  await user.click(await screen.findByRole("button", { name: "针对这个项目拟方案" }));
  expect(await screen.findByText("已带入项目")).toBeTruthy();

  await user.click(screen.getByRole("button", { name: "拟定大纲" }));
  expect(await screen.findByDisplayValue("待编辑标题")).toBeTruthy();
  expect(generateProposal).not.toHaveBeenCalled();
  fireEvent.change(screen.getByLabelText("第 1 章标题"), { target:{value:"合作背景与需求"} });
  await user.click(screen.getByRole("button", { name:"确认大纲，生成正文" }));
  await screen.findByRole("heading", { name: "智能储能合作讨论稿" });
  expect(planProposal.mock.calls[0][1]).toEqual(expect.objectContaining({ project_id: project.project_id, project_revision: 2 }));
  await user.click(screen.getByRole("button", { name: "编辑正文" }));
  fireEvent.change(screen.getByRole("textbox", { name: "合作背景与需求正文" }), { target: { value: "用户补充了储能验收范围。" } });
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
  try {
    await user.click(screen.getByRole("button", { name: "接项目" }));
    await user.click(await screen.findByRole("button", { name: "针对这个项目拟方案" }));
    expect(confirm).toHaveBeenCalledOnce();
    await user.click(screen.getByRole("button", { name: "拟方案" }));
    expect(await screen.findByDisplayValue("用户补充了储能验收范围。")).toBeTruthy();
  } finally {
    confirm.mockRestore();
  }
  await user.click(screen.getByRole("button", { name: "保存正文" }));
  await screen.findByText("用户补充了储能验收范围。");
  await user.click(screen.getByRole("button", { name: "导出 Word" }));
  expect(downloadProposalDocx).toHaveBeenCalledWith(expect.objectContaining({ revision: 2, sections: expect.arrayContaining([
    expect.objectContaining({ markdown: "用户补充了储能验收范围。" }),
  ]) }));
}, 10_000);

it("shows real draft text before completion and discards an interrupted preview", async () => {
  const api = createMockApiClient();
  api.planProposal = async (_id, inputs) => ({inputs,base_revision:0, outline_token:"plan",attachments:[],
    sections:[{title:"自选章",point:""}]});
  let fail!: (error: Error) => void;
  api.generateProposal = vi.fn<NonNullable<ApiClient["generateProposal"]>>(async (_id, _body, stream) => {
    stream!.onStage("generate");
    stream!.onDelta("s1", "这段文字", true);
    stream!.onDelta("s1", "正在生成", false);
    return new Promise<ProposalDetail>((_, reject) => { fail = reject; });
  });
  render(<ProposalView api={api} project={project} onUnauthorized={vi.fn()} />);
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "拟定大纲" }));
  await user.click(await screen.findByRole("button", { name: "确认大纲，生成正文" }));
  expect(await screen.findByText("这段文字正在生成")).toBeTruthy();
  expect(screen.getByRole("button", { name: "导出 Word" })).toHaveProperty("disabled", true);
  await act(async () => { fail(new Error("本次测试模拟连接中断")); });
  expect(await screen.findByText("本次测试模拟连接中断")).toBeTruthy();
  expect(screen.queryByText("这段文字正在生成")).toBeNull();
});

it("restores a pending outline on refresh and saves reordered chapters without generating", async () => {
  window.history.replaceState(null, "", "/?section=proposal&proposal_id=pending-01");
  const api = createMockApiClient();
  const outline = {
    outline_token: "first", base_revision: 0, attachments: [],
    inputs: { brief: "联合研究需求", partner: "", college: "", writing_requirements: "",
      project_id: null, project_revision: null, attachment_ids: [] },
    sections: [{ title: "研究任务", point: "列出任务" }, { title: "合作条件", point: "列出条件" }],
  };
  api.getProposal = vi.fn(async () => ({
    conversation_id: "pending-01", current_revision: 0, versions: [], draft: null, outline,
  }));
  api.saveOutline = vi.fn<NonNullable<ApiClient["saveOutline"]>>(async (_id, edit) => ({
    ...outline, sections: edit.sections, outline_token: "second",
  }));
  api.generateProposal = vi.fn();
  render(<ProposalView api={api} onUnauthorized={vi.fn()} />);
  expect(await screen.findByDisplayValue("研究任务")).toBeTruthy();
  const user = userEvent.setup();
  await user.click(screen.getAllByRole("button", { name: "上移" })[1]);
  await user.click(screen.getByRole("button", { name: "保存大纲" }));
  expect(api.saveOutline).toHaveBeenCalledWith("pending-01", {
    outline_token: "first", sections: [outline.sections[1], outline.sections[0]],
  });
  expect(api.generateProposal).not.toHaveBeenCalled();
});
