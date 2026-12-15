import { expect, it, vi } from "vitest";
import { apiClient as api } from "./client";
import { proposalDocx } from "../utils/proposalDocx";

const server = import.meta.env.VITE_PROJECT_TEST_SERVER;

// jsdom 的 fetch 没有浏览器 Cookie 容器。只允许把测试会话交给本轮本机服务。
function connectSession(origin: string) {
  expect(origin).toMatch(/^http:\/\/127\.0\.0\.1:\d+$/);
  const send = globalThis.fetch;
  let cookie = "";
  vi.stubGlobal("fetch", async (path: string, options: RequestInit = {}) => {
    const url = new URL(path, origin);
    expect(url.origin).toBe(origin);
    const headers = new Headers(options.headers);
    if (cookie && options.credentials === "include") headers.set("Cookie", cookie);
    const response = await send(url.href, { ...options, headers, redirect: "error" });
    const updated = response.headers.get("set-cookie");
    if (updated) cookie = updated.split(";")[0];
    return response;
  });
}

it.runIf(server)("从教师查证和项目收藏到组队、企业选择、确认大纲、保存与回读方案", async ({ onTestFinished }) => {
  connectSession(server);
  onTestFinished(() => { vi.unstubAllGlobals(); });
  await expect(api.currentUser()).rejects.toMatchObject({ status: 401 });
  const user = await api.login("test-user", "local-fixture-only");
  expect((await api.currentUser()).user_id).toBe(user.user_id);

  const colleges = (await api.listColleges()).filter(name => name.endsWith("信息科学与工程学院"));
  expect(colleges).toHaveLength(1);
  const college = colleges[0];
  const directory = await api.listTeachers({ college, page: 1, page_size: 1 });
  const teacher = await api.getTeacher(directory.items[0].teacher_id);
  const ask = await api.createConversation("储能研究", "ask");
  const answer = await api.ask({
    question: "请介绍" + teacher.name + "老师的研究方向", conversation_id: ask.conversation_id,
    filters: { teacher_ids: [teacher.teacher_id] }, client_turn_id: crypto.randomUUID(),
  });
  expect(answer.teacher_ids).toEqual([teacher.teacher_id]);
  expect(answer.answer).toContain(teacher.name);

  const query = { q: "智能储能", kind: "program_guide" as const, offset: 0, saved_only: false };
  const project = (await api.searchProjects!(query, crypto.randomUUID())).items[0];
  await api.setProjectBookmark!(project.project_id, true);
  const saved = await api.searchProjects!({ ...query, saved_only: true });
  expect(saved.items.map(item => item.project_id)).toEqual([project.project_id]);

  const team = await api.createConversation("储能项目分工", "team");
  const request = {
    requirement: project.title + "，推荐一位教师做数据分析", college, count: 1, plan_count: 1,
    conversation_id: team.conversation_id, client_turn_id: crypto.randomUUID(),
  };
  const progress: string[] = [];
  const plan = await api.recommendTeamStream!(request, {
    signal: new AbortController().signal, onProgress: step => progress.push(step.kind),
  });
  expect(progress).toContain("validating");
  expect(plan.status).toBe("ok");
  expect(plan.members.map(member => member.teacher_id)).toEqual(answer.teacher_ids);
  expect(plan.members[0].evidence_quote).toBeTruthy();
  expect(await api.recommendTeam!(request)).toEqual(plan);
  expect((await api.getConversation(team.conversation_id)).turns).toHaveLength(1);

  const channel = await api.createConversation("企业对接", "channel");
  const result = await api.searchChannels!({
    requirement: "智能储能与动力电池回收", conversation_id: channel.conversation_id,
    client_turn_id: crypto.randomUUID(), purpose: null, region: "",
  });
  if (!("companies" in result)) throw new Error("新查询应返回企业列表");
  const partner = result.companies.find(item => item.research_need);
  expect(partner?.sources[0].url).toMatch(/^https:\/\//);
  expect((await api.getConversation(channel.conversation_id)).turns[0].workflow_result).toEqual(result);

  const proposal = await api.createConversation("储能合作方案", "proposal");
  const id = proposal.conversation_id;
  const outline = await api.planProposal!(id, {
    project_id: project.project_id, project_revision: project.source_revision, college,
    partner: partner!.company_name, brief: project.title + "，由" + plan.members[0].name + "负责数据分析",
    writing_requirements: partner!.research_need, attachment_ids: [], base_revision: 0,
    requested_titles: ["合作目标", "任务分工"], previous_token: null,
  });
  const confirmed = await api.saveOutline!(id, {
    outline_token: outline.outline_token,
    sections: [outline.sections[0], { title: "任务分工与验收", point: "明确负责人" }],
  });
  const generate = {
    outline_token: confirmed.outline_token, sections: confirmed.sections, client_turn_id: crypto.randomUUID(),
  };
  const generated = await api.generateProposal!(id, generate, {
    signal: new AbortController().signal, onStage: vi.fn(), onDelta: vi.fn(),
  });
  const draft = generated.draft!;
  expect(draft.sections.map(section => section.heading)).toEqual(confirmed.sections.map(section => section.title));
  expect(draft.sources[0].url).toBe(project.source_url);
  expect(draft.inputs.partner).toBe(partner!.company_name);
  expect(draft.inputs.brief).toContain(teacher.name);
  expect((await api.generateProposal!(id, generate)).versions).toHaveLength(1);

  const edit = { base_revision: draft.revision, title: "储能合作修订稿", sections: draft.sections };
  await api.saveProposal!(id, edit);
  await expect(api.saveProposal!(id, edit)).rejects.toMatchObject({ status: 409 });
  const reopened = await api.getProposal!(id);
  expect(reopened.current_revision).toBe(draft.revision + 1);
  expect(reopened.draft?.title).toBe(edit.title);
  expect(proposalDocx(reopened.draft!).size).toBeGreaterThan(0);
  await api.logout();
  await expect(api.getProposal!(id)).rejects.toMatchObject({ status: 401 });
}, 30_000);
