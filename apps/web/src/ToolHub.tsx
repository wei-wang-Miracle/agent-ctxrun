import React, { useCallback, useEffect, useState } from "react";
import {
  buildDefaultSchemaAndBindings,
  createTool,
  deleteTool,
  grantToolToUser,
  listTools,
  patchTool,
  testRunTool,
  type ToolRecord,
  type ToolTestRunResult,
} from "./tool-hub/api";

export function ToolHub({ currentUser }: { currentUser: string }) {
  const [scope, setScope] = useState<"usable" | "mine" | "public">("usable");
  const [items, setItems] = useState<ToolRecord[]>([]);
  const [selectedId, setSelectedId] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [creating, setCreating] = useState(false);
  const [testArgs, setTestArgs] = useState("{}");
  const [testResult, setTestResult] = useState<ToolTestRunResult | null>(null);
  const [grantUser, setGrantUser] = useState("");
  const [form, setForm] = useState({
    name: "",
    display_name: "",
    description: "",
    http_method: "GET" as "GET" | "POST" | "PUT" | "PATCH" | "DELETE",
    url_template: "https://api.example.com/v1/items",
    visibility: "private" as "private" | "protected" | "public",
    side_effect: "read" as "read" | "write",
    require_confirmation: false,
    auth_header_key: "",
    auth_header_val: "",
    auth_query_key: "",
    auth_query_val: "",
    parameters_schema_text: "",
    param_bindings_text: "",
  });

  const reload = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const list = await listTools(scope);
      setItems(list);
      setSelectedId((prev) =>
        list.some((t) => t.tool_id === prev) ? prev : list[0]?.tool_id || "",
      );
    } catch (e) {
      setError(e instanceof Error ? e.message : "加载 Tool 列表失败");
    } finally {
      setLoading(false);
    }
  }, [scope]);

  useEffect(() => {
    void reload();
  }, [reload]);

  const selected = items.find((t) => t.tool_id === selectedId);

  async function handleCreate(e: React.FormEvent) {
    e.preventDefault();
    setError("");
    try {
      const defaults = buildDefaultSchemaAndBindings(form.url_template.trim());
      let parameters_schema_json = defaults.parameters_schema_json;
      let param_bindings_json = defaults.param_bindings_json;
      if (form.parameters_schema_text.trim()) {
        parameters_schema_json = JSON.parse(form.parameters_schema_text);
      }
      if (form.param_bindings_text.trim()) {
        param_bindings_json = JSON.parse(form.param_bindings_text);
      }
      const auth_headers_json =
        form.auth_header_key.trim() && form.auth_header_val
          ? { [form.auth_header_key.trim()]: form.auth_header_val }
          : undefined;
      const auth_query_json =
        form.auth_query_key.trim() && form.auth_query_val
          ? { [form.auth_query_key.trim()]: form.auth_query_val }
          : undefined;
      const created = await createTool({
        name: form.name.trim(),
        display_name: form.display_name.trim() || form.name.trim(),
        description: form.description.trim(),
        http_method: form.http_method,
        url_template: form.url_template.trim(),
        parameters_schema_json,
        param_bindings_json,
        visibility: form.visibility,
        side_effect: form.side_effect,
        idempotent: form.side_effect === "read",
        require_confirmation:
          form.side_effect === "write" ? form.require_confirmation : false,
        auth_headers_json,
        auth_query_json,
      });
      setCreating(false);
      await reload();
      setSelectedId(created.tool_id);
    } catch (err) {
      setError(err instanceof Error ? err.message : "创建 Tool 失败");
    }
  }

  async function handleTestRun() {
    if (!selected) return;
    setError("");
    setTestResult(null);
    let parsed: Record<string, unknown> = {};
    try {
      parsed = JSON.parse(testArgs || "{}");
    } catch {
      setError("试调参数必须是合法 JSON 对象");
      return;
    }
    try {
      const res = await testRunTool(selected.tool_id, parsed);
      setTestResult(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : "在线试调失败");
    }
  }

  async function handleToggleStatus() {
    if (!selected) return;
    setError("");
    try {
      await patchTool(selected.tool_id, {
        status: selected.status === "active" ? "disabled" : "active",
      });
      await reload();
    } catch (err) {
      setError(err instanceof Error ? err.message : "更新状态失败");
    }
  }

  async function handleDelete() {
    if (!selected) return;
    setError("");
    try {
      await deleteTool(selected.tool_id);
      await reload();
    } catch (err) {
      setError(err instanceof Error ? err.message : "删除失败");
    }
  }

  async function handleGrant() {
    if (!selected || !grantUser.trim()) return;
    setError("");
    try {
      await grantToolToUser(selected.tool_id, grantUser.trim());
      setGrantUser("");
    } catch (err) {
      setError(err instanceof Error ? err.message : "授权失败");
    }
  }

  return (
    <div className="tool-hub-shell">
      <div className="tool-hub-toolbar">
        <div className="tool-hub-tabs">
          {(["usable", "mine", "public"] as const).map((tab) => (
            <button
              key={tab}
              type="button"
              className={`tool-hub-tab ${scope === tab ? "active" : ""}`}
              onClick={() => setScope(tab)}
            >
              {tab === "usable" ? "可用" : tab === "mine" ? "我创建的" : "公开目录"}
            </button>
          ))}
        </div>
        <button
          type="button"
          className="tool-hub-action"
          onClick={() => setCreating((v) => !v)}
        >
          {creating ? "取消新建" : "＋ 注册 HTTP Tool"}
        </button>
      </div>

      {error && <div className="tool-hub-error">{error}</div>}

      <div className="tool-hub-body">
        <aside className="tool-hub-list">
          {loading && <div className="tool-hub-empty">加载中…</div>}
          {!loading && items.length === 0 && (
            <div className="tool-hub-empty">暂无已注册 Tool</div>
          )}
          {items.map((tool) => (
            <button
              key={tool.tool_id}
              type="button"
              className={`tool-hub-item ${selectedId === tool.tool_id ? "selected" : ""}`}
              onClick={() => {
                setCreating(false);
                setTestResult(null);
                setSelectedId(tool.tool_id);
              }}
            >
              <div className="tool-hub-item-head">
                <span className="tool-hub-method">{tool.http_method}</span>
                <b>{tool.display_name}</b>
              </div>
              <div className="tool-hub-item-meta">
                <code>{tool.name}</code>
                <span>{tool.side_effect === "write" ? "写" : "读"}</span>
                <span>{tool.status === "active" ? "启用" : "停用"}</span>
                <span>{tool.visibility}</span>
              </div>
            </button>
          ))}
        </aside>

        <section className="tool-hub-detail">
          {creating ? (
            <form className="tool-hub-form" onSubmit={handleCreate}>
              <h3>注册 HTTP API Tool</h3>
              <label>
                工具标识（英文 snake_case）
                <input
                  required
                  value={form.name}
                  onChange={(e) => setForm({ ...form, name: e.target.value })}
                  placeholder="get_order_status"
                />
              </label>
              <label>
                显示名称
                <input
                  required
                  value={form.display_name}
                  onChange={(e) =>
                    setForm({ ...form, display_name: e.target.value })
                  }
                  placeholder="查询订单状态"
                />
              </label>
              <label>
                描述
                <input
                  value={form.description}
                  onChange={(e) =>
                    setForm({ ...form, description: e.target.value })
                  }
                  placeholder="供模型理解该接口用途"
                />
              </label>
              <div className="tool-hub-row">
                <label>
                  方法
                  <select
                    value={form.http_method}
                    onChange={(e) =>
                      setForm({
                        ...form,
                        http_method: e.target.value as typeof form.http_method,
                      })
                    }
                  >
                    {["GET", "POST", "PUT", "PATCH", "DELETE"].map((m) => (
                      <option key={m}>{m}</option>
                    ))}
                  </select>
                </label>
                <label>
                  可见性
                  <select
                    value={form.visibility}
                    onChange={(e) =>
                      setForm({
                        ...form,
                        visibility: e.target.value as typeof form.visibility,
                      })
                    }
                  >
                    <option value="private">private</option>
                    <option value="protected">protected</option>
                    <option value="public">public</option>
                  </select>
                </label>
                <label>
                  副作用
                  <select
                    value={form.side_effect}
                    onChange={(e) => {
                      const next = e.target.value as "read" | "write";
                      setForm({
                        ...form,
                        side_effect: next,
                        require_confirmation: next === "write",
                      });
                    }}
                  >
                    <option value="read">只读 (read)</option>
                    <option value="write">写入 (write)</option>
                  </select>
                </label>
              </div>
              <label>
                URL 模板
                <input
                  required
                  value={form.url_template}
                  onChange={(e) =>
                    setForm({ ...form, url_template: e.target.value })
                  }
                />
              </label>
              <div className="tool-hub-row">
                <label>
                  参数 Schema JSON（留空则按 URL 占位符自动生成）
                  <input
                    value={form.parameters_schema_text}
                    onChange={(e) =>
                      setForm({ ...form, parameters_schema_text: e.target.value })
                    }
                    placeholder='{"type":"object","properties":{}}'
                  />
                </label>
                <label>
                  参数绑定 JSON（留空则按 path 自动绑定）
                  <input
                    value={form.param_bindings_text}
                    onChange={(e) =>
                      setForm({ ...form, param_bindings_text: e.target.value })
                    }
                    placeholder='{"order_id":"path"}'
                  />
                </label>
              </div>
              {form.side_effect === "write" && (
                <label className="tool-hub-check">
                  <input
                    type="checkbox"
                    checked={form.require_confirmation}
                    onChange={(e) =>
                      setForm({ ...form, require_confirmation: e.target.checked })
                    }
                  />
                  调用前需要人工确认（recommended）
                </label>
              )}
              <div className="tool-hub-row">
                <label>
                  鉴权 Header 名（可选）
                  <input
                    value={form.auth_header_key}
                    onChange={(e) =>
                      setForm({ ...form, auth_header_key: e.target.value })
                    }
                    placeholder="Authorization"
                  />
                </label>
                <label>
                  鉴权 Header 值
                  <input
                    type="password"
                    value={form.auth_header_val}
                    onChange={(e) =>
                      setForm({ ...form, auth_header_val: e.target.value })
                    }
                  />
                </label>
              </div>
              <div className="tool-hub-row">
                <label>
                  鉴权 Query 名（可选）
                  <input
                    value={form.auth_query_key}
                    onChange={(e) =>
                      setForm({ ...form, auth_query_key: e.target.value })
                    }
                    placeholder="api_key"
                  />
                </label>
                <label>
                  鉴权 Query 值
                  <input
                    type="password"
                    value={form.auth_query_val}
                    onChange={(e) =>
                      setForm({ ...form, auth_query_val: e.target.value })
                    }
                  />
                </label>
              </div>
              <button type="submit" className="tool-hub-action">
                保存注册
              </button>
            </form>
          ) : selected ? (
            <div className="tool-hub-card">
              <div className="tool-hub-detail-head">
                <div>
                  <h3>
                    {selected.display_name}{" "}
                    <span className="tool-hub-method">{selected.http_method}</span>
                  </h3>
                  <p className="tool-hub-muted">{selected.description || "暂无描述"}</p>
                </div>
                {selected.owner_user_id === currentUser && (
                  <div className="tool-hub-actions">
                    <button
                      type="button"
                      className="tool-hub-action"
                      onClick={() => void handleToggleStatus()}
                    >
                      {selected.status === "active" ? "停用" : "启用"}
                    </button>
                    <button
                      type="button"
                      className="tool-hub-action danger"
                      onClick={() => void handleDelete()}
                    >
                      删除
                    </button>
                  </div>
                )}
              </div>

              <div className="tool-hub-kv">
                <div>
                  <span>URL 模板</span>
                  <code>{selected.url_template}</code>
                </div>
                <div>
                  <span>副作用 / 确认</span>
                  <code>
                    {selected.side_effect} /{" "}
                    {selected.require_confirmation ? "需人工确认" : "直接执行"}
                  </code>
                </div>
                <div>
                  <span>鉴权 Header（已脱敏）</span>
                  <code>
                    {Object.keys(selected.auth_headers_masked || {}).length
                      ? Object.entries(selected.auth_headers_masked || {})
                          .map(([k, v]) => `${k}: ${v}`)
                          .join(", ")
                      : "无"}
                  </code>
                </div>
                <div>
                  <span>鉴权 Query（已脱敏）</span>
                  <code>
                    {Object.keys(selected.auth_query_masked || {}).length
                      ? Object.entries(selected.auth_query_masked || {})
                          .map(([k, v]) => `${k}=${v}`)
                          .join(", ")
                      : "无"}
                  </code>
                </div>
              </div>

              {selected.owner_user_id === currentUser &&
                selected.visibility === "protected" && (
                  <div className="tool-hub-grant">
                    <span>个人直授</span>
                    <input
                      value={grantUser}
                      onChange={(e) => setGrantUser(e.target.value)}
                      placeholder="输入被授权 user_id，如 bob"
                    />
                    <button
                      type="button"
                      className="tool-hub-action"
                      onClick={() => void handleGrant()}
                    >
                      授权
                    </button>
                  </div>
                )}

              <div className="tool-hub-testrun">
                <h4>在线试调（走 Worker SSRF 校验）</h4>
                <textarea
                  rows={3}
                  value={testArgs}
                  onChange={(e) => setTestArgs(e.target.value)}
                  placeholder='{"order_id": "1001"}'
                />
                <button
                  type="button"
                  className="tool-hub-action"
                  onClick={() => void handleTestRun()}
                >
                  发起试调
                </button>
                {testResult && (
                  <pre className="tool-hub-result">
                    {`状态: ${testResult.ok ? "成功" : "拦截/失败"} (HTTP ${testResult.status_code ?? "-"} · ${testResult.elapsed_ms}ms)\n预览地址: ${testResult.preview_url}\n${testResult.error_message ? `错误: ${testResult.error_message}\n` : ""}${testResult.payload}`}
                  </pre>
                )}
              </div>
            </div>
          ) : (
            <div className="tool-hub-empty">从左侧选择一个 Tool 查看详情或点击右上角注册</div>
          )}
        </section>
      </div>
    </div>
  );
}
