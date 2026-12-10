import { describe, expect, it } from "vitest";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import {
  MarkdownView,
  parseTableAlignments,
  splitTableRow,
} from "../src/components/MarkdownView";
import {
  detectPreviewKind,
  parseDelimitedRows,
} from "../src/components/ArtifactPreviewDrawer";

describe("Markdown 与产物预览辅助函数", () => {
  it("正确渲染标题、加粗、行内代码、表格并拦截危险协议链接", () => {
    const sample = [
      "## 一眼结论",
      "",
      "完整报告已写入 `/work/trace-analysis.md`，关键结论为 **60% 检索失败**。",
      "",
      "| 阶段 | 耗时 | 链接 |",
      "| :--- | ---: | :--- |",
      "| model | 137.13s | [正常链接](https://example.com) |",
      "| bad | 0.01s | [危险链接](javascript:alert(1)) |",
    ].join("\n");

    const html = renderToStaticMarkup(
      createElement(MarkdownView, { markdown: sample, stripFrontmatter: false }),
    );
    expect(html).toContain("<h2>一眼结论</h2>");
    expect(html).toContain('<code class="code-chip">/work/trace-analysis.md</code>');
    expect(html).toContain("<strong>60% 检索失败</strong>");
    expect(html).toContain("<table class=\"md-table\">");
    expect(html).toContain('href="https://example.com"');
    expect(html).not.toContain('href="javascript:');
    expect(html).not.toContain("<a href=\"javascript");
  });

  it("解析 Markdown 表格分隔符与转义竖线", () => {
    expect(parseTableAlignments("| :--- | :---: | ---: |")).toEqual([
      "left",
      "center",
      "right",
    ]);
    expect(splitTableRow("| a \\| b | c |")).toEqual(["a | b", "c"]);
  });

  it("按文件后缀识别预览类型并解析带引号的 CSV 行", () => {
    expect(detectPreviewKind("trace-analysis.md")).toBe("markdown");
    expect(detectPreviewKind("result.JSON")).toBe("json");
    expect(detectPreviewKind("table.csv")).toBe("csv");
    expect(detectPreviewKind("report.pdf")).toBe("binary");

    const parsed = parseDelimitedRows('name,note\n"Alice, A","line ""1"""\nBob,ok\n', ",");
    expect(parsed.truncated).toBe(false);
    expect(parsed.rows).toEqual([
      ["name", "note"],
      ["Alice, A", 'line "1"'],
      ["Bob", "ok"],
    ]);
  });
});
