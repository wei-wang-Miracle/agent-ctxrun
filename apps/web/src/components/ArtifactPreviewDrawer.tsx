/**
 * 交付产物在线预览抽屉：遵循 DESIGN.md Ivory Paper（#faf9f5）与 1px Hairline 风格，
 * 支持 Markdown 渲染切换、JSON 美化、CSV/TSV 表格解析、图片展示及纯文本只读预览。
 */
import { useEffect, useMemo, useRef, useState } from "react";
import { downloadUrl, type Artifact } from "../api/client";
import { MarkdownView } from "./MarkdownView";

const MAX_TEXT_PREVIEW_BYTES = 2 * 1024 * 1024;
const MAX_TABLE_PREVIEW_ROWS = 300;
const IMAGE_EXTENSIONS = new Set([".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"]);
const BINARY_EXTENSIONS = new Set([
  ".pdf",
  ".doc",
  ".docx",
  ".xls",
  ".xlsx",
  ".ppt",
  ".pptx",
  ".zip",
  ".tar",
  ".gz",
  ".7z",
  ".rar",
  ".bin",
]);

function fileExtension(filename: string): string {
  const idx = filename.lastIndexOf(".");
  return idx >= 0 ? filename.slice(idx).toLowerCase() : "";
}

/** 轻量 CSV/TSV 行解析器：兼容双引号转义与带逗号单元格。 */
export function parseDelimitedRows(
  text: string,
  delimiter: "," | "\t",
  maxRows = MAX_TABLE_PREVIEW_ROWS,
): { rows: string[][]; truncated: boolean } {
  const rows: string[][] = [];
  let row: string[] = [];
  let cell = "";
  let inQuotes = false;
  let truncated = false;

  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (inQuotes) {
      if (ch === '"' && text[i + 1] === '"') {
        cell += '"';
        i++;
      } else if (ch === '"') {
        inQuotes = false;
      } else {
        cell += ch;
      }
      continue;
    }
    if (ch === '"') {
      inQuotes = true;
    } else if (ch === delimiter) {
      row.push(cell);
      cell = "";
    } else if (ch === "\r" || ch === "\n") {
      if (ch === "\r" && text[i + 1] === "\n") i++;
      row.push(cell);
      cell = "";
      if (row.some((item) => item.length > 0)) {
        rows.push(row);
        if (rows.length >= maxRows) {
          truncated = i + 1 < text.length;
          break;
        }
      }
      row = [];
    } else {
      cell += ch;
    }
  }
  if (!truncated && (cell.length > 0 || row.length > 0)) {
    row.push(cell);
    if (row.some((item) => item.length > 0)) {
      rows.push(row);
    }
  }
  return { rows, truncated };
}

/** 根据扩展名将文本产物归类为渲染模式。 */
export function detectPreviewKind(
  filename: string,
): "markdown" | "json" | "csv" | "tsv" | "image" | "binary" | "text" {
  const ext = fileExtension(filename);
  if (ext === ".md" || ext === ".markdown") return "markdown";
  if (ext === ".json" || ext === ".jsonl") return "json";
  if (ext === ".csv") return "csv";
  if (ext === ".tsv") return "tsv";
  if (IMAGE_EXTENSIONS.has(ext)) return "image";
  if (BINARY_EXTENSIONS.has(ext)) return "binary";
  return "text";
}

function formatSize(size: number): string {
  return size < 1024 ? `${size} B` : `${(size / 1024).toFixed(1)} KB`;
}

export function ArtifactPreviewDrawer({
  executionId,
  artifact,
  onClose,
}: {
  executionId: string;
  artifact: Artifact | null;
  onClose: () => void;
}) {
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const [rawText, setRawText] = useState("");
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState("");
  const [viewMode, setViewMode] = useState<"formatted" | "source">("formatted");
  const [copied, setCopied] = useState(false);

  const kind = artifact ? detectPreviewKind(artifact.filename) : "text";
  const href = artifact ? downloadUrl(executionId, artifact.artifact_id) : "";

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (artifact) {
      if (!dialog.open) dialog.showModal();
    } else if (dialog.open) {
      dialog.close();
    }
  }, [artifact]);

  useEffect(() => {
    if (!artifact) return;
    setViewMode("formatted");
    setCopied(false);
    setRawText("");
    setLoadError("");

    const currentKind = detectPreviewKind(artifact.filename);
    if (currentKind === "image" || currentKind === "binary") {
      setLoading(false);
      return;
    }
    if (artifact.size_bytes > MAX_TEXT_PREVIEW_BYTES) {
      setLoading(false);
      setLoadError(
        `文件体积较大（${formatSize(artifact.size_bytes)}），已超过 2 MB 在线预览上限，请直接点击右上角下载查看。`,
      );
      return;
    }

    const controller = new AbortController();
    setLoading(true);
    fetch(downloadUrl(executionId, artifact.artifact_id), {
      credentials: "same-origin",
      signal: controller.signal,
    })
      .then(async (response) => {
        if (!response.ok) {
          throw new Error(`产物读取失败（HTTP ${response.status}）`);
        }
        const buffer = await response.arrayBuffer();
        const bytes = new Uint8Array(buffer);
        // 检测是否存在 NUL 字节，避免把未知二进制文件当成纯文本渲染造成乱码
        if (bytes.subarray(0, 4096).includes(0)) {
          throw new Error("检测到二进制字节流，请直接下载到本地打开。");
        }
        const decoded = new TextDecoder("utf-8", { fatal: false }).decode(bytes);
        setRawText(decoded);
      })
      .catch((reason) => {
        if (!controller.signal.aborted) {
          setLoadError(reason instanceof Error ? reason.message : "预览加载失败");
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });

    return () => controller.abort();
  }, [executionId, artifact]);

  const prettyJson = useMemo(() => {
    if (kind !== "json" || !rawText) return rawText;
    try {
      return JSON.stringify(JSON.parse(rawText), null, 2);
    } catch {
      return rawText;
    }
  }, [kind, rawText]);

  const tableData = useMemo(() => {
    if ((kind !== "csv" && kind !== "tsv") || !rawText) return null;
    return parseDelimitedRows(rawText, kind === "tsv" ? "\t" : ",");
  }, [kind, rawText]);

  function copyContent() {
    if (!rawText || !navigator.clipboard?.writeText) return;
    void navigator.clipboard.writeText(rawText).then(() => {
      setCopied(true);
      setTimeout(() => setCopied(false), 1200);
    });
  }

  return (
    <dialog
      ref={dialogRef}
      className="market-drawer artifact-drawer"
      aria-label="产物在线预览"
      onClose={onClose}
      onClick={(event) => {
        if (event.target === dialogRef.current) onClose();
      }}
    >
      {artifact && (
        <div className="drawer-body artifact-drawer-body">
          <header className="drawer-header">
            <div className="artifact-drawer-title">
              <p className="eyebrow">VERIFIED ARTIFACT PREVIEW</p>
              <h2>{artifact.filename}</h2>
              <p className="artifact-drawer-meta">
                <span>{formatSize(artifact.size_bytes)}</span>
                <code>SHA256 · {artifact.sha256.slice(0, 16)}…</code>
              </p>
            </div>
            <div className="artifact-drawer-actions">
              {(kind === "markdown" || kind === "json" || kind === "csv" || kind === "tsv") &&
                !loading &&
                !loadError && (
                  <div className="preview-toggle" role="tablist" aria-label="预览模式">
                    <button
                      type="button"
                      className={viewMode === "formatted" ? "active" : ""}
                      onClick={() => setViewMode("formatted")}
                    >
                      {kind === "markdown"
                        ? "渲染视图"
                        : kind === "json"
                          ? "格式化"
                          : "表格视图"}
                    </button>
                    <button
                      type="button"
                      className={viewMode === "source" ? "active" : ""}
                      onClick={() => setViewMode("source")}
                    >
                      源码
                    </button>
                  </div>
                )}
              {rawText && (
                <button type="button" className="btn-small" onClick={copyContent}>
                  {copied ? "已复制" : "复制全文"}
                </button>
              )}
              <a className="btn-small-primary" href={href}>
                ↓ 下载
              </a>
              <button
                type="button"
                className="icon-close"
                aria-label="关闭预览"
                onClick={onClose}
              >
                ×
              </button>
            </div>
          </header>

          <div className="artifact-preview-stage">
            {loading && <p className="empty-state">正在读取交付产物内容…</p>}
            {!loading && loadError && (
              <div className="preview-fallback">
                <p>{loadError}</p>
                <a className="btn-small-primary" href={href}>
                  ↓ 下载 {artifact.filename}
                </a>
              </div>
            )}
            {!loading && !loadError && kind === "binary" && (
              <div className="preview-fallback">
                <p>当前文件为二进制格式（{fileExtension(artifact.filename) || "binary"}），暂不支持文本在线预览。</p>
                <a className="btn-small-primary" href={href}>
                  ↓ 下载 {artifact.filename}
                </a>
              </div>
            )}
            {!loading && !loadError && kind === "image" && (
              <div className="preview-image-wrap">
                <img src={href} alt={artifact.filename} />
              </div>
            )}
            {!loading && !loadError && kind === "markdown" && viewMode === "formatted" && (
              <MarkdownView
                markdown={rawText}
                className="preview-markdown"
                stripFrontmatter={false}
                emptyText="该 Markdown 产物内容为空。"
              />
            )}
            {!loading &&
              !loadError &&
              (kind === "csv" || kind === "tsv") &&
              viewMode === "formatted" &&
              tableData && (
                <div className="preview-table-section">
                  {tableData.truncated && (
                    <p className="preview-note">
                      仅预览前 {MAX_TABLE_PREVIEW_ROWS} 行记录，完整数据请下载文件查看。
                    </p>
                  )}
                  <div className="md-table-wrap">
                    <table className="md-table">
                      <thead>
                        <tr>
                          {(tableData.rows[0] ?? []).map((cell, idx) => (
                            <th key={idx}>{cell}</th>
                          ))}
                        </tr>
                      </thead>
                      <tbody>
                        {tableData.rows.slice(1).map((row, rowIdx) => (
                          <tr key={rowIdx}>
                            {(tableData.rows[0] ?? []).map((_, colIdx) => (
                              <td key={colIdx}>{row[colIdx] ?? ""}</td>
                            ))}
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}
            {!loading &&
              !loadError &&
              ((kind === "text") ||
                (kind === "json") ||
                ((kind === "markdown" || kind === "csv" || kind === "tsv") &&
                  viewMode === "source")) && (
                <pre className="preview-raw">
                  <code>{kind === "json" && viewMode === "formatted" ? prettyJson : rawText}</code>
                </pre>
              )}
          </div>
        </div>
      )}
    </dialog>
  );
}
