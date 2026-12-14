/** Tool Hub 前端 API 客户端：所有请求走同源 Gateway `/api/tools*`，由 Cookie 携带身份。 */

import { api, post } from "../api/client";

export interface ToolRecord {
  tool_id: string;
  name: string;
  display_name: string;
  description: string;
  owner_user_id: string;
  visibility: "private" | "protected" | "public";
  status: "active" | "disabled";
  http_method: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
  url_template: string;
  input_schema_json?: Record<string, unknown>;
  param_bindings_json?: Record<string, { in: string; name?: string; required?: boolean }>;
  headers_json?: Record<string, string>;
  auth_headers_masked?: Record<string, string>;
  auth_query_masked?: Record<string, string>;
  side_effect: "read" | "write";
  idempotent: boolean;
  require_confirmation: boolean;
  timeout_seconds: number;
  max_response_bytes: number;
  can_invoke?: boolean;
  updated_at?: string;
}

export interface ToolCreateInput {
  name: string;
  display_name: string;
  description: string;
  visibility: "private" | "protected" | "public";
  http_method: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
  url_template: string;
  side_effect: "read" | "write";
  idempotent: boolean;
  require_confirmation: boolean;
  input_schema_json?: Record<string, unknown>;
  param_bindings_json?: Record<string, { in: string; name?: string; required?: boolean }>;
  auth_headers?: Record<string, string>;
  auth_query?: Record<string, string>;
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

export async function listTools(
  scope: "usable" | "mine" | "public" = "usable",
): Promise<ToolRecord[]> {
  const data = await api<{ items: ToolRecord[] }>(`/tools?scope=${scope}`);
  return data.items || [];
}

export async function createTool(payload: ToolCreateInput): Promise<ToolRecord> {
  return post<ToolRecord>("/tools", payload);
}

export async function patchTool(
  toolId: string,
  payload: Partial<{ status: "active" | "disabled"; visibility: "private" | "protected" | "public"; require_confirmation: boolean }>,
): Promise<ToolRecord> {
  return api<ToolRecord>(`/tools/${toolId}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export async function deleteTool(toolId: string): Promise<void> {
  await api(`/tools/${toolId}`, { method: "DELETE" });
}

export async function testRunTool(
  toolId: string,
  args: Record<string, unknown>,
): Promise<ToolTestRunResult> {
  return post<ToolTestRunResult>(`/tools/${toolId}/test-run`, {
    arguments: args,
  });
}

export async function grantToolToUser(toolId: string, granteeUserId: string): Promise<void> {
  await api(`/tools/${toolId}/grants/${encodeURIComponent(granteeUserId)}`, {
    method: "PUT",
  });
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
