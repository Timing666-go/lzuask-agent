import { memo, useMemo } from "react";
import { Fragment, jsx, jsxs } from "react/jsx-runtime";
import { unified } from "unified";
import remarkParse from "remark-parse";
import remarkGfm from "remark-gfm";
import remarkMath from "remark-math";
import remarkRehype from "remark-rehype";
import rehypeRaw from "rehype-raw";
import rehypeSanitize, { defaultSchema } from "rehype-sanitize";
import rehypeKatex from "rehype-katex";
import { toJsxRuntime } from "hast-util-to-jsx-runtime";
import type { Element, ElementContent, Root, RootContent } from "hast";
import "katex/dist/katex.min.css";

const processor = unified()
  .use(remarkParse).use(remarkGfm).use(remarkMath)
  .use(remarkRehype, { allowDangerousHtml: true }).use(rehypeRaw)
  .use(rehypeSanitize, {
    ...defaultSchema,
    attributes: {
      ...defaultSchema.attributes,
      code: [["className", /^language-./, "math-inline", "math-display"]],
    },
  })
  .use(rehypeKatex, { trust: false, maxExpand: 200, maxSize: 10, strict: "ignore" });

export type TextRange = { start: number; end: number; key: string; number: number };

// 一次解析整篇，避免模型分段切断表格、列表或行内格式。位置沿用原始 Markdown 的 UTF-16 偏移。
function parse(text: string) {
  const root = processor.runSync(processor.parse(text));
  const blocks = root.children.filter((item): item is Element => item.type === "element");
  for (const [i, block] of blocks.entries()) {
    if (block.tagName !== "p") continue;
    const raw = text.slice(block.position?.start.offset, block.position?.end.offset).trim();
    if (i === 0 && raw.length < 65 && !/[。！？.!?]$/.test(raw) && blocks.length > 1 &&
        !raw.includes("\n") && !/^[!<]/.test(raw)) block.tagName = "h1";
    if (/^[一二三四五六七八九十]+、.{1,42}$/.test(raw)) block.tagName = "h2";
    if (/^(Figure|Table|Fig\.)\s*\d+|^[图表]\s*\d+/i.test(raw)) block.properties.className = ["dt-caption"];
    if (/<sup>/i.test(raw) && raw.length < 90 && i < 20) block.properties.className = ["dt-author"];
  }
  return root;
}

function decorate(root: Root, ranges: TextRange[], offsets: number[], selected?: string) {
  const seen = new Set<string>();
  let rangeIndex = 0;
  let section = 0;

  function visit(node: RootContent): ElementContent[] {
    if (node.type === "doctype") return [];
    const start = node.position?.start.offset;
    const end = node.position?.end.offset;
    if (node.type === "element") {
      // 文档中的远程图片不发起请求，保留图注和可展开的 OCR 文字。
      if (node.tagName === "img") {
        const alt = String(node.properties.alt || "");
        return alt ? [{ type: "text", value: alt }] : [];
      }
      if (node.tagName === "summary") {
        const label = node.children[0];
        if (label?.type === "text" && /^(image content|图片内容)$/i.test(label.value.trim())) {
          return [{ ...node, children: [{ type: "text", value: "图中文字" }] }];
        }
      }
      const properties = { ...node.properties };
      if (node.tagName === "a") {
        properties.target = "_blank";
        properties.rel = ["noopener", "noreferrer"];
      }
      if (start !== undefined && /^(p|h[1-6]|li|pre|tr|details|blockquote)$/.test(node.tagName)) {
        while (section + 1 < offsets.length && offsets[section + 1] <= start) section++;
        properties.dataSection = section + 1;
      }
      if (node.tagName === "table") {
        return [{ type: "element", tagName: "div", properties: { className: ["dt-table"] },
          children: [{ ...node, children: node.children.flatMap(visit) }] }];
      }
      return [{ ...node, properties, children: node.children.flatMap(visit) }];
    }
    if (node.type !== "text" || start === undefined || end === undefined) return [node];
    while (ranges[rangeIndex]?.end <= start) rangeIndex++;
    const pieces: ElementContent[] = [];
    let cursor = 0;
    for (let i = rangeIndex; i < ranges.length && ranges[i].start < end; i++) {
      const r = ranges[i];
      const left = Math.max(cursor, r.start - start);
      const right = r.end >= end ? node.value.length : Math.min(node.value.length, r.end - start);
      if (right <= left || !node.value.slice(left, right).trim()) continue;
      if (left > cursor) pieces.push({ type: "text", value: node.value.slice(cursor, left) });
      const first = !seen.has(r.key);
      seen.add(r.key);
      pieces.push({
        type: "element", tagName: "mark",
        properties: {
          dataNote: r.key, className: ["dt-mark"], role: "button", tabIndex: first ? 0 : -1,
          ariaPressed: r.key === selected ? "true" : "false",
          ...(first ? { dataNumber: r.number } : {}),
        },
        children: [{ type: "text", value: node.value.slice(left, right) }],
      });
      cursor = right;
    }
    if (!pieces.length) return [node];
    if (cursor < node.value.length) pieces.push({ type: "text", value: node.value.slice(cursor) });
    return pieces;
  }
  return { ...root, children: root.children.flatMap(visit) };
}

export default memo(function DocumentBody({ text, ranges, offsets, selected }: {
  text: string; ranges: TextRange[]; offsets: number[]; selected?: string;
}) {
  const root = useMemo(() => parse(text), [text]);
  return toJsxRuntime(decorate(root, ranges, offsets, selected), { Fragment, jsx, jsxs });
});
