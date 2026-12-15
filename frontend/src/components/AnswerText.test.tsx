import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { AnswerText, cleanCitationMarks } from "./AnswerText";

describe("AnswerText", () => {
  it("renders bold teacher names properly without raw asterisks", () => {
    const { container } = render(<AnswerText text="**巩杰** 教授长期从事水土保持与生态修复研究。" />);
    const strong = container.querySelector("strong");
    expect(strong).not.toBeNull();
    expect(strong?.textContent).toBe("巩杰");
    expect(container.textContent).toContain("巩杰 教授长期从事水土保持与生态修复研究。");
    expect(container.textContent).not.toContain("**巩杰**");
  });

  it("leaves ordinary text untouched without arbitrarily bolding teacher names", () => {
    const { container } = render(<AnswerText text="兰剑 老师在信息科学与工程学院任教。" />);
    expect(container.querySelector("strong")).toBeNull();
    expect(container.textContent).toBe("兰剑 老师在信息科学与工程学院任教。");
  });

  it("renders unordered and ordered lists", () => {
    const markdown = `- **张老师**：机器学习
- **李老师**：量子物理

1. 第一步：明确合作方向
2. 第二步：联系学院主责人`;
    const { container } = render(<AnswerText text={markdown} />);
    const ul = container.querySelector("ul");
    const ol = container.querySelector("ol");
    expect(ul).not.toBeNull();
    expect(ol).not.toBeNull();
    const ulItems = ul?.querySelectorAll("li");
    const olItems = ol?.querySelectorAll("li");
    expect(ulItems).toHaveLength(2);
    expect(olItems).toHaveLength(2);
    expect(ulItems?.[0].querySelector("strong")?.textContent).toBe("张老师");
  });

  it("renders GFM tables with horizontal scroll wrapper", () => {
    const tableMarkdown = `| 教师姓名 | 学院 | 研究方向 |
| --- | --- | --- |
| **巩杰**[c1] | 资源环境学院 | 水土保持 |
| **兰剑**[c2] | 信息科学与工程学院 | 机器人控制 |`;
    const { container } = render(<AnswerText text={tableMarkdown} />);
    const wrapper = container.querySelector(".markdown-table-wrapper");
    expect(wrapper).not.toBeNull();
    const table = wrapper?.querySelector("table");
    expect(table).not.toBeNull();
    const headers = table?.querySelectorAll("th");
    expect(headers).toHaveLength(3);
    const cells = table?.querySelectorAll("td");
    expect(cells).toHaveLength(6);
    expect(table?.querySelector("strong")?.textContent).toBe("巩杰");
    expect(table?.textContent).not.toContain("[c1]");
  });

  it("renders external links safely with target blank and rel noreferrer", () => {
    const { container } = render(<AnswerText text="详情可查阅 [兰州大学官网](https://www.lzu.edu.cn) 获取通知。" />);
    const link = container.querySelector("a");
    expect(link).not.toBeNull();
    expect(link?.getAttribute("href")).toBe("https://www.lzu.edu.cn");
    expect(link?.getAttribute("target")).toBe("_blank");
    expect(link?.getAttribute("rel")).toBe("noreferrer");
    expect(link?.textContent).toBe("兰州大学官网");
  });

  it("renders blockquotes with citation styles", () => {
    const { container } = render(<AnswerText text="> 引用内容：以国家重点实验室成果为准。" />);
    const blockquote = container.querySelector("blockquote");
    expect(blockquote).not.toBeNull();
    expect(blockquote?.textContent).toContain("引用内容：以国家重点实验室成果为准。");
  });

  it("renders inline code and code blocks while preserving literal asterisks", () => {
    const codeMarkdown = "行内代码 `*args, **kwargs` 以及公式 `a * b * c`。\n\n```python\ndef calculate(*args, **kwargs):\n    # 乘法运算\n    return args[0] * kwargs['weight']\n```";
    const { container } = render(<AnswerText text={codeMarkdown} />);
    const inlineCode = container.querySelector(":not(pre) > code");
    expect(inlineCode).not.toBeNull();
    expect(inlineCode?.textContent).toBe("*args, **kwargs");

    const pre = container.querySelector("pre");
    expect(pre).not.toBeNull();
    const codeBlock = pre?.querySelector("code");
    expect(codeBlock?.textContent).toContain("def calculate(*args, **kwargs):");
    expect(codeBlock?.textContent).toContain("return args[0] * kwargs['weight']");
    // 确保代码中的星号未被解析为加粗标签
    expect(pre?.querySelector("strong")).toBeNull();
  });

  it("hides internal citations without breaking markdown formatting", () => {
    const cases = [
      {
        input: "**巩杰**[c1] 是资环院教授。",
        expectedBold: "巩杰",
        expectedText: "巩杰 是资环院教授。",
      },
      {
        input: "**巩杰[c1]** 是资环院教授。",
        expectedBold: "巩杰",
        expectedText: "巩杰 是资环院教授。",
      },
      {
        input: "**巩杰 [c1]** 是资环院教授。",
        expectedBold: "巩杰",
        expectedText: "巩杰 是资环院教授。",
      },
      {
        input: "**[c1]巩杰** 是资环院教授。",
        expectedBold: "巩杰",
        expectedText: "巩杰 是资环院教授。",
      },
      {
        input: "推荐教师包括 **李文**【c1】 与 **王华**［c2］。",
        expectedBold: "李文",
        expectedText: "推荐教师包括 李文 与 王华。",
      },
    ];

    for (const c of cases) {
      const { container } = render(<AnswerText text={c.input} />);
      const strong = container.querySelector("strong");
      expect(strong?.textContent).toBe(c.expectedBold);
      expect(container.textContent).not.toContain("c1");
      expect(container.textContent).not.toContain("c2");
      expect(container.textContent).toContain(c.expectedText);
    }
  });

  it("handles streaming accumulated markdown across deltas and correctly closes", () => {
    // 模拟流式增量逐步接收：
    // delta 1: "**巩"
    const { rerender, container } = render(<AnswerText text="**巩" isStreaming />);
    expect(container.textContent).toBe("**巩");
    expect(container.querySelector("strong")).toBeNull();

    // delta 2: "杰**" (完整累计为 "**巩杰**")
    rerender(<AnswerText text="**巩杰**" isStreaming />);
    expect(container.querySelector("strong")?.textContent).toBe("巩杰");
    expect(container.textContent).toBe("巩杰");

    // delta 3: 结尾出现流式未闭合引用 "[c"
    rerender(<AnswerText text="**巩杰** 是教授。[c" isStreaming />);
    expect(container.textContent).toBe("巩杰 是教授。");
    expect(container.textContent).not.toContain("[c");

    // delta 4: 完整引用到达并流式结束
    rerender(<AnswerText text="**巩杰** 是教授。[c1]" isStreaming={false} />);
    expect(container.textContent).toBe("巩杰 是教授。");
    expect(container.querySelector("strong")?.textContent).toBe("巩杰");
  });

  it("safely escapes raw HTML and does not execute scripts", () => {
    const malicious = "<script>window.__xss = true;</script><img src=x onerror=\"window.__xss=true\" />测试正文";
    const { container } = render(<AnswerText text={malicious} />);
    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector("img")).toBeNull();
    expect(container.textContent).toContain("测试正文");
  });

  it("uses a block-level div container rather than nesting blocks in a paragraph", () => {
    const { container } = render(<AnswerText text={"### 标题\n\n段落内容"} />);
    const root = container.firstElementChild;
    expect(root?.tagName.toLowerCase()).toBe("div");
    expect(root?.classList.contains("answer-text")).toBe(true);
    expect(root?.querySelector("h3")).not.toBeNull();
    expect(root?.querySelector("p")).not.toBeNull();
  });
});

describe("cleanCitationMarks helper", () => {
  it("cleans empty or undefined input gracefully", () => {
    expect(cleanCitationMarks("")).toBe("");
  });

  it("hides trailing partial citation in streaming mode", () => {
    expect(cleanCitationMarks("正文[c", true)).toBe("正文");
    expect(cleanCitationMarks("正文[c12", true)).toBe("正文");
    expect(cleanCitationMarks("正文[c12]", true)).toBe("正文");
    expect(cleanCitationMarks("正文[c12]", false)).toBe("正文");
    // 非引用括号保留
    expect(cleanCitationMarks("数组 a[index]", true)).toBe("数组 a[index]");
  });
});
