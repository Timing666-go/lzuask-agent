/**
 * 回答因输出长度上限被截断时的提示。
 * 只在有正文且本轮没有报错时展示——报错场景已有各自的错误说明，不该叠一条"未完整"。
 */
export function AnswerLengthNotice({ incomplete, hasError }: { incomplete?: boolean; hasError: boolean }) {
  if (!incomplete || hasError) return null;
  return <p className="status">回答可能因长度限制而未完整，可以继续追问或重新生成。</p>;
}