/**
 * 轻量安全的 Markdown 渲染器（纯 React 节点构造，无 HTML 注入风险）。
 * 同时服务于 Skill Hub 文档展示、Agent 对话答复排版与 Markdown 交付物在线预览。
 */
import { useState, type ReactNode } from "react";

/** 校验链接协议是否安全，仅允许 http(s)、站内相对路径或页内锚点。 */
function isSafeUrl(url: string): boolean {
  const trimmed = url.trim();
  return (
    trimmed.startsWith("https://") ||
    trimmed.startsWith("http://") ||
    trimmed.startsWith("/") ||
    trimmed.startsWith("#")
  );
}

/** 渲染行内语法：行内代码、加粗、删除线、斜体与安全超链接。 */
export function renderInline(text: string): ReactNode[] {
  const tokens: ReactNode[] = [];
  const pattern =
    /(`[^`]+`|\[([^\]]+)\]\(([^)\s]+)\)|\*\*[^*\n]+\*\*|~~[^~\n]+~~|\*[^*\n]+\*)/g;
  let lastIndex = 0;
  let match: RegExpExecArray | null;
  let key = 0;

  while ((match = pattern.exec(text)) !== null) {
    if (match.index > lastIndex) {
      tokens.push(text.slice(lastIndex, match.index));
    }
    const token = match[0];
    if (token.startsWith("`")) {
      tokens.push(
        <code key={key++} className="code-chip">
          {token.slice(1, -1)}
        </code>,
      );
    } else if (match[2] !== undefined && match[3] !== undefined) {
      if (isSafeUrl(match[3])) {
        const external =
          match[3].startsWith("http://") || match[3].startsWith("https://");
        tokens.push(
          <a
            key={key++}
            href={match[3]}
            target={external ? "_blank" : undefined}
            rel={external ? "noreferrer noopener" : undefined}
          >
            {match[2]}
          </a>,
        );
      } else {
        tokens.push(token);
      }
    } else if (token.startsWith("**")) {
      tokens.push(<strong key={key++}>{renderInline(token.slice(2, -2))}</strong>);
    } else if (token.startsWith("~~")) {
      tokens.push(<del key={key++}>{renderInline(token.slice(2, -2))}</del>);
    } else if (token.startsWith("*")) {
      tokens.push(<em key={key++}>{renderInline(token.slice(1, -1))}</em>);
    }
    lastIndex = pattern.lastIndex;
  }
  if (lastIndex < text.length) {
    tokens.push(text.slice(lastIndex));
  }
  return tokens;
}

/** 将一行 Markdown 表格文本按未转义竖线拆分为单元格。 */
export function splitTableRow(line: string): string[] {
  const stripped = line.trim().replace(/^\|/, "").replace(/\|$/, "");
  const cells: string[] = [];
  let current = "";
  for (let i = 0; i < stripped.length; i++) {
    if (stripped[i] === "\\" && stripped[i + 1] === "|") {
      current += "|";
      i++;
      continue;
    }
    if (stripped[i] === "|") {
      cells.push(current.trim());
      current = "";
      continue;
    }
    current += stripped[i];
  }
  cells.push(current.trim());
  return cells;
}

/** 判断某一行是否为 Markdown 表格分隔线（如 `| :--- | ---: |`）。 */
export function parseTableAlignments(
  line: string,
): Array<"left" | "center" | "right"> | null {
  const trimmed = line.trim();
  if (!trimmed.includes("|") && !trimmed.startsWith("-")) return null;
  const cells = splitTableRow(trimmed);
  if (!cells.length) return null;
  const aligns: Array<"left" | "center" | "right"> = [];
  for (const cell of cells) {
    if (!/^:?-{3,}:?$/.test(cell)) return null;
    if (cell.startsWith(":") && cell.endsWith(":")) aligns.push("center");
    else if (cell.endsWith(":")) aligns.push("right");
    else aligns.push("left");
  }
  return aligns;
}

function CodeBlock({ lang, code }: { lang: string; code: string }) {
  const [copied, setCopied] = useState(false);
  function copy() {
    if (navigator.clipboard?.writeText) {
      void navigator.clipboard.writeText(code).then(() => {
        setCopied(true);
        setTimeout(() => setCopied(false), 1200);
      });
    }
  }
  return (
    <div className="md-code-block">
      <div className="md-code-bar">
        <span>{lang || "text"}</span>
        <button type="button" onClick={copy}>
          {copied ? "已复制" : "复制"}
        </button>
      </div>
      <pre>
        <code>{code}</code>
      </pre>
    </div>
  );
}

/** 将 Markdown 文本渲染为结构化安全 React 视图。 */
export function MarkdownView({
  markdown,
  className = "",
  stripFrontmatter = true,
  emptyText = "该技能文档正文为空。",
}: {
  markdown: string;
  className?: string;
  stripFrontmatter?: boolean;
  emptyText?: string;
}) {
  const raw = markdown.replace(/^\uFEFF/, "");
  const lines = raw.split(/\r?\n/);

  // Skill 文档默认跳过开头 YAML frontmatter 区块，避免元信息挤在正文顶端
  let startLine = 0;
  if (stripFrontmatter && lines[0]?.trim() === "---") {
    for (let i = 1; i < lines.length; i++) {
      if (lines[i].trim() === "---") {
        startLine = i + 1;
        break;
      }
    }
  }

  const isBlockBoundary = (idx: number): boolean => {
    const current = lines[idx];
    if (!current || !current.trim()) return true;
    const trimmed = current.trim();
    if (trimmed.startsWith("```")) return true;
    if (/^(#{1,4})\s+/.test(current)) return true;
    if (/^[-*_]{3,}$/.test(trimmed)) return true;
    if (trimmed.startsWith("> ") || trimmed === ">") return true;
    if (/^\s*[-*+]\s+/.test(current)) return true;
    if (/^\s*\d+\.\s+/.test(current)) return true;
    if (
      current.includes("|") &&
      idx + 1 < lines.length &&
      parseTableAlignments(lines[idx + 1]) !== null
    ) {
      return true;
    }
    return false;
  };

  const blocks: ReactNode[] = [];
  let i = startLine;
  let key = 0;

  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) {
      i++;
      continue;
    }

    if (line.trim().startsWith("```")) {
      const lang = line.trim().slice(3).trim();
      const codeLines: string[] = [];
      i++;
      while (i < lines.length && !lines[i].trim().startsWith("```")) {
        codeLines.push(lines[i]);
        i++;
      }
      i++;
      blocks.push(<CodeBlock key={key++} lang={lang} code={codeLines.join("\n")} />);
      continue;
    }

    const heading = line.match(/^(#{1,4})\s+(.+)$/);
    if (heading) {
      const level = heading[1].length;
      const content = renderInline(heading[2].trim());
      if (level === 1) blocks.push(<h1 key={key++}>{content}</h1>);
      else if (level === 2) blocks.push(<h2 key={key++}>{content}</h2>);
      else if (level === 3) blocks.push(<h3 key={key++}>{content}</h3>);
      else blocks.push(<h4 key={key++}>{content}</h4>);
      i++;
      continue;
    }

    if (/^[-*_]{3,}$/.test(line.trim())) {
      blocks.push(<hr key={key++} />);
      i++;
      continue;
    }

    if (
      line.includes("|") &&
      i + 1 < lines.length &&
      parseTableAlignments(lines[i + 1]) !== null
    ) {
      const headers = splitTableRow(line);
      const alignments = parseTableAlignments(lines[i + 1]) ?? [];
      i += 2;
      const rows: string[][] = [];
      while (i < lines.length && lines[i].trim() && lines[i].includes("|")) {
        rows.push(splitTableRow(lines[i]));
        i++;
      }
      blocks.push(
        <div className="md-table-wrap" key={key++}>
          <table className="md-table">
            <thead>
              <tr>
                {headers.map((cell, idx) => (
                  <th
                    key={idx}
                    style={{ textAlign: alignments[idx] ?? "left" }}
                  >
                    {renderInline(cell)}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((row, rowIdx) => (
                <tr key={rowIdx}>
                  {headers.map((_, colIdx) => (
                    <td
                      key={colIdx}
                      style={{ textAlign: alignments[colIdx] ?? "left" }}
                    >
                      {renderInline(row[colIdx] ?? "")}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>,
      );
      continue;
    }

    if (line.trim().startsWith("> ") || line.trim() === ">") {
      const quotes: string[] = [];
      while (
        i < lines.length &&
        (lines[i].trim().startsWith("> ") || lines[i].trim() === ">")
      ) {
        quotes.push(lines[i].trim().replace(/^>\s?/, ""));
        i++;
      }
      blocks.push(<blockquote key={key++}>{renderInline(quotes.join(" "))}</blockquote>);
      continue;
    }

    if (/^\s*[-*+]\s+/.test(line)) {
      const items: string[] = [];
      while (i < lines.length && /^\s*[-*+]\s+/.test(lines[i])) {
        items.push(lines[i].replace(/^\s*[-*+]\s+/, ""));
        i++;
      }
      blocks.push(
        <ul key={key++}>
          {items.map((item, idx) => (
            <li key={idx}>{renderInline(item)}</li>
          ))}
        </ul>,
      );
      continue;
    }

    if (/^\s*\d+\.\s+/.test(line)) {
      const items: string[] = [];
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
        items.push(lines[i].replace(/^\s*\d+\.\s+/, ""));
        i++;
      }
      blocks.push(
        <ol key={key++}>
          {items.map((item, idx) => (
            <li key={idx}>{renderInline(item)}</li>
          ))}
        </ol>,
      );
      continue;
    }

    const paraLines: string[] = [line.trim()];
    i++;
    while (i < lines.length && !isBlockBoundary(i)) {
      paraLines.push(lines[i].trim());
      i++;
    }
    blocks.push(<p key={key++}>{renderInline(paraLines.join(" "))}</p>);
  }

  if (!blocks.length) {
    return <p className="muted">{emptyText}</p>;
  }
  return (
    <article className={className ? `skill-markdown ${className}` : "skill-markdown"}>
      {blocks}
    </article>
  );
}
