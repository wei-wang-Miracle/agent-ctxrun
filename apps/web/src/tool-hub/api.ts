/** Tool Hub 前端 API 客户端与数据结构助手：所有请求走同源 Gateway `/api/tools*`，由 Cookie 携带身份。 */

import { api, post } from "../api/client";

export type ToolHttpMethod = "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
export type ToolVisibility = "private" | "protected" | "public";
export type ToolSideEffect = "read" | "write";
export type ToolParamLocation = "path" | "query" | "header" | "body";
export type ToolParamType =
  | "string"
  | "number"
  | "integer"
  | "boolean"
  | "object"
  | "array";

export interface ToolRecord {
  tool_id: string;
  name: string;
  display_name: string;
  description: string;
  category_id: string;
  category_name: string;
  tags: string[];
  owner_user_id: string;
  visibility: ToolVisibility;
  status: "active" | "disabled";
  http_method: ToolHttpMethod;
  url_template: string;
  parameters_schema_json?: Record<string, unknown>;
  param_bindings_json?: Record<string, string>;
  static_headers_json?: Record<string, string>;
  auth_headers_masked?: Record<string, string>;
  auth_query_masked?: Record<string, string>;
  auth_header_keys?: string[];
  auth_query_keys?: string[];
  side_effect: ToolSideEffect;
  idempotent: boolean;
  require_confirmation: boolean;
  timeout_seconds: number;
  max_response_bytes: number;
  can_invoke?: boolean;
  created_at?: string;
  updated_at?: string;
}

export interface ToolCategoryItem {
  category_id: string;
  category_name: string;
  count: number;
}

export interface ToolListPage {
  items: ToolRecord[];
  total: number;
  page: number;
  page_size: number;
}

export interface ToolListParams {
  scope?: "usable" | "mine" | "all" | "group";
  category_id?: string;
  tag?: string;
  visibility?: ToolVisibility | "";
  status?: "active" | "disabled" | "";
  side_effect?: ToolSideEffect | "";
  search_keyword?: string;
  page?: number;
  page_size?: number;
}

export interface ToolCreateInput {
  name: string;
  display_name: string;
  description: string;
  category_id?: string;
  tags?: string[];
  visibility: ToolVisibility;
  http_method: ToolHttpMethod;
  url_template: string;
  parameters_schema_json: Record<string, unknown>;
  param_bindings_json: Record<string, string>;
  static_headers_json?: Record<string, string>;
  auth_headers_json?: Record<string, string>;
  auth_query_json?: Record<string, string>;
  side_effect: ToolSideEffect;
  idempotent: boolean;
  require_confirmation: boolean;
  timeout_seconds?: number;
  max_response_bytes?: number;
}

export interface ToolPatchInput {
  name?: string;
  display_name?: string;
  description?: string;
  category_id?: string;
  tags?: string[];
  visibility?: ToolVisibility;
  status?: "active" | "disabled";
  http_method?: ToolHttpMethod;
  url_template?: string;
  parameters_schema_json?: Record<string, unknown>;
  param_bindings_json?: Record<string, string>;
  static_headers_json?: Record<string, string>;
  auth_headers_json?: Record<string, string | null>;
  auth_query_json?: Record<string, string | null>;
  remove_auth_header_keys?: string[];
  remove_auth_query_keys?: string[];
  side_effect?: ToolSideEffect;
  idempotent?: boolean;
  require_confirmation?: boolean;
  timeout_seconds?: number;
  max_response_bytes?: number;
}

export interface ToolUserGrantItem {
  grantee_user_id: string;
  granted_by_user_id: string;
  created_at: string;
}

export interface ToolTestRunResult {
  tool_id: string;
  ok: boolean;
  status_code: number | null;
  elapsed_ms: number;
  preview_url: string;
  payload: string;
  raw_bytes_len: number;
  truncated: boolean;
  error_kind: string | null;
  error_message: string;
}

export interface ToolParamRow {
  name: string;
  location: ToolParamLocation;
  type: ToolParamType;
  required: boolean;
  description: string;
}

export const TOOL_VISIBILITY_LABELS: Record<ToolVisibility, string> = {
  private: "私有",
  protected: "受保护",
  public: "公开",
};

/** 从 URL 模板提取路径 `{param}` 占位符，保持出现顺序去重。 */
export function extractPathPlaceholders(urlTemplate: string): string[] {
  const seen = new Set<string>();
  const result: string[] = [];
  const matches = urlTemplate.matchAll(/\{([a-zA-Z_][a-zA-Z0-9_]*)\}/g);
  for (const m of matches) {
    const key = m[1];
    if (!seen.has(key)) {
      seen.add(key);
      result.push(key);
    }
  }
  return result;
}

/** 从 URL 模板安全抽取域名 Host（用于按上游系统分组展示）。 */
export function extractUrlHost(urlTemplate: string): string {
  const cleaned = urlTemplate.trim();
  const match = cleaned.match(/^https?:\/\/([^/?#]+)/i);
  if (match && match[1]) {
    return match[1].toLowerCase();
  }
  return "未识别域名";
}

/** 按 URL 模板中的 `{param}` 自动推导合法默认 `parameters_schema_json` 与 `param_bindings_json`。 */
export function buildDefaultSchemaAndBindings(urlTemplate: string): {
  parameters_schema_json: Record<string, unknown>;
  param_bindings_json: Record<string, string>;
} {
  const properties: Record<string, { type: string }> = {};
  const required: string[] = [];
  const bindings: Record<string, string> = {};
  for (const key of extractPathPlaceholders(urlTemplate)) {
    properties[key] = { type: "string" };
    required.push(key);
    bindings[key] = "path";
  }
  return {
    parameters_schema_json: {
      type: "object",
      properties,
      ...(required.length ? { required } : {}),
    },
    param_bindings_json: bindings,
  };
}

/** 将后端 `parameters_schema_json` 与 `param_bindings_json` 合并为结构化参数行，用于契约展示、编辑与试调表单。 */
export function buildToolParamRows(
  schema?: Record<string, unknown>,
  bindings?: Record<string, string>,
): ToolParamRow[] {
  const rawProps = (schema?.properties ?? {}) as Record<
    string,
    { type?: unknown; description?: unknown }
  >;
  const reqSet = new Set(
    Array.isArray(schema?.required)
      ? schema.required.filter((item): item is string => typeof item === "string")
      : [],
  );
  const bindingMap = bindings ?? {};
  const validTypes = new Set<ToolParamType>([
    "string",
    "number",
    "integer",
    "boolean",
    "object",
    "array",
  ]);
  const validLocations = new Set<ToolParamLocation>([
    "path",
    "query",
    "header",
    "body",
  ]);

  const rows: ToolParamRow[] = [];
  const seen = new Set<string>();
  for (const [name, prop] of Object.entries(rawProps)) {
    seen.add(name);
    const rawType = typeof prop?.type === "string" ? prop.type : "string";
    const type: ToolParamType = validTypes.has(rawType as ToolParamType)
      ? (rawType as ToolParamType)
      : "string";
    const rawLoc = bindingMap[name] ?? "query";
    const location: ToolParamLocation = validLocations.has(
      rawLoc as ToolParamLocation,
    )
      ? (rawLoc as ToolParamLocation)
      : "query";
    rows.push({
      name,
      location,
      type,
      required: reqSet.has(name),
      description:
        typeof prop?.description === "string" ? prop.description : "",
    });
  }
  for (const [name, loc] of Object.entries(bindingMap)) {
    if (seen.has(name)) continue;
    const location: ToolParamLocation = validLocations.has(
      loc as ToolParamLocation,
    )
      ? (loc as ToolParamLocation)
      : "query";
    rows.push({
      name,
      location,
      type: "string",
      required: reqSet.has(name),
      description: "",
    });
  }
  return rows;
}

/** 将编辑器中的结构化参数行编译为后端严格要求的 Schema 与绑定映射。 */
export function compileToolSchemaAndBindings(rows: ToolParamRow[]): {
  parameters_schema_json: Record<string, unknown>;
  param_bindings_json: Record<string, string>;
} {
  const properties: Record<string, Record<string, unknown>> = {};
  const required: string[] = [];
  const param_bindings_json: Record<string, string> = {};

  for (const row of rows) {
    const key = row.name.trim();
    if (!key) continue;
    const propDef: Record<string, unknown> = { type: row.type };
    if (row.description.trim()) {
      propDef.description = row.description.trim();
    }
    properties[key] = propDef;
    param_bindings_json[key] = row.location;
    if (row.required && !required.includes(key)) {
      required.push(key);
    }
  }

  return {
    parameters_schema_json: {
      type: "object",
      properties,
      ...(required.length ? { required } : {}),
      additionalProperties: false,
    },
    param_bindings_json,
  };
}

/** 基于 Schema 为在线试调生成默认参数初始值。 */
export function buildDefaultTestArgs(
  schema?: Record<string, unknown>,
  bindings?: Record<string, string>,
): Record<string, unknown> {
  const rows = buildToolParamRows(schema, bindings);
  const args: Record<string, unknown> = {};
  for (const row of rows) {
    if (!row.required && row.location !== "path") continue;
    if (row.type === "boolean") args[row.name] = false;
    else if (row.type === "number" || row.type === "integer") args[row.name] = 0;
    else if (row.type === "array") args[row.name] = [];
    else if (row.type === "object") args[row.name] = {};
    else args[row.name] = "";
  }
  return args;
}

/** 保持旧调用兼容（Composer 等只读取可用列表的场景）。 */
export async function listTools(
  scope: "usable" | "mine" | "all" = "usable",
): Promise<ToolRecord[]> {
  const data = await api<ToolListPage>(
    `/tools?scope=${scope}&page=1&page_size=100`,
  );
  return data.items || [];
}

/** Tool Hub 多维分页检索（支持分类、标签、可见性、状态、读写与关键词）。 */
export async function fetchToolCatalog(
  params: ToolListParams = {},
): Promise<ToolListPage> {
  const query = new URLSearchParams();
  query.set("scope", params.scope ?? "usable");
  if (params.category_id && params.category_id !== "all") {
    query.set("category_id", params.category_id);
  }
  if (params.tag) query.set("tag", params.tag);
  if (params.visibility) query.set("visibility", params.visibility);
  if (params.status) query.set("status", params.status);
  if (params.side_effect) query.set("side_effect", params.side_effect);
  if (params.search_keyword?.trim()) {
    query.set("search_keyword", params.search_keyword.trim());
  }
  query.set("page", String(params.page ?? 1));
  query.set("page_size", String(params.page_size ?? 50));
  return api<ToolListPage>(`/tools?${query.toString()}`);
}

export async function listToolCategories(): Promise<ToolCategoryItem[]> {
  return api<ToolCategoryItem[]>("/tools/categories");
}

export async function createTool(payload: ToolCreateInput): Promise<ToolRecord> {
  return post<ToolRecord>("/tools", payload);
}

export async function patchTool(
  toolId: string,
  payload: ToolPatchInput,
): Promise<ToolRecord> {
  return api<ToolRecord>(`/tools/${encodeURIComponent(toolId)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export async function deleteTool(toolId: string): Promise<void> {
  await api(`/tools/${encodeURIComponent(toolId)}`, { method: "DELETE" });
}

export async function testRunTool(
  toolId: string,
  args: Record<string, unknown>,
): Promise<ToolTestRunResult> {
  return post<ToolTestRunResult>(
    `/tools/${encodeURIComponent(toolId)}/test-run`,
    { arguments: args },
  );
}

export async function listToolUserGrants(
  toolId: string,
): Promise<ToolUserGrantItem[]> {
  const data = await api<{ items: ToolUserGrantItem[] }>(
    `/tools/${encodeURIComponent(toolId)}/grants`,
  );
  return data.items || [];
}

export async function grantToolToUser(
  toolId: string,
  granteeUserId: string,
): Promise<void> {
  await api(
    `/tools/${encodeURIComponent(toolId)}/grants/${encodeURIComponent(granteeUserId)}`,
    { method: "PUT" },
  );
}

export async function revokeToolUserGrant(
  toolId: string,
  granteeUserId: string,
): Promise<void> {
  await api(
    `/tools/${encodeURIComponent(toolId)}/grants/${encodeURIComponent(granteeUserId)}`,
    { method: "DELETE" },
  );
}

export function formatAuthorizedToolTokens(toolIds: string[]): string[] {
  return Array.from(new Set(toolIds.filter(Boolean).map((id) => `tool:${id}`)));
}

export function buildConfirmationControlPayload(
  requestId: string,
  operationId: string,
  decision: "approve" | "reject",
) {
  return {
    request_id: requestId,
    action: "resume" as const,
    confirm_operation_id: operationId,
    confirm_decision: decision,
  };
}
