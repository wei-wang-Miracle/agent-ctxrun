/** 浏览器只通过同源 Gateway 交互，身份由 HttpOnly Cookie 携带。 */
export interface Artifact {
  artifact_id: string;
  filename: string;
  size_bytes: number;
  sha256: string;
  object_key: string;
  artifact_kind: "final" | "stage";
  role?: "primary" | "supporting";
  is_verified: boolean;
  description?: string | null;
  content_type?: string;
}
export interface InputFile {
  file_id: string;
  filename: string;
  size_bytes: number;
  sha256: string;
  object_key: string;
}
export interface Check {
  name: string;
  passed: boolean;
  expected?: unknown;
  actual?: unknown;
  detail?: string;
}
export interface Verification {
  rule_version?: string;
  input_versions?: string[];
  records?: number;
  artifact_version?: string;
  inputs?: InputFile[];
  checks: Check[];
}
export interface PendingConfirmation {
  operation_id: string;
  tool_id: string;
  tool_name: string;
  display_name: string;
  method: string;
  preview_url: string;
  arguments: Record<string, unknown>;
  side_effect: "read" | "write";
  summary: string;
}
export interface Execution {
  execution_id: string;
  request_id: string;
  state: "running" | "paused" | "ended";
  outcome: "complete" | "incomplete" | "failed" | "canceled" | null;
  coordination_phase:
    | "none"
    | "pending_intent"
    | "waiting_handover"
    | "executing"
    | "completed_control";
  completion_scope: "goal_delivery" | "stage_delivery" | "control_action";
  superseded_by_execution_id: string | null;
  progress: { used_model_steps: number; max_model_steps: number };
  final_answer: string | null;
  failure_reason: string | null;
  pause_reason?: string | null;
  pending_confirmation?: PendingConfirmation | null;
  authorized_tools?: string[];
  skills?: Array<{ skill_id: string; version?: string; sha256?: string; display_name?: string }>;
  artifacts: Artifact[];
  verification: Verification | null;
  replayed: boolean;
}
export interface Session {
  session_id: string;
  title: string;
  latest_execution?: { state: string; outcome: string | null } | null;
}
export interface Message {
  message_id: string;
  role: "user" | "assistant";
  content: string;
  execution_id: string | null;
  attachments: InputFile[];
  request_id?: string;
  dispatch_state?: "pending";
  session_seq?: number;
}
export interface Detail extends Session {
  messages: Message[];
  executions: Execution[];
}
export interface SystemStatus {
  mode: "real" | "mock";
  connected: boolean;
  capabilities: { chat: boolean; files: boolean; verification: boolean };
}
export interface Receipt {
  execution_id: string | null;
  state: string;
  replayed: boolean;
}

export type ExecutionControlAction = "pause" | "resume" | "cancel";

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
  }
}

export async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await fetch("/api" + path, {
    ...init,
    credentials: "same-origin",
    headers: {
      ...(init.body instanceof FormData
        ? {}
        : { "Content-Type": "application/json" }),
      ...init.headers,
    },
  });
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    const isMessageConflict =
      response.status === 409 &&
      path.includes("/messages") &&
      (typeof body.detail !== "string" || body.detail === "request_conflict");
    const message = isMessageConflict
      ? "request_id 已绑定另一份输入，请更换请求号后重试。"
      : typeof body.detail === "string"
        ? body.detail
        : `请求失败（${response.status}）`;
    throw new ApiError(response.status, message);
  }
  return response.json() as Promise<T>;
}

export function post<T>(path: string, body: unknown, signal?: AbortSignal) {
  return api<T>(path, { method: "POST", body: JSON.stringify(body), signal });
}

export function downloadUrl(executionId: string, artifactId: string) {
  return `/api/executions/${encodeURIComponent(executionId)}/artifacts/${encodeURIComponent(artifactId)}/download`;
}
