import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import type { ApiClient, ChannelSearchResult } from "../api/types";
import { ChannelView } from "./ChannelView";

it("reopens a legacy result and displays a company list on the next search", async () => {
  const result: ChannelSearchResult = {
    warnings: [],
    leads: [{
      area: "industry",
      title: "循环回收业务",
      status: "review",
      company_name: "广东邦普循环科技有限公司",
      parent_group: "宁德时代",
      parent_evidence_url: "https://www.catl.com/solution/recycling/",
      parent_evidence_quote: "依托子公司广东邦普",
      fit: "发布动力电池回收和材料再生业务。",
      suggestion: "可讨论再生材料的中试验证。",
      deadline_quote: "",
      note: "核心风险项有记录，请复核。",
      evidence: {
        title: "循环回收业务",
        url: "https://www.catl.com/solution/recycling/",
        kind: "search_excerpt",
        project_number: "",
        quote: "依托子公司广东邦普",
        published_at: "",
      },
      verification: {
        name: "广东邦普循环科技有限公司",
        credit_code: "91440600000000000A",
        registration_status: "在业",
        business_products: [],
        risk_status: "flagged",
        risk_items: ["经营异常"],
        checked_at: null,
        note: "",
      },
    }],
  };
  const conversation = {
    conversation_id: "conv_channel", module: "channel", title: "电池回收合作",
    created_at: "2026-12-09T03:00:00Z", updated_at: "2026-12-09T03:30:00Z", turn_count: 1,
  };
  const searchChannels = vi.fn().mockResolvedValue({
    warnings: [],
    companies: [{
      company_name: "广东邦普循环科技有限公司", parent_group: "宁德时代",
      business_scope: "动力电池回收和材料再生", research_need: "征集低温再生工艺联合攻关方案",
      sources: [{ title: "循环回收业务", url: "https://www.catl.com/solution/recycling/" }],
    }],
  });
  const createConversation = vi.fn().mockResolvedValue(conversation);
  const listConversations = vi.fn().mockResolvedValue([conversation]);
  const getConversation = vi.fn().mockResolvedValue({
    ...conversation, turns: [{
      turn_id: 1, question: "动力电池回收与材料再生", attachments: [], image_urls: [],
      workflow_input: { purpose: "technology_transfer", region: "江苏" }, workflow_result: result,
    }],
  });
  const uploadImage = vi.fn().mockResolvedValue({ image_id: "img_flow", filename: "流程.png", url: "/api/v1/images/img_flow" });
  const api = { searchChannels, createConversation, listConversations, getConversation, uploadImage,
    getActiveAttachment: vi.fn().mockResolvedValue(null) } as unknown as ApiClient;
  const user = userEvent.setup();

  render(<ChannelView api={api} onUnauthorized={vi.fn()} />);
  await user.click(screen.getByRole("button", { name: "历史对话" }));
  const dialog = screen.getByRole("dialog", { name: "历史对话" });
  expect(dialog.closest(".history-layer")?.parentElement).toBe(screen.getByRole("region", { name: "拓渠道" }));
  expect(screen.getByLabelText("研究方向或领域").closest(".workflow-content")).toBeTruthy();
  await user.click(await screen.findByRole("button", { name: /^电池回收合作/ }));
  expect(listConversations).toHaveBeenCalledWith("channel");
  expect((screen.getByLabelText("研究方向或领域") as HTMLTextAreaElement).value).toBe("动力电池回收与材料再生");
  expect((screen.getByLabelText(/合作目的/) as HTMLSelectElement).value).toBe("technology_transfer");
  expect((screen.getByLabelText(/地区/) as HTMLInputElement).value).toBe("江苏");
  const legacy = screen.getByRole("region", { name: "行业企业" });
  expect(within(legacy).getByText("经营异常")).toBeTruthy();
  expect(within(legacy).getByRole("link", { name: "关系出处" }).getAttribute("href")).toBe(
    "https://www.catl.com/solution/recycling/",
  );

  const image = new File(["png"], "流程.png", { type: "image/png" });
  fireEvent.drop(screen.getByRole("region", { name: "拓渠道" }), { dataTransfer: { types: ["Files"], files: [image] } });
  await screen.findByRole("img", { name: "流程.png" });
  expect(uploadImage).toHaveBeenCalledWith(image);
  await user.clear(screen.getByLabelText("研究方向或领域"));
  await user.type(screen.getByLabelText("研究方向或领域"), "再找可以中试的企业");
  await user.click(screen.getByRole("button", { name: "查找合作企业" }));

  await waitFor(() => expect(searchChannels).toHaveBeenCalledTimes(1));
  expect(searchChannels).toHaveBeenCalledWith({
    requirement: "再找可以中试的企业", purpose: "technology_transfer", region: "江苏",
    conversation_id: "conv_channel", client_turn_id: expect.any(String), attachment_ids: [], image_ids: ["img_flow"],
  });
  expect(createConversation).not.toHaveBeenCalled();
  const companies = await screen.findByRole("region", { name: "潜在合作企业" });
  expect(within(companies).getByText("广东邦普循环科技有限公司")).toBeTruthy();
  expect(within(companies).getByText("动力电池回收和材料再生")).toBeTruthy();
  expect(within(companies).getByText("征集低温再生工艺联合攻关方案")).toBeTruthy();
  expect(within(companies).getByRole("link", { name: "循环回收业务" }).getAttribute("href")).toBe(
    "https://www.catl.com/solution/recycling/",
  );
  await user.click(screen.getByRole("button", { name: /新对话/ }));
  expect((screen.getByLabelText("研究方向或领域") as HTMLTextAreaElement).value).toBe("");
});

it("searches for a short research topic without filters and shows missing public details", async () => {
  const searchChannels = vi.fn().mockResolvedValue({
    companies: [{
      company_name: "材料创新公司", business_scope: "电极材料分选服务", research_need: "", parent_group: "", sources: [],
    }],
    warnings: [],
  });
  const api = {
    searchChannels,
    createConversation: vi.fn().mockResolvedValue({ conversation_id: "new_channel" }),
  } as unknown as ApiClient;
  const user = userEvent.setup();

  render(<ChannelView api={api} onUnauthorized={vi.fn()} />);
  await user.type(screen.getByLabelText("研究方向或领域"), "储能");
  await user.click(screen.getByRole("button", { name: "查找合作企业" }));

  const companies = await screen.findByRole("region", { name: "潜在合作企业" });
  expect(searchChannels).toHaveBeenCalledWith(expect.objectContaining({ requirement: "储能", purpose: null, region: "" }));
  expect(within(companies).getByText("暂无公开信息")).toBeTruthy();
  expect(within(companies).queryByRole("link")).toBeNull();
});


it("重新打开失败的渠道任务时沿用原轮次和图片，完成后替换失败记录", async () => {
  const conversation = {
    conversation_id: "conv_retry", module: "channel", title: "重试渠道",
    created_at: "2026-12-09T03:00:00Z", updated_at: "2026-12-09T03:30:00Z", turn_count: 1,
  };
  const input = { requirement: "电池中试", purpose: null, region: "" };
  const searchChannels = vi.fn().mockResolvedValue({ warnings: [], companies: [] });
  const api = {
    searchChannels, listConversations: async () => [conversation], getActiveAttachment: async () => null,
    getConversation: async () => ({ ...conversation, turns: [{
      turn_id: 5, client_turn_id: "retry-key", question: input.requirement, attachments: [],
      image_urls: ["/api/v1/images/img_old"], workflow_input: input, error: "整理超时",
    }] }),
  } as unknown as ApiClient;
  const user = userEvent.setup();
  render(<ChannelView api={api} onUnauthorized={vi.fn()} />);
  await user.click(screen.getByRole("button", { name: "历史对话" }));
  await user.click(await screen.findByRole("button", { name: /^重试渠道/ }));
  await user.click(screen.getByRole("button", { name: "查找合作企业" }));
  await waitFor(() => expect(searchChannels).toHaveBeenCalledWith({
    ...input, conversation_id: "conv_retry", client_turn_id: "retry-key", attachment_ids: [], image_ids: ["img_old"],
  }));
  expect(screen.getByText("本会话记录（1 轮）")).toBeTruthy();
  expect(screen.queryByText("整理超时")).toBeNull();
});
