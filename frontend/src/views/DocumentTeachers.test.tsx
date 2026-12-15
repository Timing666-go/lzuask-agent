import { fireEvent, render, screen, within } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import type { ApiClient } from "../api/types";
import { DocumentTeachers } from "./DocumentTeachers";

function setup() {
  const api = {
    uploadAttachment: vi.fn().mockResolvedValue({ attachment_id: "doc", ready: true, status: "ready", filename: "指南.txt" }),
    teacherSource: vi.fn().mockResolvedValue({ sections: ["研究土壤治理和植被监测，开展水质检测。", "\n\n## 后续任务\n\n探索绿色能源。"] }),
    teacherNotes: vi.fn().mockResolvedValueOnce({
      page: 1, pages: 2, text: "研究土壤治理和植被监测，开展水质检测。",
      notes: [
        { quote: "土壤治理", teachers: [{ name: "甲教授", teacher_id: "t1", college: "环境学院", evidence: "污染土壤治理" }] },
        { quote: "植被监测", teachers: [] },
        { quote: "水质检测", teachers: [{ name: "乙教授", teacher_id: "t2", college: "环境学院", evidence: " " }] },
      ],
    }).mockResolvedValue({ page: 2, pages: 2, text: "\n\n## 后续任务\n\n探索绿色能源。", notes: [] }),
    getTeacher: vi.fn().mockResolvedValue({ name: "甲教授", research_interests: "污染修复" }),
  };
  render(<DocumentTeachers api={api as unknown as ApiClient} onUnauthorized={vi.fn()} />);
  return api;
}

it("connects source text and notes, shows the teacher profile and reuses pages", async () => {
  const api = setup();
  fireEvent.click(screen.getByText(/试用示例/));
  const paper = await screen.findByRole("article");
  expect(await within(paper).findByRole("heading", { name: "后续任务" })).toBeTruthy();
  expect(screen.queryByText("下一段")).toBeNull();
  const notes = screen.getByRole("complementary");
  await within(notes).findByText("土壤治理");
  expect(api.teacherNotes).toHaveBeenCalledWith("doc", 1);
  expect(paper.textContent).toContain("植被监测，开展水质检测");
  expect(within(paper).queryByRole("button", { name: /植被监测|水质检测/ })).toBeNull();
  expect(within(notes).queryByText(/植被监测|水质检测|乙教授/)).toBeNull();
  expect(within(notes).getByText("1 项任务")).toBeTruthy();
  fireEvent.click(within(notes).getByText("土壤治理"));
  expect(within(paper).getByText("土壤治理").getAttribute("aria-pressed")).toBe("true");
  fireEvent.click(screen.getByText("甲教授"));
  await screen.findByText("污染修复");
  fireEvent.click(screen.getByText("关闭"));
  fireEvent.click(screen.getByText("标注全文"));
  await screen.findByText("已完成全文标注");
  expect(api.teacherNotes).toHaveBeenCalledTimes(2);
  fireEvent.click(screen.getByText("＋ 新文档"));
  expect(screen.queryByText(/污染土壤治理/)).toBeNull();
});

it.each(["选择", "拖放"])("支持通过%s上传 PDF 并生成批注", async method => {
  const api = setup();
  const input = screen.getByLabelText("选择项目文档");
  expect(input.getAttribute("accept")?.split(",")).toContain(".pdf");
  const file = new File(["%PDF-1.7"], "项目指南.PDF", { type: "application/pdf" });
  if (method === "选择") fireEvent.change(input, { target: { files: [file] } });
  else fireEvent.drop(input, { dataTransfer: { files: [file] } });
  await screen.findByText("甲教授");
  expect(api.uploadAttachment).toHaveBeenCalledWith(file, undefined, true);
  expect(api.teacherNotes).toHaveBeenCalledWith("doc", 1);
});

it("rejects unsupported formats before upload", () => {
  const api = setup();
  fireEvent.change(screen.getByLabelText("选择项目文档"), { target: { files: [new File([""], "指南.pdf.zip")] } });
  expect(screen.getByRole("alert").textContent).toContain("请选择 PDF");
  expect(api.uploadAttachment).not.toHaveBeenCalled();
});

it("搜索、恢复和删除已归档的文档批注，无需重新调用模型", async () => {
  const entry = { attachment_id: "old", filename: "生态指南.pdf", last_page: 1, ready: true,
    expired: true, status: "ready", updated_at: "2026-12-10T12:00:00Z" };
  const api = {
    teacherHistory: vi.fn().mockResolvedValue({ items: [entry] }),
    savedTeacherNotes: vi.fn().mockResolvedValue({
      1: { text: "研究植被变化", page: 1, pages: 4, notes: [{ quote: "植被变化", teachers: [] }] },
    }),
    removeTeacherHistory: vi.fn().mockImplementation(async () => {
      api.teacherHistory.mockResolvedValue({ items: [] });
    }),
    teacherNotes: vi.fn(),
  };
  render(<DocumentTeachers api={api as unknown as ApiClient} onUnauthorized={vi.fn()} />);
  fireEvent.click(screen.getByRole("button", { name: "文档历史" }));
  const history = within(await screen.findByRole("dialog", { name: "文档历史" }));
  await history.findByText(entry.filename);
  const search = history.getByRole("searchbox");
  fireEvent.change(search, { target: { value: "电池" } });
  expect(history.queryByText(entry.filename)).toBeNull();
  fireEvent.change(search, { target: { value: "生态" } });
  fireEvent.click(history.getByText(entry.filename));
  const paper = await screen.findByRole("article");
  await within(paper).findByText("研究植被变化");
  expect(within(paper).queryByRole("button", { name: "植被变化" })).toBeNull();
  expect(screen.getByText("已分析内容中暂无有档案依据的教师推荐。")).toBeTruthy();
  expect(api.savedTeacherNotes).toHaveBeenCalledWith("old");
  expect(api.teacherNotes).not.toHaveBeenCalled();
  expect(screen.queryByText("下一段")).toBeNull();
  expect(screen.queryByRole("dialog")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "文档历史" }));
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
  fireEvent.click(await screen.findByLabelText("删除 生态指南.pdf"));
  await screen.findByText("暂无文档记录");
  expect(api.removeTeacherHistory).toHaveBeenCalledWith("old");
  expect(screen.queryByRole("article")).toBeNull();
  confirm.mockRestore();
});

it("在批注中搜索档案依据，点回原文时恢复全部，不重复请求", async () => {
  const api = setup();
  fireEvent.click(screen.getByText(/试用示例/));
  const input = await screen.findByRole("searchbox", { name: "搜索批注" });
  fireEvent.change(input, { target: { value: "污染" } });
  expect(screen.getByText("甲教授")).toBeTruthy();
  fireEvent.change(input, { target: { value: "其他学院" } });
  expect(screen.queryByText("甲教授")).toBeNull();
  expect(screen.getByText("清除搜索")).toBeTruthy();
  fireEvent.click(within(screen.getByRole("article")).getByText("土壤治理"));
  expect(screen.getByText("甲教授")).toBeTruthy();
  expect((input as HTMLInputElement).value).toBe("");
  expect(api.teacherNotes).toHaveBeenCalledTimes(1);
});

it("空文档结束加载，允许重试", async () => {
  const api = setup();
  api.teacherSource.mockResolvedValueOnce({ sections: [] });
  fireEvent.click(screen.getByText(/试用示例/));
  expect((await screen.findByRole("alert")).textContent).toContain("没有提取到");
  fireEvent.click(screen.getByText("重试"));
  await screen.findByText("甲教授");
});

it("按原文顺序切换批注，按教师筛选后保留原编号", async () => {
  const api = setup();
  api.teacherNotes.mockReset().mockResolvedValue({
    page: 1, pages: 2, text: "研究土壤治理和植被监测，开展水质检测。",
    notes: [
      { quote: "土壤治理", teachers: [{ name: "甲教授", teacher_id: "t1", college: "环境学院", evidence: "土壤治理" }] },
      { quote: "水质检测", teachers: [{ name: "乙教授", teacher_id: "t2", college: "水利学院", evidence: "水质分析" }] },
    ],
  });
  fireEvent.click(screen.getByText(/试用示例/));
  fireEvent.click(await screen.findByLabelText("下一条批注"));
  const paper = within(screen.getByRole("article"));
  expect(paper.getByText("水质检测").getAttribute("aria-pressed")).toBe("true");
  fireEvent.click(screen.getByLabelText("上一条批注"));
  expect(paper.getByText("土壤治理").getAttribute("aria-pressed")).toBe("true");
  fireEvent.change(screen.getByLabelText("搜索批注"), { target: { value: "乙教授" } });
  expect(screen.queryByText("甲教授")).toBeNull();
  expect(within(screen.getByRole("complementary")).getByText("2")).toBeTruthy();
});
