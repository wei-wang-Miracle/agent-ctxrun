/** Tool 详情与权限卡（亮色契约工作区）：高亮 URL、入参契约表、就地改分类、二次确认删除及直授列表管理。 */
import { useCallback, useEffect, useMemo, useState, type FormEvent } from "react";
import {
  CategoryCombobox,
  PRESET_TOOL_CATEGORIES,
} from "../components/CategoryCombobox";
import {
  TOOL_VISIBILITY_LABELS,
  buildToolParamRows,
  extractUrlHost,
  grantToolToUser,
  listToolUserGrants,
  revokeToolUserGrant,
  type ToolCategoryItem,
  type ToolRecord,
  type ToolUserGrantItem,
} from "./api";

interface ToolDetailPaneProps {
  tool: ToolRecord;
  currentUser: string;
  categories: ToolCategoryItem[];
  onEdit: () => void;
  onClone: () => void;
  onToggleStatus: () => Promise<void>;
  onUpdateCategory: (nextCategoryId: string) => Promise<void>;
  onDelete: () => Promise<void>;
  onError: (msg: string) => void;
}

type DetailTab = "contract" | "grants";

function renderHighlightedUrl(urlTemplate: string) {
  const parts = urlTemplate.split(/(\{[a-zA-Z0-9_]+\})/g);
  return parts.map((part, idx) =>
    /^\{[a-zA-Z0-9_]+\}$/.test(part) ? (
      <mark key={idx} className="tool-url-param">
        {part}
      </mark>
    ) : (
      <span key={idx}>{part}</span>
    ),
  );
}

export function ToolDetailPane({
  tool,
  currentUser,
  categories,
  onEdit,
  onClone,
  onToggleStatus,
  onUpdateCategory,
  onDelete,
  onError,
}: ToolDetailPaneProps) {
  const isOwner = tool.owner_user_id === currentUser;
  const [subTab, setSubTab] = useState<DetailTab>("contract");
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [copiedKey, setCopiedKey] = useState<"" | "slug" | "url">("");
  const [editingCat, setEditingCat] = useState(false);

  const [grants, setGrants] = useState<ToolUserGrantItem[]>([]);
  const [grantsLoading, setGrantsLoading] = useState(false);
  const [grantUser, setGrantUser] = useState("");
  const [busyAction, setBusyAction] = useState(false);

  useEffect(() => {
    setConfirmDelete(false);
    setEditingCat(false);
    setSubTab("contract");
  }, [tool.tool_id]);

  const loadGrants = useCallback(async () => {
    if (!isOwner || tool.visibility !== "protected") {
      setGrants([]);
      return;
    }
    setGrantsLoading(true);
    try {
      const items = await listToolUserGrants(tool.tool_id);
      setGrants(items);
    } catch (err) {
      onError(err instanceof Error ? err.message : "加载直授名单失败");
    } finally {
      setGrantsLoading(false);
    }
  }, [isOwner, tool.tool_id, tool.visibility, onError]);

  useEffect(() => {
    if (subTab === "grants") {
      void loadGrants();
    }
  }, [subTab, loadGrants]);

  const paramRows = useMemo(
    () =>
      buildToolParamRows(tool.parameters_schema_json, tool.param_bindings_json),
    [tool.parameters_schema_json, tool.param_bindings_json],
  );

  const staticHeaderEntries = Object.entries(tool.static_headers_json || {});
  const authHeaderEntries = Object.entries(tool.auth_headers_masked || {});
  const authQueryEntries = Object.entries(tool.auth_query_masked || {});
  const host = extractUrlHost(tool.url_template);

  async function copyText(kind: "slug" | "url", text: string) {
    try {
      await navigator.clipboard.writeText(text);
      setCopiedKey(kind);
      setTimeout(() => setCopiedKey(""), 1600);
    } catch {
      // 忽略剪贴板不可用环境
    }
  }

  async function handleGrantSubmit(e: FormEvent) {
    e.preventDefault();
    const target = grantUser.trim();
    if (!target) return;
    setBusyAction(true);
    try {
      await grantToolToUser(tool.tool_id, target);
      setGrantUser("");
      await loadGrants();
    } catch (err) {
      onError(err instanceof Error ? err.message : "授权失败");
    } finally {
      setBusyAction(false);
    }
  }

  async function handleRevokeUser(userId: string) {
    setBusyAction(true);
    try {
      await revokeToolUserGrant(tool.tool_id, userId);
      await loadGrants();
    } catch (err) {
      onError(err instanceof Error ? err.message : "撤销授权失败");
    } finally {
      setBusyAction(false);
    }
  }

  return (
    <div className="tool-detail-card">
      {/* 顶部身份与动作头 */}
      <header className="tool-detail-header">
        <div className="tool-detail-badges">
          <span
            className={`tool-method-badge method-${tool.http_method.toLowerCase()}`}
          >
            {tool.http_method}
          </span>
          <span className={`tool-status-pill ${tool.status}`}>
            <i className="dot" aria-hidden="true" />
            {tool.status === "active" ? "已启用" : "已停用"}
          </span>
          <span className={`vis-badge ${tool.visibility}`}>
            {TOOL_VISIBILITY_LABELS[tool.visibility]}
          </span>
          <span className="tool-host-pill">{host}</span>

          {isOwner && editingCat ? (
            <div className="tool-inline-cat-editor">
              <CategoryCombobox
                compact
                commitOnBlur={false}
                value={tool.category_id}
                categories={categories}
                presets={PRESET_TOOL_CATEGORIES}
                ariaLabel="快速切换分类"
                onChange={(nextCat) => {
                  setEditingCat(false);
                  if (nextCat && nextCat !== tool.category_id) {
                    void onUpdateCategory(nextCat);
                  }
                }}
              />
              <button
                type="button"
                className="btn-link"
                onClick={() => setEditingCat(false)}
              >
                完成
              </button>
            </div>
          ) : (
            <button
              type="button"
              className="cat-badge tool-cat-trigger"
              disabled={!isOwner}
              title={isOwner ? "点击快速调整分类" : "当前分类"}
              onClick={() => isOwner && setEditingCat(true)}
            >
              {tool.category_name || "通用能力"}
              {isOwner && <span aria-hidden="true"> ✎</span>}
            </button>
          )}
        </div>

        <div className="tool-detail-title-row">
          <div>
            <h2>{tool.display_name}</h2>
            <div className="tool-detail-slug-line">
              <code>{tool.name}</code>
              <button
                type="button"
                className="btn-link"
                onClick={() => void copyText("slug", tool.name)}
              >
                {copiedKey === "slug" ? "已复制" : "复制标识"}
              </button>
              <span className="sep">·</span>
              <span>作者 {tool.owner_user_id}</span>
              {tool.updated_at && (
                <>
                  <span className="sep">·</span>
                  <span>
                    更新于 {new Date(tool.updated_at).toLocaleString("zh-CN")}
                  </span>
                </>
              )}
            </div>
          </div>

          <div className="tool-detail-actions">
            <button
              type="button"
              className="btn-small"
              onClick={onClone}
              title="以此配置为模板复制创建新 Tool（不复制敏感密钥）"
            >
              复制
            </button>
            {isOwner && (
              <>
                <button type="button" className="btn-small" onClick={onEdit}>
                  编辑
                </button>
                <button
                  type="button"
                  className="btn-small"
                  onClick={() => void onToggleStatus()}
                >
                  {tool.status === "active" ? "停用" : "启用"}
                </button>
                {!confirmDelete ? (
                  <button
                    type="button"
                    className="btn-small tool-btn-danger"
                    onClick={() => setConfirmDelete(true)}
                  >
                    删除
                  </button>
                ) : (
                  <span className="tool-delete-confirm">
                    <button
                      type="button"
                      className="btn-small tool-btn-danger-solid"
                      onClick={() => void onDelete()}
                    >
                      确认删除
                    </button>
                    <button
                      type="button"
                      className="btn-small"
                      onClick={() => setConfirmDelete(false)}
                    >
                      取消
                    </button>
                  </span>
                )}
              </>
            )}
          </div>
        </div>

        <p className="tool-detail-desc">
          {tool.description || "暂无接口描述"}
        </p>

        {tool.tags && tool.tags.length > 0 && (
          <div className="tool-detail-tags">
            {tool.tags.map((tag) => (
              <span key={tag} className="tag-pill">
                #{tag}
              </span>
            ))}
          </div>
        )}
      </header>

      {/* 内部子页签：契约总览 / 权限与共享 */}
      <div className="tool-detail-tabs" role="tablist" aria-label="Tool 详情视图">
        <button
          type="button"
          role="tab"
          aria-selected={subTab === "contract"}
          className={subTab === "contract" ? "active" : ""}
          onClick={() => setSubTab("contract")}
        >
          接口契约与鉴权
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={subTab === "grants"}
          className={subTab === "grants" ? "active" : ""}
          onClick={() => setSubTab("grants")}
        >
          权限与共享
        </button>
      </div>

      {subTab === "contract" ? (
        <div className="tool-detail-section-stack" role="tabpanel">
          {/* 1. 目标端点 URL */}
          <div className="tool-endpoint-box">
            <span className="tool-endpoint-label">请求模板</span>
            <code className="tool-endpoint-url">
              {renderHighlightedUrl(tool.url_template)}
            </code>
            <button
              type="button"
              className="btn-small"
              onClick={() => void copyText("url", tool.url_template)}
            >
              {copiedKey === "url" ? "已复制" : "复制 URL"}
            </button>
          </div>

          {/* 2. 可视化入参契约表 */}
          <div className="tool-contract-block">
            <div className="tool-block-head">
              <h4>入参契约（{paramRows.length}）</h4>
              <span className="tool-hub-muted">
                严格校验 additionalProperties: false
              </span>
            </div>

            {paramRows.length === 0 ? (
              <div className="tool-contract-empty">
                该接口无需入参（空参数对象）。
              </div>
            ) : (
              <div className="tool-table-scroll">
                <table className="tool-param-table">
                  <thead>
                    <tr>
                      <th>参数名</th>
                      <th>位置</th>
                      <th>类型</th>
                      <th>必填</th>
                      <th>说明</th>
                    </tr>
                  </thead>
                  <tbody>
                    {paramRows.map((row) => (
                      <tr key={row.name}>
                        <td>
                          <code>{row.name}</code>
                        </td>
                        <td>
                          <span className={`tool-loc-badge loc-${row.location}`}>
                            {row.location}
                          </span>
                        </td>
                        <td>
                          <code className="mono-muted">{row.type}</code>
                        </td>
                        <td>{row.required ? "必填" : "可选"}</td>
                        <td>{row.description || "—"}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}

            <details className="tool-raw-schema-details">
              <summary>查看原始 JSON Schema 与位置绑定</summary>
              <pre>
                {JSON.stringify(
                  {
                    parameters_schema_json: tool.parameters_schema_json || {},
                    param_bindings_json: tool.param_bindings_json || {},
                  },
                  null,
                  2,
                )}
              </pre>
            </details>
          </div>

          {/* 3. 运行策略与脱敏凭据 */}
          <div className="tool-contract-block">
            <div className="tool-block-head">
              <h4>安全策略与请求头配置</h4>
              <div className="tool-policy-strip" aria-label="执行安全策略标记">
                <span
                  className={`tool-policy-tag ${
                    tool.side_effect === "write" ? "tone-warn" : "tone-ok"
                  }`}
                  title={
                    tool.side_effect === "write"
                      ? "会产生远端状态变更"
                      : "仅查询不改数据"
                  }
                >
                  <i className="dot" aria-hidden="true" />
                  {tool.side_effect === "write" ? "写入 write" : "只读 read"}
                </span>
                <span
                  className={`tool-policy-tag ${
                    tool.require_confirmation ? "tone-amber" : "tone-neutral"
                  }`}
                  title={
                    tool.require_confirmation
                      ? "模型调用前暂停等待人工审批"
                      : "模型可直接发起调用"
                  }
                >
                  {tool.require_confirmation ? "⚠ 需人工确认" : "直接执行"}
                </span>
                <span
                  className={`tool-policy-tag ${
                    tool.idempotent ? "tone-ok" : "tone-amber"
                  }`}
                  title={
                    tool.idempotent
                      ? "远端具备幂等保证，超时可安全重试"
                      : "非幂等接口，超时不自动重发"
                  }
                >
                  {tool.idempotent ? "幂等" : "非幂等"}
                </span>
                <span
                  className="tool-policy-tag tone-mono"
                  title="单次请求超时与响应读取字节上限"
                >
                  {tool.timeout_seconds}s ·{" "}
                  {Math.round((tool.max_response_bytes || 0) / 1024)} KiB
                </span>
              </div>
            </div>

            <div className="tool-hub-kv">
              <div>
                <span>静态请求头</span>
                <div className="tool-kv-chips">
                  {staticHeaderEntries.length ? (
                    staticHeaderEntries.map(([k, v]) => (
                      <span key={k} className="tool-kv-pill">
                        <b>{k}</b>
                        <code>{v}</code>
                      </span>
                    ))
                  ) : (
                    <span className="tool-kv-empty">无</span>
                  )}
                </div>
              </div>
              <div>
                <span>鉴权 Header（已脱敏）</span>
                <div className="tool-kv-chips">
                  {authHeaderEntries.length ? (
                    authHeaderEntries.map(([k, v]) => (
                      <span key={k} className="tool-kv-pill is-secret">
                        <b>{k}</b>
                        <code>{v}</code>
                      </span>
                    ))
                  ) : (
                    <span className="tool-kv-empty">无</span>
                  )}
                </div>
              </div>
              <div>
                <span>鉴权 Query（已脱敏）</span>
                <div className="tool-kv-chips">
                  {authQueryEntries.length ? (
                    authQueryEntries.map(([k, v]) => (
                      <span key={k} className="tool-kv-pill is-secret">
                        <b>{k}</b>
                        <code>{v}</code>
                      </span>
                    ))
                  ) : (
                    <span className="tool-kv-empty">无</span>
                  )}
                </div>
              </div>
            </div>
          </div>
        </div>
      ) : (
        <div className="tool-detail-section-stack" role="tabpanel">
          <div className="tool-grant-summary">
            <div>
              <strong>当前可见性与调用权</strong>
              <p className="tool-hub-muted">
                {tool.visibility === "private"
                  ? "私有工具：仅作者本人可见且可调用。"
                  : tool.visibility === "public"
                    ? "公开工具：所有登录用户均可在工作台浏览与调用。"
                    : "受保护工具：全员可见目录定义，仅作者、个人直授账号与已批准群组成员可调用（含试调）。"}
              </p>
            </div>
            <span
              className={`tool-invoke-pill ${tool.can_invoke ? "ok" : "no"}`}
            >
              {tool.can_invoke ? "当前账号可调用" : "当前账号仅可浏览"}
            </span>
          </div>

          {isOwner && tool.visibility === "protected" && (
            <div className="tool-contract-block">
              <div className="tool-block-head">
                <h4>个人直授名单（{grants.length}）</h4>
              </div>
              <form className="tool-hub-grant" onSubmit={handleGrantSubmit}>
                <input
                  value={grantUser}
                  onChange={(e) => setGrantUser(e.target.value)}
                  placeholder="输入被授权 user_id，如 bob"
                />
                <button
                  type="submit"
                  className="btn-small-primary"
                  disabled={busyAction || !grantUser.trim()}
                >
                  授予调用权
                </button>
              </form>

              {grantsLoading ? (
                <p className="tool-hub-muted">加载授权名单中...</p>
              ) : grants.length === 0 ? (
                <p className="tool-hub-muted">
                  暂无个人直授用户。你也可以通过群组协作接口向团队群组授予该工具调用权。
                </p>
              ) : (
                <div className="tool-grant-list">
                  {grants.map((g) => (
                    <div key={g.grantee_user_id} className="tool-grant-row">
                      <div>
                        <code>{g.grantee_user_id}</code>
                        <span className="tool-hub-muted">
                          {" "}
                          · 由 {g.granted_by_user_id} 授权于{" "}
                          {new Date(g.created_at).toLocaleDateString("zh-CN")}
                        </span>
                      </div>
                      <button
                        type="button"
                        className="btn-danger-text"
                        disabled={busyAction}
                        onClick={() => void handleRevokeUser(g.grantee_user_id)}
                      >
                        撤销
                      </button>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}

          {isOwner && tool.visibility !== "protected" && (
            <p className="tool-hub-muted">
              提示：若需向特定同事或群组精确授权，点击右上角「编辑」将可见范围调整为「受保护 (protected)」。
            </p>
          )}
        </div>
      )}
    </div>
  );
}
