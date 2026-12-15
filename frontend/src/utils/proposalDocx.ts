import remarkGfm from "remark-gfm";
import remarkParse from "remark-parse";
import { unified } from "unified";
import type { ProposalDraft } from "../api/types";
import { proposalSectionTitles } from "./proposalSections";

const encoder = new TextEncoder();
const markdown = unified().use(remarkParse).use(remarkGfm);
const MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document";
const OFFICE_RELS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships";
const PKG_RELS = "http://schemas.openxmlformats.org/package/2006/relationships";
const WORD_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main";
const XML = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>';

function escapeXml(value: string) {
  return value.replace(/[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]/g, "").replace(/[&<>"']/g, character => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&apos;" }[character]!
  ));
}

function crc32(bytes: Uint8Array) {
  let crc = 0xffffffff;
  for (const byte of bytes) {
    crc ^= byte;
    for (let bit = 0; bit < 8; bit += 1) crc = (crc >>> 1) ^ ((crc & 1) ? 0xedb88320 : 0);
  }
  return (crc ^ 0xffffffff) >>> 0;
}

// DOCX 是一个 OPC ZIP 包。小型文稿使用无压缩条目即可在浏览器内导出。
function wordPackage(files: Record<string, string>): Blob {
  const local: Uint8Array[] = [];
  const central: Uint8Array[] = [];
  let offset = 0;
  for (const [path, content] of Object.entries(files)) {
    const name = encoder.encode(path);
    const data = encoder.encode(content);
    const crc = crc32(data);
    const header = new Uint8Array(30 + name.length);
    const headerView = new DataView(header.buffer);
    headerView.setUint32(0, 0x04034b50, true);
    headerView.setUint16(4, 20, true);
    headerView.setUint16(6, 0x800, true);
    headerView.setUint32(14, crc, true);
    headerView.setUint32(18, data.length, true);
    headerView.setUint32(22, data.length, true);
    headerView.setUint16(26, name.length, true);
    header.set(name, 30);

    const index = new Uint8Array(46 + name.length);
    const indexView = new DataView(index.buffer);
    indexView.setUint32(0, 0x02014b50, true);
    indexView.setUint16(4, 20, true);
    indexView.setUint16(6, 20, true);
    indexView.setUint16(8, 0x800, true);
    indexView.setUint32(16, crc, true);
    indexView.setUint32(20, data.length, true);
    indexView.setUint32(24, data.length, true);
    indexView.setUint16(28, name.length, true);
    indexView.setUint32(42, offset, true);
    index.set(name, 46);
    local.push(header, data);
    central.push(index);
    offset += header.length + data.length;
  }
  const end = new Uint8Array(22);
  const endView = new DataView(end.buffer);
  endView.setUint32(0, 0x06054b50, true);
  endView.setUint16(8, central.length, true);
  endView.setUint16(10, central.length, true);
  endView.setUint32(12, central.reduce((size, item) => size + item.length, 0), true);
  endView.setUint32(16, offset, true);
  return new Blob([...local, ...central, end].map(part => new Uint8Array(part).buffer), { type: MIME });
}

interface MarkdownNode {
  type: string;
  value?: string;
  children?: MarkdownNode[];
  ordered?: boolean | null;
  start?: number | null;
  alt?: string | null;
}

function run(text: string, properties = ""): string {
  const lines = text.split(/\r?\n/).map(line => `<w:t xml:space="preserve">${escapeXml(line)}</w:t>`);
  return `<w:r>${properties ? `<w:rPr>${properties}</w:rPr>` : ""}${lines.join("<w:br/>")}</w:r>`;
}

function inline(node: MarkdownNode, properties = ""): string {
  switch (node.type) {
    case "break": return "<w:r><w:br/></w:r>";
    case "strong": properties += "<w:b/>"; break;
    case "emphasis": properties += "<w:i/>"; break;
    case "delete": properties += "<w:strike/>"; break;
    case "inlineCode": properties += '<w:rFonts w:ascii="Consolas"/>'; break;
    case "image": return run(node.alt ?? "图片", properties);
  }
  if (node.value !== undefined) return run(node.value, properties);
  return (node.children ?? []).map(child => inline(child, properties)).join("");
}

function paragraph(runs: string, style = "", numbering = ""): string {
  return `<w:p><w:pPr>${style ? `<w:pStyle w:val="${style}"/>` : ""}${numbering}</w:pPr>${runs}</w:p>`;
}

function table(node: MarkdownNode): string {
  const rows = node.children ?? [];
  const columnCount = rows[0]?.children?.length ?? 0;
  if (!columnCount) return "";
  const columns = Array.from({ length: columnCount }, () => `<w:gridCol w:w="${Math.floor(9000 / columnCount)}"/>`).join("");
  return `<w:tbl><w:tblPr><w:tblW w:w="0" w:type="auto"/><w:tblBorders>${
    ["top", "left", "bottom", "right", "insideH", "insideV"].map(edge => `<w:${edge} w:val="single" w:sz="5" w:color="B6C9DA"/>`).join("")
  }</w:tblBorders></w:tblPr><w:tblGrid>${columns}</w:tblGrid>${rows.map((row, index) => (
    `<w:tr>${index === 0 ? "<w:trPr><w:tblHeader/></w:trPr>" : ""}${(row.children ?? []).map(cell => (
      `<w:tc>${paragraph(inline(cell, index === 0 ? "<w:b/>" : ""))}</w:tc>`
    )).join("")}</w:tr>`
  )).join("")}</w:tbl>`;
}

export function proposalDocx(draft: ProposalDraft): Blob {
  const lists: { id: number; ordered: boolean; start: number }[] = [];

  function render(node: MarkdownNode, depth = 0): string {
    if (node.type === "table") return table(node);
    if (node.type === "heading") return paragraph(inline(node), "Heading2");
    if (node.type === "list") {
      const id = lists.length + 1;
      lists.push({ id, ordered: Boolean(node.ordered), start: node.start ?? 1 });
      const indent = Math.min(depth, 8);
      const num = `<w:numPr><w:ilvl w:val="${indent}"/><w:numId w:val="${id}"/></w:numPr>`;
      return (node.children ?? []).map(item => {
        const [first, ...remaining] = item.children ?? [];
        return paragraph(first ? inline(first) : "", "", num) + remaining.map(child => render(child, depth + 1)).join("");
      }).join("");
    }
    if (node.type === "blockquote") return (node.children ?? []).map(child => paragraph(inline(child), "Quote")).join("");
    if (node.type === "definition") return "";
    return paragraph(inline(node));
  }

  const cited = new Set(draft.sections.flatMap(section => section.evidence_ids));
  const body = paragraph(run(draft.title), "Title") + paragraph(run(`合作对接方案讨论稿 · 第 ${draft.revision} 版`)) + draft.sections.map((section, index) => {
    const tree = markdown.parse(section.markdown);
    const sources = section.evidence_ids.length ? paragraph(run(`资料依据 ${section.evidence_ids.join("、")}`)) : "";
    return paragraph(run(`${index + 1}. ${section.heading || proposalSectionTitles[section.section_id] || section.section_id}`), "Heading1")
      + tree.children.map(node => render(node)).join("") + sources;
  }).join("");
  const references = cited.size ? paragraph(run("参考资料"), "Heading1") + draft.sources.filter(item => cited.has(item.evidence_id))
    .map(item => paragraph(run(`[${item.evidence_id}] ${item.title}${item.url ? `\n${item.url}` : ""}`))).join("") : "";
  const abstract = [false, true].map((ordered, id) => `<w:abstractNum w:abstractNumId="${id}"><w:multiLevelType w:val="multilevel"/>${
    Array.from({ length: 9 }, (_, level) => `<w:lvl w:ilvl="${level}"><w:start w:val="1"/><w:numFmt w:val="${ordered ? "decimal" : "bullet"}"/><w:lvlText w:val="${ordered ? `%${level + 1}.` : "•"}"/><w:lvlJc w:val="left"/><w:pPr><w:ind w:left="${360 * (level + 1)}" w:hanging="240"/></w:pPr></w:lvl>`).join("")
  }</w:abstractNum>`).join("");
  const numbering = `${XML}<w:numbering xmlns:w="${WORD_NS}">${abstract}${lists.map(list => (
    `<w:num w:numId="${list.id}"><w:abstractNumId w:val="${list.ordered ? 1 : 0}"/><w:lvlOverride w:ilvl="0"><w:startOverride w:val="${list.start}"/></w:lvlOverride></w:num>`
  )).join("")}</w:numbering>`;
  const styles = `${XML}<w:styles xmlns:w="${WORD_NS}"><w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/><w:pPr><w:spacing w:after="160" w:line="360"/></w:pPr><w:rPr><w:rFonts w:ascii="Calibri" w:eastAsia="宋体"/><w:sz w:val="24"/></w:rPr></w:style>${
    [{ name: "Title", size: 36 }, { name: "Heading1", size: 30 }, { name: "Heading2", size: 26 }, { name: "Quote", size: 22 }].map(item => (
      `<w:style w:type="paragraph" w:styleId="${item.name}"><w:name w:val="${item.name}"/><w:basedOn w:val="Normal"/><w:pPr><w:keepNext/></w:pPr><w:rPr><w:b/><w:sz w:val="${item.size}"/></w:rPr></w:style>`
    )).join("")}</w:styles>`;

  return wordPackage({
    "[Content_Types].xml": `${XML}<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/><Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/><Override PartName="/word/numbering.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.numbering+xml"/></Types>`,
    "_rels/.rels": `${XML}<Relationships xmlns="${PKG_RELS}"><Relationship Id="rId1" Type="${OFFICE_RELS}/officeDocument" Target="word/document.xml"/></Relationships>`,
    "word/_rels/document.xml.rels": `${XML}<Relationships xmlns="${PKG_RELS}"><Relationship Id="rId1" Type="${OFFICE_RELS}/styles" Target="styles.xml"/><Relationship Id="rId2" Type="${OFFICE_RELS}/numbering" Target="numbering.xml"/></Relationships>`,
    "word/styles.xml": styles,
    "word/numbering.xml": numbering,
    "word/document.xml": `${XML}<w:document xmlns:w="${WORD_NS}"><w:body>${body}${references}<w:sectPr><w:pgSz w:w="11906" w:h="16838"/><w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440" w:header="720" w:footer="720" w:gutter="0"/></w:sectPr></w:body></w:document>`,
  });
}

export function downloadProposalDocx(draft: ProposalDraft): void {
  const filename = draft.title.replace(/[<>:"/\\|?*\x00-\x1f]/g, "_").replace(/[. ]+$/g, "") || "科研合作对接方案";
  const url = URL.createObjectURL(proposalDocx(draft));
  const link = document.createElement("a");
  link.href = url;
  link.download = `${filename}.docx`;
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}
