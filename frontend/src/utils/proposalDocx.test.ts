import { expect, it } from "vitest";
import type { ProposalDraft } from "../api/types";
import { proposalDocx } from "./proposalDocx";

function readPackage(blob: Blob): Promise<Map<string, string>> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(reader.error);
    reader.onload = () => {
      const buffer = reader.result as ArrayBuffer;
      const view = new DataView(buffer);
      const decode = new TextDecoder();
      const files = new Map<string, string>();
      let start = 0;
      while (view.getUint32(start, true) === 0x04034b50) {
        const size = view.getUint32(start + 18, true);
        const nameSize = view.getUint16(start + 26, true);
        const name = decode.decode(new Uint8Array(buffer, start + 30, nameSize));
        const dataStart = start + 30 + nameSize;
        files.set(name, decode.decode(new Uint8Array(buffer, dataStart, size)));
        start = dataStart + size;
      }
      resolve(files);
    };
    reader.readAsArrayBuffer(blob);
  });
}

it("writes the saved revision as editable Word paragraphs, lists, and tables", async () => {
  const draft: ProposalDraft = {
    title: "储能项目 & 对接", revision: 4,
    sections: [{ section_id: "s1", heading: "自定义实验分工", evidence_ids: ["P1"], markdown: "**负责团队**\n\n- 先验证工况\n\n| 分工 | 成果 |\n| --- | --- |\n| 算法 | 报告 |" }],
    inputs: { brief: "储能验证", partner: "", college: "", writing_requirements: "", project_id: null, project_revision: null, attachment_ids: [] },
    sources: [{ evidence_id: "P1", title: "依据原文", excerpt: "研究方向", url: "https://example.test/source", attachment_id: null, source_revision: 1 }],
    attachments: [],
  };
  const files = await readPackage(proposalDocx(draft));
  const xml = files.get("word/document.xml");
  expect(xml).toContain("储能项目 &amp; 对接");
  expect(xml).toContain("第 4 版");
  expect(xml).toContain("1. 自定义实验分工");
  expect(xml).not.toContain("责任主体与任务分工");
  expect(xml).toContain("<w:b/>");
  expect(xml).toContain("<w:numPr>");
  expect(xml).toContain("<w:tbl>");
  expect(xml).toContain("https://example.test/source");
  expect(files.get("word/numbering.xml")).toContain("bullet");
});
