/** Tool 在线试调座舱（Tesla Carbon Dark 精密风格）：自动依据 Schema 渲染表单入参，支持 JSON 切换与 SSRF 校验回显。 */
import { useEffect, useMemo, useState } from "react";
import {
  buildDefaultTestArgs,
  buildToolParamRows,
  testRunTool,
  type ToolRecord,
  type ToolTestRunResult,
} from "./api";

interface ToolPlaygroundProps {
  tool: ToolRecord;
}

function prettyPayload(raw: string): string {
  const trimmed = raw.trim();
  if (!trimmed) return "（空响应体）";
  try {
    return JSON.stringify(JSON.parse(trimmed), null, 2);
  } catch {
    return raw;
  }
}

export function ToolPlayground({ tool }: ToolPlaygroundProps) {
  const paramRows = useMemo(
    () =>
      buildToolParamRows(tool.parameters_schema_json, tool.param_bindings_json),
    [tool.parameters_schema_json, tool.param_bindings_json],
  );

  const [inputMode, setInputMode] = useState<"form" | "json">(
    paramRows.length > 0 ? "form" : "json",
  );
  const [formValues, setFormValues] = useState<Record<string, string>>({});
  const [jsonText, setJsonText] = useState("{}");
  const [running, setRunning] = useState(false);
  const [localError, setLocalError] = useState("");
  const [result, setResult] = useState<ToolTestRunResult | null>(null);
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    const defaults = buildDefaultTestArgs(
      tool.parameters_schema_json,
      tool.param_bindings_json,
    );
    const nextForm: Record<string, string> = {};
    for (const row of paramRows) {
      if (row.name in defaults) {
        const val = defaults[row.name];
        nextForm[row.name] =
          typeof val === "string" ? val : JSON.stringify(val);
      } else {
        nextForm[row.name] = row.type === "boolean" ? "false" : "";
      }
    }
    setFormValues(nextForm);
    setJsonText(JSON.stringify(defaults, null, 2));
    setInputMode(paramRows.length > 0 ? "form" : "json");
    setResult(null);
    setLocalError("");
  }, [tool.tool_id, tool.parameters_schema_json, tool.param_bindings_json, paramRows]);

  function compileFormToArgs(): Record<string, unknown> {
    const args: Record<string, unknown> = {};
    for (const row of paramRows) {
      const raw = formValues[row.name] ?? "";
      if (!raw.trim() && !row.required && row.location !== "path") {
        continue;
      }
      if (row.type === "boolean") {
        args[row.name] = raw === "true";
      } else if (row.type === "integer") {
        const num = Number.parseInt(raw, 10);
        if (Number.isNaN(num)) {
          throw new Error(`参数 ${row.name} 需要整数`);
        }
        args[row.name] = num;
      } else if (row.type === "number") {
        const num = Number(raw);
        if (Number.isNaN(num)) {
          throw new Error(`参数 ${row.name} 需要数值`);
        }
        args[row.name] = num;
      } else if (row.type === "object" || row.type === "array") {
        args[row.name] = raw.trim()
          ? JSON.parse(raw)
          : row.type === "array"
            ? []
            : {};
      } else {
        args[row.name] = raw;
      }
    }
    return args;
  }

  function switchMode(next: "form" | "json") {
    setLocalError("");
    if (next === "json" && inputMode === "form") {
      try {
        const compiled = compileFormToArgs();
        setJsonText(JSON.stringify(compiled, null, 2));
        setInputMode("json");
      } catch (err) {
        setLocalError(err instanceof Error ? err.message : "表单转换失败");
      }
      return;
    }
    if (next === "form" && inputMode === "json") {
      try {
        const parsed = JSON.parse(jsonText || "{}") as Record<string, unknown>;
        const nextForm: Record<string, string> = {};
        for (const row of paramRows) {
          const v = parsed[row.name];
          if (v === undefined) nextForm[row.name] = "";
          else if (typeof v === "string") nextForm[row.name] = v;
          else nextForm[row.name] = JSON.stringify(v);
        }
        setFormValues(nextForm);
        setInputMode("form");
      } catch {
        setLocalError("JSON 参数格式有误，请修正后再切换");
      }
    }
  }

  async function handleRun() {
    setLocalError("");
    let payloadArgs: Record<string, unknown>;
    try {
      payloadArgs =
        inputMode === "form"
          ? compileFormToArgs()
          : (JSON.parse(jsonText || "{}") as Record<string, unknown>);
    } catch (err) {
      setLocalError(
        err instanceof Error ? err.message : "试调参数必须是合法 JSON 对象",
      );
      return;
    }

    setRunning(true);
    try {
      const res = await testRunTool(tool.tool_id, payloadArgs);
      setResult(res);
    } catch (err) {
      setLocalError(err instanceof Error ? err.message : "在线试调失败");
    } finally {
      setRunning(false);
    }
  }

  const canRun = tool.status === "active" && tool.can_invoke !== false;

  return (
    <aside className="tool-playground" aria-label="在线试调座舱">
      <div className="tool-playground-head">
        <div>
          <p className="tool-playground-eyebrow">WORKER SSRF SANDBOX · TEST RUN</p>
          <h3>在线试调</h3>
        </div>

        <div className="tool-dark-switch">
          <button
            type="button"
            className={inputMode === "form" ? "active" : ""}
            disabled={paramRows.length === 0}
            onClick={() => switchMode("form")}
          >
            表单
          </button>
          <button
            type="button"
            className={inputMode === "json" ? "active" : ""}
            onClick={() => switchMode("json")}
          >
            JSON
          </button>
        </div>
      </div>

      <div className="tool-playground-scroll">
        <div className="tool-dark-card">
          <div className="tool-dark-card-head">
            <span>请求参数</span>
            <span className="tool-dark-hint">
              自动注入已配置鉴权，经 Worker SSRF 校验发出
            </span>
          </div>

          {inputMode === "form" && paramRows.length > 0 ? (
            <div className="tool-dark-form">
              {paramRows.map((row) => (
                <label key={row.name} className="tool-dark-field">
                  <div className="tool-dark-field-label">
                    <code>
                      {row.name}
                      {row.required && <span className="req">*</span>}
                    </code>
                    <span className="tool-dark-loc">
                      {row.location} · {row.type}
                    </span>
                  </div>
                  {row.type === "boolean" ? (
                    <select
                      value={formValues[row.name] ?? "false"}
                      onChange={(e) =>
                        setFormValues({
                          ...formValues,
                          [row.name]: e.target.value,
                        })
                      }
                    >
                      <option value="false">false</option>
                      <option value="true">true</option>
                    </select>
                  ) : row.type === "object" || row.type === "array" ? (
                    <textarea
                      rows={2}
                      value={formValues[row.name] ?? ""}
                      placeholder={
                        row.description ||
                        (row.type === "array" ? '["item"]' : '{"key":"val"}')
                      }
                      onChange={(e) =>
                        setFormValues({
                          ...formValues,
                          [row.name]: e.target.value,
                        })
                      }
                    />
                  ) : (
                    <input
                      type={
                        row.type === "number" || row.type === "integer"
                          ? "number"
                          : "text"
                      }
                      value={formValues[row.name] ?? ""}
                      placeholder={row.description || `输入 ${row.name}`}
                      onChange={(e) =>
                        setFormValues({
                          ...formValues,
                          [row.name]: e.target.value,
                        })
                      }
                    />
                  )}
                </label>
              ))}
            </div>
          ) : (
            <textarea
              className="tool-dark-json"
              rows={6}
              aria-label="试调 JSON 参数"
              value={jsonText}
              onChange={(e) => setJsonText(e.target.value)}
              placeholder='{"order_id": "1001"}'
            />
          )}

          {localError && <div className="tool-dark-error">{localError}</div>}

          <button
            type="button"
            className="tool-dark-run-btn"
            disabled={running || !canRun}
            onClick={() => void handleRun()}
          >
            {running
              ? "Worker 校验并请求中..."
              : !canRun
                ? tool.status === "disabled"
                  ? "Tool 已停用，无法试调"
                  : "暂无调用权限"
                : "发起试调"}
          </button>
        </div>

        <div className="tool-dark-card">
          <div className="tool-dark-card-head">
            <span>试调输出</span>
            {result && (
              <div className="tool-dark-metrics">
                <span className={`tool-res-badge ${result.ok ? "ok" : "err"}`}>
                  {result.ok ? "OK" : result.error_kind || "FAIL"} · HTTP{" "}
                  {result.status_code ?? "-"}
                </span>
                <span className="tool-dark-ms">{result.elapsed_ms} ms</span>
              </div>
            )}
          </div>

          {!result ? (
            <p className="tool-dark-empty">
              填写参数后点击「发起试调」，将在此实时展示远端 HTTP 状态码、耗时、SSRF 检查结果与脱敏返回体。
            </p>
          ) : (
            <div className="tool-dark-output">
              <div className="tool-dark-preview-url">
                <span>请求目标</span>
                <code>{result.preview_url}</code>
              </div>
              {result.error_message && (
                <div className="tool-dark-error">{result.error_message}</div>
              )}
              <div className="tool-dark-payload-bar">
                <span>
                  响应内容（{result.raw_bytes_len} B
                  {result.truncated ? " · 已截断" : ""}）
                </span>
                <button
                  type="button"
                  className="tool-dark-copy"
                  onClick={() => {
                    void navigator.clipboard?.writeText(result.payload);
                    setCopied(true);
                    setTimeout(() => setCopied(false), 1500);
                  }}
                >
                  {copied ? "已复制" : "复制"}
                </button>
              </div>
              <pre className="tool-dark-pre">
                {prettyPayload(result.payload)}
              </pre>
            </div>
          )}
        </div>
      </div>
    </aside>
  );
}
