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
export interface CurrentReport {
  phase: string;
  title: string;
  detail?: string | null;
  step_index: number;
  started_at: string;
}
export interface ExecutionEvent {
  seq: number;
  execution_id: string;
  step_index: number;
  audience: "user_report" | "trace" | string;
  event_type: string;
  phase: string;
  status: "running" | "succeeded" | "failed" | "paused" | "info" | string;
  title: string;
  detail?: string | null;
  payload: Record<string, unknown>;
  duration_ms?: number | null;
  created_at: string;
}
export interface ExecutionEventsPage {
  execution_id: string;
  events: ExecutionEvent[];
  last_seq: number;
}
export interface ExecutionStreamState {
  execution_id: string;
  state: "running" | "paused" | "ended";
  outcome: "complete" | "incomplete" | "failed" | "canceled" | null;
  used_model_steps: number;
  max_model_steps: number;
  current_report?: CurrentReport | null;
  pause_reason?: string | null;
  failure_reason?: string | null;
}
export interface StreamDeltaPayload {
  execution_id: string;
  step_index: number;
  delta: string;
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
  current_report?: CurrentReport | null;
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

export function fetchExecutionEvents(
  executionId: string,
  afterSeq = 0,
  limit = 500,
  signal?: AbortSignal,
): Promise<ExecutionEventsPage> {
  return api<ExecutionEventsPage>(
    `/executions/${encodeURIComponent(executionId)}/events?after_seq=${afterSeq}&limit=${limit}`,
    { signal },
  );
}

export interface ExecutionStreamCallbacks {
  afterSeq?: number;
  signal: AbortSignal;
  onTraceEvent?: (event: ExecutionEvent) => void;
  onAnswerDelta?: (payload: StreamDeltaPayload) => void;
  onThinkingDelta?: (payload: StreamDeltaPayload) => void;
  onState?: (state: ExecutionStreamState) => void;
  onError?: (error: unknown) => void;
}

/** 消费 Gateway 透明代理的 SSE 实时事件流，按标准空行边界解析跨 chunk 分片。 */
export async function consumeExecutionStream(
  executionId: string,
  callbacks: ExecutionStreamCallbacks,
): Promise<void> {
  const afterSeq = callbacks.afterSeq ?? 0;
  const response = await fetch(
    `/api/executions/${encodeURIComponent(executionId)}/stream?after_seq=${afterSeq}`,
    {
      method: "GET",
      credentials: "same-origin",
      headers: {
        Accept: "text/event-stream",
        ...(afterSeq > 0 ? { "Last-Event-ID": String(afterSeq) } : {}),
      },
      signal: callbacks.signal,
    },
  );
  if (!response.ok || !response.body) {
    throw new ApiError(response.status, `事件流连接失败（${response.status}）`);
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";

  const dispatchBlock = (rawBlock: string) => {
    const lines = rawBlock.split(/\r?\n/);
    let eventName = "message";
    const dataLines: string[] = [];
    for (const line of lines) {
      if (!line || line.startsWith(":")) continue;
      if (line.startsWith("event:")) {
        eventName = line.slice(6).trim();
      } else if (line.startsWith("data:")) {
        dataLines.push(line.slice(5).trimStart());
      }
    }
    if (!dataLines.length) return;
    let parsed: unknown;
    try {
      parsed = JSON.parse(dataLines.join("\n"));
    } catch {
      return;
    }
    if (eventName === "trace_event") {
      callbacks.onTraceEvent?.(parsed as ExecutionEvent);
    } else if (eventName === "answer_delta") {
      callbacks.onAnswerDelta?.(parsed as StreamDeltaPayload);
    } else if (eventName === "thinking_delta") {
      callbacks.onThinkingDelta?.(parsed as StreamDeltaPayload);
    } else if (eventName === "execution_state") {
      callbacks.onState?.(parsed as ExecutionStreamState);
    }
  };

  try {
    while (!callbacks.signal.aborted) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const blocks = buffer.split(/\r?\n\r?\n/);
      buffer = blocks.pop() ?? "";
      for (const block of blocks) {
        if (block.trim()) dispatchBlock(block);
      }
    }
    if (buffer.trim()) {
      dispatchBlock(buffer);
    }
  } finally {
    reader.releaseLock();
  }
}
