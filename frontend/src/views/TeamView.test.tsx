import { fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import type { ApiClient, TeamMember, TeamPlan, TeamRecommendRequest, TeamStreamOptions } from "../api/types";
import { TeamView } from "./TeamView";

const teamConversation = { conversation_id: "conv_team", module: "team" };

it("requests the chosen number of plans and switches between teacher lists", async () => {
  const roles = [{ role_id: 1, name: "存储架构", task: "负责系统设计", query: "存储系统" }];
  const first: TeamMember = {
    role_id: 1, teacher_id: "teacher-1", name: "陈老师", college: "信息科学与工程学院",
    title: null, role: "存储架构", evidence_quote: "研究方向为存储系统。", reason: "有存储研究经验。",
    source_url: "https://example.test/teacher-1",
  };
  const second = { ...first, teacher_id: "teacher-2", name: "许老师" };
  const response: TeamPlan = {
    status: "ok", state: { college: null, topic: "智能存储", count: 1, last_recommended_ids: ["teacher-1"] },
    roles, members: [first], gaps: [], note: "", simulated: false,
    plans: [{ members: [first], gaps: [], note: "" }, { members: [second], gaps: [], note: "" }],
  };
  const stream = vi.fn(async (_request: TeamRecommendRequest, options: TeamStreamOptions) => {
    options.onProgress({ kind: "planned", roles });
    return response;
  });
  const createConversation = vi.fn().mockResolvedValue(teamConversation);
  const uploadAttachment = vi.fn().mockResolvedValue({
    attachment_id: "att_brief", filename: "任务书.md", status: "parsing", ready: false,
  });
  const getAttachment = vi.fn().mockResolvedValue({
    attachment_id: "att_brief", filename: "任务书.md", status: "ready", ready: true,
  });
  const uploadImage = vi.fn().mockResolvedValue({
    image_id: "img_roles", filename: "分工图.png", url: "/api/v1/images/img_roles",
  });
  const api = { createConversation, uploadAttachment, getAttachment, uploadImage,
    recommendTeam: vi.fn(), recommendTeamStream: stream } as unknown as ApiClient;
  const user = userEvent.setup();
  render(<TeamView api={api} colleges={[]} onUnauthorized={vi.fn()} />);

  const planCount = screen.getByRole("combobox", { name: "方案数量" }) as HTMLSelectElement;
  expect(planCount.value).toBe("3");
  expect(Array.from(planCount.options, option => option.value)).toEqual(["1", "2", "3", "4", "5"]);
  expect(screen.queryByRole("combobox", { name: "推荐人数" })).toBeNull();
  await user.selectOptions(planCount, "5");
  await user.type(screen.getByRole("textbox", { name: "项目需求" }), "研究智能存储，推荐一位老师");
  const document = new File(["已有存储架构"], "任务书.md", { type: "text/markdown" });
  const image = new File(["png"], "分工图.png", { type: "image/png" });
  fireEvent.drop(screen.getByRole("region", { name: "组团队" }), {
    dataTransfer: { types: ["Files"], files: [document, image] },
  });
  await screen.findByText("解析中");
  expect((screen.getByRole("button", { name: "生成团队方案" }) as HTMLButtonElement).disabled).toBeTruthy();
  await screen.findByText("已就绪", {}, { timeout: 3500 });
  expect(createConversation).toHaveBeenCalledOnce();
  expect(createConversation).toHaveBeenCalledWith("", "team");
  expect(uploadAttachment).toHaveBeenCalledWith(document, "conv_team");
  expect(uploadImage).toHaveBeenCalledWith(image);
  expect(screen.getByText(/已有分工和想补哪些方向/)).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "生成团队方案" }));

  await screen.findByText("陈老师");
  expect(stream.mock.calls[0][0]).toEqual({
    requirement: "研究智能存储，推荐一位老师", plan_count: 5, college: null, existing_capabilities: "",
    conversation_id: "conv_team", client_turn_id: expect.any(String), attachment_ids: ["att_brief"], image_ids: ["img_roles"],
  });
  expect(screen.getByRole("button", { name: /组队过程/ }).getAttribute("aria-expanded")).toBe("false");
  expect(screen.getByText(/共 2 套/)).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "方案 2" }));
  const roster = screen.getByRole("list", { name: "当前方案的岗位和成员" });
  expect(within(roster).getByText("许老师")).toBeTruthy();
  expect(within(roster).queryByText("陈老师")).toBeNull();
});

it("keeps the team error inside the request form", async () => {
  const api = {
    createConversation: vi.fn().mockResolvedValue(teamConversation),
    recommendTeam: vi.fn().mockRejectedValue(new Error("教师查证暂时不可用。")),
  } as unknown as ApiClient;
  const user = userEvent.setup();
  render(<TeamView api={api} colleges={[]} onUnauthorized={vi.fn()} />);

  await user.type(screen.getByRole("textbox", { name: "项目需求" }), "智能存储");
  await user.click(screen.getByRole("button", { name: "生成团队方案" }));

  const alert = await screen.findByRole("alert");
  expect(alert.textContent).toBe("教师查证暂时不可用。");
  expect(alert.closest("form")).toBeTruthy();
  expect(alert.className).toBe("rm-team-error");
  const calls = vi.mocked(api.recommendTeam!).mock.calls;
  const submit = screen.getByRole("button", { name: "生成团队方案" });
  await user.click(submit);
  await screen.findByRole("alert");
  expect(calls[1][0].client_turn_id).toBe(calls[0][0].client_turn_id);
  await user.type(screen.getByRole("textbox", { name: "项目需求" }), "优化");
  await user.click(submit);
  await screen.findByRole("alert");
  expect(calls[2][0].client_turn_id).not.toBe(calls[0][0].client_turn_id);
});

it("anchors history to the shared workspace and restores keyboard focus on close", async () => {
  const api = { listConversations: vi.fn().mockResolvedValue([]) } as unknown as ApiClient;
  const user = userEvent.setup();
  render(<TeamView api={api} colleges={[]} onUnauthorized={vi.fn()} />);

  const workspace = screen.getByRole("region", { name: "组团队" });
  const trigger = within(workspace).getByRole("button", { name: "历史对话" });
  expect(screen.getByRole("textbox", { name: "项目需求" }).closest(".workflow-content")).toBeTruthy();
  await user.click(trigger);
  const dialog = screen.getByRole("dialog", { name: "历史对话" });
  await within(dialog).findByText("暂无历史对话。");
  expect(dialog.closest(".history-layer")?.parentElement).toBe(workspace);
  expect(document.activeElement).toBe(within(dialog).getByRole("button", { name: "关闭历史对话" }));

  await user.tab({ shift: true });
  expect(document.activeElement).toBe(within(dialog).getByRole("button", { name: /开启新对话/ }));
  await user.keyboard("{Escape}");
  expect(screen.queryByRole("dialog", { name: "历史对话" })).toBeNull();
  expect(document.activeElement).toBe(trigger);
});
