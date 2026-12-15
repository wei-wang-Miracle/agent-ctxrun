/** Tool 注册/编辑/复制共用右侧抽屉：分组表单、结构化参数契约、安全凭据轮换与原生模态弹窗。 */
import { useEffect, useRef, useState, type FormEvent } from "react";
import {
  CategoryCombobox,
  PRESET_TOOL_CATEGORIES,
} from "../components/CategoryCombobox";
import {
  buildToolParamRows,
  compileToolSchemaAndBindings,
  createTool,
  extractPathPlaceholders,
  patchTool,
  type ToolCategoryItem,
  type ToolHttpMethod,
  type ToolParamLocation,
  type ToolParamRow,
  type ToolParamType,
  type ToolPatchInput,
  type ToolRecord,
  type ToolSideEffect,
  type ToolVisibility,
} from "./api";

export type ToolDrawerMode = "create" | "edit" | "clone";

interface ToolEditorDrawerProps {
  open: boolean;
  mode: ToolDrawerMode;
  sourceTool: ToolRecord | null;
  categories: ToolCategoryItem[];
  onClose: () => void;
  onSaved: (saved: ToolRecord) => void;
}

interface KvDraftRow {
  id: string;
  key: string;
  value: string;
}

interface ExistingAuthRow {
  key: string;
  action: "keep" | "replace" | "remove";
  newValue: string;
}

let rowSeq = 0;
function nextRowId(): string {
  rowSeq += 1;
  return `kv_${rowSeq}`;
}

function kvRecordToRows(record?: Record<string, string>): KvDraftRow[] {
  if (!record) return [];
  return Object.entries(record).map(([key, value]) => ({
    id: nextRowId(),
    key,
    value,
  }));
}

function parseTagsInput(raw: string): string[] {
  const seen = new Set<string>();
  const result: string[] = [];
  for (const part of raw.split(/[,，]/)) {
    const cleaned = part.trim();
    if (!cleaned || cleaned.length > 32) continue;
    const lower = cleaned.toLowerCase();
    if (seen.has(lower)) continue;
    seen.add(lower);
    result.push(cleaned);
    if (result.length >= 8) break;
  }
  return result;
}

export function ToolEditorDrawer({
  open,
  mode,
  sourceTool,
  categories,
  onClose,
  onSaved,
}: ToolEditorDrawerProps) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const pointerDownOutsideRef = useRef(false);

  const [name, setName] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [description, setDescription] = useState("");
  const [categoryId, setCategoryId] = useState("general");
  const [tagsText, setTagsText] = useState("");
  const [httpMethod, setHttpMethod] = useState<ToolHttpMethod>("GET");
  const [urlTemplate, setUrlTemplate] = useState(
    "https://api.example.com/v1/items",
  );
  const [visibility, setVisibility] = useState<ToolVisibility>("private");
  const [sideEffect, setSideEffect] = useState<ToolSideEffect>("read");
  const [requireConfirmation, setRequireConfirmation] = useState(false);
  const [idempotent, setIdempotent] = useState(true);
  const [timeoutSeconds, setTimeoutSeconds] = useState(15);
  const [maxResponseBytes, setMaxResponseBytes] = useState(1048576);

  const [paramMode, setParamMode] = useState<"builder" | "json">("builder");
  const [paramRows, setParamRows] = useState<ToolParamRow[]>([]);
  const [schemaText, setSchemaText] = useState(
    '{"type":"object","properties":{},"additionalProperties":false}',
  );
  const [bindingsText, setBindingsText] = useState("{}");

  const [staticHeaders, setStaticHeaders] = useState<KvDraftRow[]>([]);
  const [existingAuthHeaders, setExistingAuthHeaders] = useState<
    ExistingAuthRow[]
  >([]);
  const [newAuthHeaders, setNewAuthHeaders] = useState<KvDraftRow[]>([]);
  const [existingAuthQueries, setExistingAuthQueries] = useState<
    ExistingAuthRow[]
  >([]);
  const [newAuthQueries, setNewAuthQueries] = useState<KvDraftRow[]>([]);

  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (open && !dialog.open) {
      dialog.showModal();
    } else if (!open && dialog.open) {
      dialog.close();
      dialog.returnValue = "";
    }
  }, [open]);

  // 每次打开抽屉时按模式重置表单状态
  useEffect(() => {
    if (!open) return;
    setError("");
    setBusy(false);
    setParamMode("builder");

    if (mode === "create" || !sourceTool) {
      setName("");
      setDisplayName("");
      setDescription("");
      setCategoryId("general");
      setTagsText("");
      setHttpMethod("GET");
      setUrlTemplate("https://api.example.com/v1/items");
      setVisibility("private");
      setSideEffect("read");
      setRequireConfirmation(false);
      setIdempotent(true);
      setTimeoutSeconds(15);
      setMaxResponseBytes(1048576);
      setParamRows([]);
      setSchemaText(
        '{\n  "type": "object",\n  "properties": {},\n  "additionalProperties": false\n}',
      );
      setBindingsText("{}");
      setStaticHeaders([]);
      setExistingAuthHeaders([]);
      setNewAuthHeaders([]);
      setExistingAuthQueries([]);
      setNewAuthQueries([]);
      return;
    }

    const compiledRows = buildToolParamRows(
      sourceTool.parameters_schema_json,
      sourceTool.param_bindings_json,
    );
    const compiled = compileToolSchemaAndBindings(compiledRows);
    setParamRows(compiledRows);
    setSchemaText(JSON.stringify(compiled.parameters_schema_json, null, 2));
    setBindingsText(JSON.stringify(compiled.param_bindings_json, null, 2));

    setName(
      mode === "clone"
        ? `${sourceTool.name}_copy`.slice(0, 64)
        : sourceTool.name,
    );
    setDisplayName(
      mode === "clone"
        ? `${sourceTool.display_name}（副本）`.slice(0, 128)
        : sourceTool.display_name,
    );
    setDescription(sourceTool.description);
    setCategoryId(sourceTool.category_id || "general");
    setTagsText((sourceTool.tags || []).join(", "));
    setHttpMethod(sourceTool.http_method);
    setUrlTemplate(sourceTool.url_template);
    setVisibility(mode === "clone" ? "private" : sourceTool.visibility);
    setSideEffect(sourceTool.side_effect);
    setRequireConfirmation(sourceTool.require_confirmation);
    setIdempotent(sourceTool.idempotent);
    setTimeoutSeconds(sourceTool.timeout_seconds || 15);
    setMaxResponseBytes(sourceTool.max_response_bytes || 1048576);
    setStaticHeaders(kvRecordToRows(sourceTool.static_headers_json));

    const headerKeys =
      sourceTool.auth_header_keys ??
      Object.keys(sourceTool.auth_headers_masked || {});
    const queryKeys =
      sourceTool.auth_query_keys ??
      Object.keys(sourceTool.auth_query_masked || {});

    if (mode === "edit") {
      setExistingAuthHeaders(
        headerKeys.map((key) => ({ key, action: "keep", newValue: "" })),
      );
      setNewAuthHeaders([]);
      setExistingAuthQueries(
        queryKeys.map((key) => ({ key, action: "keep", newValue: "" })),
      );
      setNewAuthQueries([]);
    } else {
      // 复制模式：出于安全不回填他人或原工具密钥，但保留键名占位提醒补填
      setExistingAuthHeaders([]);
      setNewAuthHeaders(
        headerKeys.map((key) => ({ id: nextRowId(), key, value: "" })),
      );
      setExistingAuthQueries([]);
      setNewAuthQueries(
        queryKeys.map((key) => ({ id: nextRowId(), key, value: "" })),
      );
    }
  }, [open, mode, sourceTool]);

  function syncPlaceholdersFromUrl(nextUrl: string) {
    const placeholders = extractPathPlaceholders(nextUrl);
    if (!placeholders.length) return;
    setParamRows((prev) => {
      const existingNames = new Set(prev.map((r) => r.name.trim()));
      const added: ToolParamRow[] = [];
      for (const ph of placeholders) {
        if (!existingNames.has(ph)) {
          added.push({
            name: ph,
            location: "path",
            type: "string",
            required: true,
            description: "",
          });
        }
      }
      return added.length ? [...added, ...prev] : prev;
    });
  }

  function switchParamMode(nextMode: "builder" | "json") {
    setError("");
    if (nextMode === "json" && paramMode === "builder") {
      const compiled = compileToolSchemaAndBindings(paramRows);
      setSchemaText(JSON.stringify(compiled.parameters_schema_json, null, 2));
      setBindingsText(JSON.stringify(compiled.param_bindings_json, null, 2));
      setParamMode("json");
      return;
    }
    if (nextMode === "builder" && paramMode === "json") {
      try {
        const parsedSchema = JSON.parse(schemaText || "{}");
        const parsedBindings = JSON.parse(bindingsText || "{}");
        setParamRows(buildToolParamRows(parsedSchema, parsedBindings));
        setParamMode("builder");
      } catch {
        setError("当前 JSON 格式不合法，请先修正后再切回表格模式");
      }
    }
  }

  async function handleSubmit(e: FormEvent) {
    e.preventDefault();
    setError("");

    let parameters_schema_json: Record<string, unknown>;
    let param_bindings_json: Record<string, string>;
    try {
      if (paramMode === "builder") {
        const compiled = compileToolSchemaAndBindings(paramRows);
        parameters_schema_json = compiled.parameters_schema_json;
        param_bindings_json = compiled.param_bindings_json;
      } else {
        parameters_schema_json = JSON.parse(schemaText || "{}");
        param_bindings_json = JSON.parse(bindingsText || "{}");
      }
    } catch {
      setError("参数 Schema 或绑定 JSON 格式不合法");
      return;
    }

    const staticHeadersObj: Record<string, string> = {};
    for (const row of staticHeaders) {
      const k = row.key.trim();
      if (!k && !row.value.trim()) continue;
      if (!k || !row.value.trim()) {
        setError("静态请求头的键名和值均不能为空");
        return;
      }
      staticHeadersObj[k] = row.value;
    }

    const tags = parseTagsInput(tagsText);

    if (mode === "edit" && sourceTool) {
      const authHeaderUpdates: Record<string, string> = {};
      const removeHeaderKeys: string[] = [];
      for (const item of existingAuthHeaders) {
        if (item.action === "remove") {
          removeHeaderKeys.push(item.key);
        } else if (item.action === "replace") {
          if (!item.newValue.trim()) {
            setError(`请填写鉴权 Header「${item.key}」的新密钥，或切回保留原值`);
            return;
          }
          authHeaderUpdates[item.key] = item.newValue;
        }
      }
      for (const row of newAuthHeaders) {
        const k = row.key.trim();
        if (!k && !row.value.trim()) continue;
        if (!k || !row.value.trim()) {
          setError("新增鉴权 Header 的键名和值均不能为空");
          return;
        }
        authHeaderUpdates[k] = row.value;
      }

      const authQueryUpdates: Record<string, string> = {};
      const removeQueryKeys: string[] = [];
      for (const item of existingAuthQueries) {
        if (item.action === "remove") {
          removeQueryKeys.push(item.key);
        } else if (item.action === "replace") {
          if (!item.newValue.trim()) {
            setError(`请填写鉴权 Query「${item.key}」的新值，或切回保留原值`);
            return;
          }
          authQueryUpdates[item.key] = item.newValue;
        }
      }
      for (const row of newAuthQueries) {
        const k = row.key.trim();
        if (!k && !row.value.trim()) continue;
        if (!k || !row.value.trim()) {
          setError("新增鉴权 Query 的键名和值均不能为空");
          return;
        }
        authQueryUpdates[k] = row.value;
      }

      const patchPayload: ToolPatchInput = {
        name: name.trim(),
        display_name: displayName.trim(),
        description: description.trim(),
        category_id: categoryId.trim() || "general",
        tags,
        visibility,
        http_method: httpMethod,
        url_template: urlTemplate.trim(),
        parameters_schema_json,
        param_bindings_json,
        static_headers_json: staticHeadersObj,
        side_effect: sideEffect,
        idempotent,
        require_confirmation:
          sideEffect === "write" ? requireConfirmation : false,
        timeout_seconds: Number(timeoutSeconds) || 15,
        max_response_bytes: Number(maxResponseBytes) || 1048576,
      };
      if (Object.keys(authHeaderUpdates).length > 0) {
        patchPayload.auth_headers_json = authHeaderUpdates;
      }
      if (removeHeaderKeys.length > 0) {
        patchPayload.remove_auth_header_keys = removeHeaderKeys;
      }
      if (Object.keys(authQueryUpdates).length > 0) {
        patchPayload.auth_query_json = authQueryUpdates;
      }
      if (removeQueryKeys.length > 0) {
        patchPayload.remove_auth_query_keys = removeQueryKeys;
      }

      setBusy(true);
      try {
        const updated = await patchTool(sourceTool.tool_id, patchPayload);
        onSaved(updated);
      } catch (err) {
        setError(err instanceof Error ? err.message : "更新 Tool 失败");
      } finally {
        setBusy(false);
      }
      return;
    }

    // Create 或 Clone 模式
    const createAuthHeaders: Record<string, string> = {};
    for (const row of newAuthHeaders) {
      const k = row.key.trim();
      const v = row.value.trim();
      if (!k && !v) continue;
      if (mode === "clone" && k && !v) {
        // 复制模式中未补填的占位密钥键跳过（如无需可删掉或补填）
        continue;
      }
      if (!k || !v) {
        setError("鉴权 Header 的键名和值均不能为空");
        return;
      }
      createAuthHeaders[k] = row.value;
    }

    const createAuthQueries: Record<string, string> = {};
    for (const row of newAuthQueries) {
      const k = row.key.trim();
      const v = row.value.trim();
      if (!k && !v) continue;
      if (mode === "clone" && k && !v) continue;
      if (!k || !v) {
        setError("鉴权 Query 的键名和值均不能为空");
        return;
      }
      createAuthQueries[k] = row.value;
    }

    setBusy(true);
    try {
      const created = await createTool({
        name: name.trim(),
        display_name: displayName.trim() || name.trim(),
        description: description.trim(),
        category_id: categoryId.trim() || "general",
        tags,
        http_method: httpMethod,
        url_template: urlTemplate.trim(),
        parameters_schema_json,
        param_bindings_json,
        static_headers_json: staticHeadersObj,
        auth_headers_json: createAuthHeaders,
        auth_query_json: createAuthQueries,
        visibility,
        side_effect: sideEffect,
        idempotent,
        require_confirmation:
          sideEffect === "write" ? requireConfirmation : false,
        timeout_seconds: Number(timeoutSeconds) || 15,
        max_response_bytes: Number(maxResponseBytes) || 1048576,
      });
      onSaved(created);
    } catch (err) {
      setError(err instanceof Error ? err.message : "注册 Tool 失败");
    } finally {
      setBusy(false);
    }
  }

  const titleText =
    mode === "edit"
      ? `编辑 Tool · ${sourceTool?.display_name || ""}`
      : mode === "clone"
        ? `复制并注册新 Tool`
        : "注册 HTTP API Tool";

  return (
    <dialog
      ref={dialogRef}
      className="market-drawer tool-editor-drawer"
      aria-labelledby="tool-drawer-title"
      onCancel={(e) => {
        if (busy) {
          e.preventDefault();
          return;
        }
        e.preventDefault();
        onClose();
      }}
      onPointerDown={(e) => {
        const dialog = dialogRef.current;
        if (!dialog || e.target !== dialog) {
          pointerDownOutsideRef.current = false;
          return;
        }
        const rect = dialog.getBoundingClientRect();
        pointerDownOutsideRef.current =
          e.clientX < rect.left ||
          e.clientX > rect.right ||
          e.clientY < rect.top ||
          e.clientY > rect.bottom;
      }}
      onPointerUp={(e) => {
        if (busy || !pointerDownOutsideRef.current) return;
        const dialog = dialogRef.current;
        if (!dialog || e.target !== dialog) return;
        const rect = dialog.getBoundingClientRect();
        const outside =
          e.clientX < rect.left ||
          e.clientX > rect.right ||
          e.clientY < rect.top ||
          e.clientY > rect.bottom;
        if (outside) onClose();
      }}
    >
      <form className="drawer-body tool-drawer-form" onSubmit={handleSubmit}>
        <div className="drawer-header">
          <div>
            <p className="eyebrow">CAPABILITY HUB · HTTP API TOOL</p>
            <h2 id="tool-drawer-title">{titleText}</h2>
          </div>
          <button
            type="button"
            className="icon-close"
            aria-label="关闭抽屉"
            disabled={busy}
            onClick={onClose}
          >
            ×
          </button>
        </div>

        {error && (
          <div role="alert" className="tool-hub-error">
            {error}
          </div>
        )}

        <div className="tool-drawer-scroll">
          {/* 第一段：基础信息与分类 */}
          <fieldset className="tool-form-section">
            <legend>1. 基础信息与分类归档</legend>
            <div className="form-grid-2">
              <label>
                <span>显示名称 *</span>
                <input
                  required
                  maxLength={128}
                  value={displayName}
                  onChange={(e) => setDisplayName(e.target.value)}
                  placeholder="例如：知识库检索"
                />
              </label>
              <label>
                <span>工具标识（snake_case）*</span>
                <input
                  required
                  maxLength={64}
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  placeholder="例如：knowledge_retrieval"
                />
              </label>
            </div>

            <div className="form-grid-2">
              <label>
                <span>所属分类（可选或直接输入新建）</span>
                <CategoryCombobox
                  value={categoryId}
                  onChange={(next) => setCategoryId(next || "general")}
                  categories={categories}
                  presets={PRESET_TOOL_CATEGORIES}
                  placeholder="选择已有分类或输入新分类名"
                  ariaLabel="Tool 所属分类"
                />
              </label>
              <label>
                <span>业务标签（逗号分隔，最多 8 个）</span>
                <input
                  value={tagsText}
                  onChange={(e) => setTagsText(e.target.value)}
                  placeholder="例如：知识库, cnht, open-api"
                />
              </label>
            </div>

            <label>
              <span>功能说明（供模型理解调用时机与用途）*</span>
              <textarea
                required
                rows={2}
                maxLength={2048}
                value={description}
                onChange={(e) => setDescription(e.target.value)}
                placeholder="说明该接口的查询目标、适用场景与关键返回内容"
              />
            </label>
          </fieldset>

          {/* 第二段：接口请求与入参契约 */}
          <fieldset className="tool-form-section">
            <legend>2. 接口请求与入参契约</legend>
            <div className="tool-url-stack">
              <div className="tool-field-block">
                <span className="tool-field-label">HTTP 方法</span>
                <div
                  className="tool-segmented-methods"
                  role="radiogroup"
                  aria-label="HTTP 方法"
                >
                  {(["GET", "POST", "PUT", "PATCH", "DELETE"] as const).map(
                    (m) => (
                      <button
                        key={m}
                        type="button"
                        role="radio"
                        aria-checked={httpMethod === m}
                        className={`tool-method-choice method-${m.toLowerCase()} ${
                          httpMethod === m ? "active" : ""
                        }`}
                        onClick={() => setHttpMethod(m)}
                      >
                        {m}
                      </button>
                    ),
                  )}
                </div>
              </div>
              <label>
                <span>URL 模板（路径支持 {"{param}"} 占位符）*</span>
                <div className="tool-url-input-row">
                  <input
                    required
                    maxLength={1024}
                    value={urlTemplate}
                    onChange={(e) => setUrlTemplate(e.target.value)}
                    onBlur={(e) => syncPlaceholdersFromUrl(e.target.value)}
                    placeholder="https://api.example.com/v1/orders/{order_id}"
                  />
                  <button
                    type="button"
                    className="btn-small"
                    onClick={() => syncPlaceholdersFromUrl(urlTemplate)}
                    title="从 URL 路径中的 {param} 自动补充 path 参数行"
                  >
                    提取路径参数
                  </button>
                </div>
              </label>
            </div>

            <div className="tool-param-editor-head">
              <span>入参契约定义</span>
              <div className="mode-switch tool-mini-switch">
                <button
                  type="button"
                  className={paramMode === "builder" ? "active" : ""}
                  onClick={() => switchParamMode("builder")}
                >
                  可视化表格
                </button>
                <button
                  type="button"
                  className={paramMode === "json" ? "active" : ""}
                  onClick={() => switchParamMode("json")}
                >
                  JSON 高级
                </button>
              </div>
            </div>

            {paramMode === "builder" ? (
              <div className="tool-param-builder">
                {paramRows.length === 0 ? (
                  <p className="tool-hub-muted">
                    当前无入参。如接口需要路径、Query、Header 或 Body 参数，请点击下方添加。
                  </p>
                ) : (
                  <div className="tool-param-rows">
                    {paramRows.map((row, idx) => (
                      <div key={idx} className="tool-param-draft-row">
                        <input
                          aria-label={`参数名 ${idx + 1}`}
                          placeholder="参数名"
                          value={row.name}
                          onChange={(e) => {
                            const next = [...paramRows];
                            next[idx] = { ...row, name: e.target.value };
                            setParamRows(next);
                          }}
                        />
                        <select
                          className="tool-select compact"
                          aria-label={`绑定位置 ${idx + 1}`}
                          value={row.location}
                          onChange={(e) => {
                            const next = [...paramRows];
                            next[idx] = {
                              ...row,
                              location: e.target.value as ToolParamLocation,
                            };
                            setParamRows(next);
                          }}
                        >
                          <option value="path">path</option>
                          <option value="query">query</option>
                          <option value="header">header</option>
                          <option
                            value="body"
                            disabled={
                              httpMethod === "GET" || httpMethod === "DELETE"
                            }
                          >
                            body
                          </option>
                        </select>
                        <select
                          className="tool-select compact"
                          aria-label={`参数类型 ${idx + 1}`}
                          value={row.type}
                          onChange={(e) => {
                            const next = [...paramRows];
                            next[idx] = {
                              ...row,
                              type: e.target.value as ToolParamType,
                            };
                            setParamRows(next);
                          }}
                        >
                          <option value="string">string</option>
                          <option value="integer">integer</option>
                          <option value="number">number</option>
                          <option value="boolean">boolean</option>
                          <option value="object">object</option>
                          <option value="array">array</option>
                        </select>
                        <label className="tool-inline-check">
                          <input
                            type="checkbox"
                            checked={row.required}
                            onChange={(e) => {
                              const next = [...paramRows];
                              next[idx] = {
                                ...row,
                                required: e.target.checked,
                              };
                              setParamRows(next);
                            }}
                          />
                          必填
                        </label>
                        <input
                          aria-label={`参数说明 ${idx + 1}`}
                          placeholder="参数说明（可选）"
                          value={row.description}
                          onChange={(e) => {
                            const next = [...paramRows];
                            next[idx] = { ...row, description: e.target.value };
                            setParamRows(next);
                          }}
                        />
                        <button
                          type="button"
                          className="btn-danger-text"
                          aria-label="删除参数"
                          onClick={() =>
                            setParamRows(paramRows.filter((_, i) => i !== idx))
                          }
                        >
                          删
                        </button>
                      </div>
                    ))}
                  </div>
                )}
                <button
                  type="button"
                  className="btn-small"
                  onClick={() =>
                    setParamRows([
                      ...paramRows,
                      {
                        name: "",
                        location:
                          httpMethod === "GET" || httpMethod === "DELETE"
                            ? "query"
                            : "body",
                        type: "string",
                        required: false,
                        description: "",
                      },
                    ])
                  }
                >
                  ＋ 添加入参
                </button>
              </div>
            ) : (
              <div className="form-grid-2">
                <label>
                  <span>parameters_schema_json</span>
                  <textarea
                    rows={6}
                    className="mono-textarea"
                    value={schemaText}
                    onChange={(e) => setSchemaText(e.target.value)}
                  />
                </label>
                <label>
                  <span>param_bindings_json</span>
                  <textarea
                    rows={6}
                    className="mono-textarea"
                    value={bindingsText}
                    onChange={(e) => setBindingsText(e.target.value)}
                  />
                </label>
              </div>
            )}
          </fieldset>

          {/* 第三段：请求头与鉴权凭据（支持多组 KV 与编辑态安全轮换） */}
          <fieldset className="tool-form-section">
            <legend>3. 请求头与鉴权凭据（公共接口强制脱敏）</legend>

            <div className="tool-kv-editor-block">
              <div className="tool-kv-editor-head">
                <span>静态非敏感请求头（Static Headers）</span>
                <button
                  type="button"
                  className="btn-small"
                  onClick={() =>
                    setStaticHeaders([
                      ...staticHeaders,
                      { id: nextRowId(), key: "", value: "" },
                    ])
                  }
                >
                  ＋ 添加请求头
                </button>
              </div>
              {staticHeaders.map((row, idx) => (
                <div key={row.id} className="tool-kv-draft-row">
                  <input
                    placeholder="Header 名，如 Accept"
                    value={row.key}
                    onChange={(e) => {
                      const next = [...staticHeaders];
                      next[idx] = { ...row, key: e.target.value };
                      setStaticHeaders(next);
                    }}
                  />
                  <input
                    placeholder="值，如 application/json"
                    value={row.value}
                    onChange={(e) => {
                      const next = [...staticHeaders];
                      next[idx] = { ...row, value: e.target.value };
                      setStaticHeaders(next);
                    }}
                  />
                  <button
                    type="button"
                    className="btn-danger-text"
                    onClick={() =>
                      setStaticHeaders(
                        staticHeaders.filter((_, i) => i !== idx),
                      )
                    }
                  >
                    移除
                  </button>
                </div>
              ))}
            </div>

            <div className="tool-kv-editor-block">
              <div className="tool-kv-editor-head">
                <span>鉴权请求头（Auth Headers · 仅 Worker 运行时注入）</span>
                <button
                  type="button"
                  className="btn-small"
                  onClick={() =>
                    setNewAuthHeaders([
                      ...newAuthHeaders,
                      { id: nextRowId(), key: "", value: "" },
                    ])
                  }
                >
                  ＋ 新增鉴权头
                </button>
              </div>
              {existingAuthHeaders.map((item, idx) => (
                <div key={item.key} className="tool-auth-existing-row">
                  <code className="tool-auth-key">{item.key}</code>
                  <div
                    className="mode-switch tool-auth-action-switch"
                    role="radiogroup"
                    aria-label={`${item.key} 凭据操作`}
                  >
                    {(
                      [
                        { id: "keep", label: "保留原值" },
                        { id: "replace", label: "替换" },
                        { id: "remove", label: "删除" },
                      ] as const
                    ).map((opt) => (
                      <button
                        key={opt.id}
                        type="button"
                        role="radio"
                        aria-checked={item.action === opt.id}
                        className={`${item.action === opt.id ? "active" : ""} ${
                          opt.id === "remove" ? "danger" : ""
                        }`}
                        onClick={() => {
                          const next = [...existingAuthHeaders];
                          next[idx] = { ...item, action: opt.id };
                          setExistingAuthHeaders(next);
                        }}
                      >
                        {opt.label}
                      </button>
                    ))}
                  </div>
                  {item.action === "replace" && (
                    <input
                      type="password"
                      placeholder="输入新的鉴权值"
                      value={item.newValue}
                      onChange={(e) => {
                        const next = [...existingAuthHeaders];
                        next[idx] = { ...item, newValue: e.target.value };
                        setExistingAuthHeaders(next);
                      }}
                    />
                  )}
                </div>
              ))}
              {newAuthHeaders.map((row, idx) => (
                <div key={row.id} className="tool-kv-draft-row">
                  <input
                    placeholder="Header 名，如 Authorization"
                    value={row.key}
                    onChange={(e) => {
                      const next = [...newAuthHeaders];
                      next[idx] = { ...row, key: e.target.value };
                      setNewAuthHeaders(next);
                    }}
                  />
                  <input
                    type="password"
                    placeholder={
                      mode === "clone"
                        ? "请重新填写密钥（不复制原密钥）"
                        : "Bearer sk-..."
                    }
                    value={row.value}
                    onChange={(e) => {
                      const next = [...newAuthHeaders];
                      next[idx] = { ...row, value: e.target.value };
                      setNewAuthHeaders(next);
                    }}
                  />
                  <button
                    type="button"
                    className="btn-danger-text"
                    onClick={() =>
                      setNewAuthHeaders(
                        newAuthHeaders.filter((_, i) => i !== idx),
                      )
                    }
                  >
                    移除
                  </button>
                </div>
              ))}
            </div>

            <div className="tool-kv-editor-block">
              <div className="tool-kv-editor-head">
                <span>鉴权查询参数（Auth Query）</span>
                <button
                  type="button"
                  className="btn-small"
                  onClick={() =>
                    setNewAuthQueries([
                      ...newAuthQueries,
                      { id: nextRowId(), key: "", value: "" },
                    ])
                  }
                >
                  ＋ 新增 Query 凭据
                </button>
              </div>
              {existingAuthQueries.map((item, idx) => (
                <div key={item.key} className="tool-auth-existing-row">
                  <code className="tool-auth-key">{item.key}</code>
                  <div
                    className="mode-switch tool-auth-action-switch"
                    role="radiogroup"
                    aria-label={`${item.key} Query 凭据操作`}
                  >
                    {(
                      [
                        { id: "keep", label: "保留原值" },
                        { id: "replace", label: "替换" },
                        { id: "remove", label: "删除" },
                      ] as const
                    ).map((opt) => (
                      <button
                        key={opt.id}
                        type="button"
                        role="radio"
                        aria-checked={item.action === opt.id}
                        className={`${item.action === opt.id ? "active" : ""} ${
                          opt.id === "remove" ? "danger" : ""
                        }`}
                        onClick={() => {
                          const next = [...existingAuthQueries];
                          next[idx] = { ...item, action: opt.id };
                          setExistingAuthQueries(next);
                        }}
                      >
                        {opt.label}
                      </button>
                    ))}
                  </div>
                  {item.action === "replace" && (
                    <input
                      type="password"
                      placeholder="输入新的 Query 密钥"
                      value={item.newValue}
                      onChange={(e) => {
                        const next = [...existingAuthQueries];
                        next[idx] = { ...item, newValue: e.target.value };
                        setExistingAuthQueries(next);
                      }}
                    />
                  )}
                </div>
              ))}
              {newAuthQueries.map((row, idx) => (
                <div key={row.id} className="tool-kv-draft-row">
                  <input
                    placeholder="参数名，如 api_key"
                    value={row.key}
                    onChange={(e) => {
                      const next = [...newAuthQueries];
                      next[idx] = { ...row, key: e.target.value };
                      setNewAuthQueries(next);
                    }}
                  />
                  <input
                    type="password"
                    placeholder={
                      mode === "clone"
                        ? "请重新填写密钥（不复制原密钥）"
                        : "输入密钥"
                    }
                    value={row.value}
                    onChange={(e) => {
                      const next = [...newAuthQueries];
                      next[idx] = { ...row, value: e.target.value };
                      setNewAuthQueries(next);
                    }}
                  />
                  <button
                    type="button"
                    className="btn-danger-text"
                    onClick={() =>
                      setNewAuthQueries(
                        newAuthQueries.filter((_, i) => i !== idx),
                      )
                    }
                  >
                    移除
                  </button>
                </div>
              ))}
            </div>
          </fieldset>

          {/* 第四段：执行策略与可见性 */}
          <fieldset className="tool-form-section">
            <legend>4. 执行安全策略与共享范围</legend>
            <div className="tool-field-block">
              <span className="tool-field-label">可见范围</span>
              <div
                className="tool-choice-cards"
                role="radiogroup"
                aria-label="可见范围"
              >
                {(
                  [
                    {
                      id: "private",
                      title: "私有 private",
                      desc: "仅自己可见与调用",
                    },
                    {
                      id: "protected",
                      title: "受保护 protected",
                      desc: "全员可见，授权后可调",
                    },
                    {
                      id: "public",
                      title: "公开 public",
                      desc: "全员可见且直接可用",
                    },
                  ] as const
                ).map((opt) => (
                  <button
                    key={opt.id}
                    type="button"
                    role="radio"
                    aria-checked={visibility === opt.id}
                    className={`tool-choice-card ${
                      visibility === opt.id ? "active" : ""
                    }`}
                    onClick={() => setVisibility(opt.id)}
                  >
                    <strong>{opt.title}</strong>
                    <small>{opt.desc}</small>
                  </button>
                ))}
              </div>
            </div>

            <div className="tool-field-block">
              <span className="tool-field-label">读写副作用</span>
              <div
                className="mode-switch tool-side-effect-switch"
                role="radiogroup"
                aria-label="读写副作用"
              >
                {(
                  [
                    { id: "read", label: "只读查询 (read)" },
                    { id: "write", label: "写入变更 (write)" },
                  ] as const
                ).map((opt) => (
                  <button
                    key={opt.id}
                    type="button"
                    role="radio"
                    aria-checked={sideEffect === opt.id}
                    className={`${sideEffect === opt.id ? "active" : ""} ${
                      opt.id === "write" ? "is-write" : ""
                    }`}
                    onClick={() => {
                      setSideEffect(opt.id);
                      setRequireConfirmation(opt.id === "write");
                      setIdempotent(opt.id === "read");
                    }}
                  >
                    {opt.label}
                  </button>
                ))}
              </div>
            </div>

            <div className="form-grid-2">
              <label>
                <span>超时上限（1 ~ 60 秒）</span>
                <input
                  type="number"
                  min={1}
                  max={60}
                  step="0.5"
                  value={timeoutSeconds}
                  onChange={(e) => setTimeoutSeconds(Number(e.target.value))}
                />
              </label>
              <label>
                <span>响应体字节上限（1024 ~ 2097152）</span>
                <input
                  type="number"
                  min={1024}
                  max={2097152}
                  step={1024}
                  value={maxResponseBytes}
                  onChange={(e) => setMaxResponseBytes(Number(e.target.value))}
                />
              </label>
            </div>

            <div className="tool-checks-row">
              {sideEffect === "write" && (
                <label className="checkbox-inline">
                  <input
                    type="checkbox"
                    checked={requireConfirmation}
                    onChange={(e) => setRequireConfirmation(e.target.checked)}
                  />
                  <span>执行写入前暂停等待人工确认（推荐）</span>
                </label>
              )}
              <label className="checkbox-inline">
                <input
                  type="checkbox"
                  checked={idempotent}
                  onChange={(e) => setIdempotent(e.target.checked)}
                />
                <span>远端接口具备幂等保证（超时可安全重试）</span>
              </label>
            </div>
          </fieldset>
        </div>

        <div className="drawer-actions">
          <button
            type="button"
            className="btn-ghost"
            disabled={busy}
            onClick={onClose}
          >
            取消
          </button>
          <button type="submit" className="btn-primary" disabled={busy}>
            {busy
              ? "提交中..."
              : mode === "edit"
                ? "保存修改"
                : "保存并注册"}
          </button>
        </div>
      </form>
    </dialog>
  );
}
