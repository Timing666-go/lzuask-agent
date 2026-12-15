import { memo } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";

/**
 * 清除内部引用标记，如 [c1]、[c2] 等，同时避免破坏 Markdown 语法。
 *
 * 规则：
 * 1. 内部引用编号仅供系统关联来源并在下方展示来源卡片，正文中统一隐藏。
 * 2. 若引用标记位于强调符号内部或边缘（如 `**巩杰 [c1]**`），清理时去除内部多余空格，
 *    避免因闭合符号前留有空白导致 CommonMark 判定右侧强调边界无效。
 * 3. 流式传输过程中，正在接收中的未闭合引用片段（如 `[c`、`[c1`）在尾部暂不展示，
 *    收到闭合标记后再彻底清除，避免界面闪烁或半途显示破损方括号。
 */
export function cleanCitationMarks(text: string, isStreaming = false): string {
  if (!text) return "";
  // 1. 如果内部引用标记位于加粗/斜体闭合符前且带有空格（如 "**巩杰 [c1]**"），连同空格一并清理，避免残留空格破坏 Markdown 强调闭合规则
  let cleaned = text.replace(/(?:\s*[\[【［]c\d+[\]】］])+\s*(?=\*\*|__)/g, "");
  // 2. 清理所有完整的内部引用编号 [c1], [c2], 【c1】, ［c1］ 等
  cleaned = cleaned.replace(/[\[【［]c\d+[\]】］]/g, "");
  // 3. 流式传输中，末尾正在接收的未闭合引用片段（如 "[c", "[c1"）在尾部暂时剥除
  if (isStreaming) {
    cleaned = cleaned.replace(/\s*[\[【［]c\d*$/g, "");
  }
  return cleaned;
}

export interface AnswerTextProps {
  /** 原始回答正文或累计的流式文本 */
  text: string;
  /** 是否处于流式生成状态 */
  isStreaming?: boolean;
  /** 自定义样式类名 */
  className?: string;
}

/**
 * 回答正文渲染组件。
 *
 * 使用 ReactMarkdown + remark-gfm 进行标准安全渲染：
 * - 支持段落、标题、无序/有序列表、引用块、链接、表格与代码块；
 * - 模型返回的加粗语法（如 `**教师姓名**`）渲染为 <strong>，不显示原始星号；
 * - 默认安全渲染，不启用原始 HTML，杜绝 XSS；
 * - 外部使用块级 div 容器，避免在 <p> 中嵌套标题、列表或表格造成 DOM 结构非法；
 * - 配合 react-markdown 增量解析，完整保留流式与历史渲染一致性。
 */
export const AnswerText = memo(function AnswerText({
  text,
  isStreaming = false,
  className = "",
}: AnswerTextProps) {
  const content = cleanCitationMarks(text, isStreaming);

  return (
    <div className={`answer-text ${className}`.trim()}>
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        components={{
          a: ({ node, ...props }) => (
            <a {...props} target="_blank" rel="noreferrer" />
          ),
          table: ({ node, ...props }) => (
            <div className="markdown-table-wrapper">
              <table {...props} />
            </div>
          ),
        }}
      >
        {content}
      </ReactMarkdown>
    </div>
  );
});
