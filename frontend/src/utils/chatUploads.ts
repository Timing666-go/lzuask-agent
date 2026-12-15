export const attachmentAllowedExts = [".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx", ".txt", ".md"];
export const attachmentMaxBytes = 20 << 20;
export const imageAllowedTypes = ["image/png", "image/jpeg", "image/webp", "image/gif"];
export const imageMaxBytes = 5 << 20;
export const imageMaxCount = 4;

export function dragHasFiles(data: DataTransfer | null): boolean {
  return Boolean(data && Array.from(data.types ?? []).includes("Files"));
}
