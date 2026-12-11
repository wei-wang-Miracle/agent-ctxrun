/** 无框架状态规则与状态映射供工作台与单测共用。 */
import type {
  Execution,
  ExecutionControlAction,
  InputFile,
} from "../api/client";

export function focusedExecutionAfterReceipt(
  currentExecutionId: string,
  receipt: { execution_id: string | null },
): string {
  return receipt.execution_id ?? currentExecutionId;
}

export type ExecutionTone = "running" | "paused" | "complete" | "failed";

export interface ExecutionDisplay {
  label: string;
  badge: string;
  tone: ExecutionTone;
}

export function executionControlActions(
  execution: Pick<Execution, "state" | "superseded_by_execution_id">,
): ExecutionControlAction[] {
  if (execution.state === "running") return ["pause", "cancel"];
  if (execution.state === "paused" && !execution.superseded_by_execution_id) {
    return ["resume", "cancel"];
  }
  return [];
}

/** 将执行生命周期 state 与终态 outcome 映射为明确文案与色阶，不把暂停或未完误判为已完成。 */
export function executionDisplay(
  execution: Pick<Execution, "state" | "outcome">,
): ExecutionDisplay {
  if (execution.state === "running") {
    return { label: "运行中", badge: "RUNNING", tone: "running" };
  }
  if (execution.state === "paused") {
    return { label: "已暂停", badge: "PAUSED", tone: "paused" };
  }
  if (execution.outcome === "complete") {
    return { label: "已完成", badge: "COMPLETE", tone: "complete" };
  }
  if (execution.outcome === "incomplete") {
    return { label: "阶段未完", badge: "INCOMPLETE", tone: "paused" };
  }
  if (execution.outcome === "canceled") {
    return { label: "已取消", badge: "CANCELED", tone: "failed" };
  }
  if (execution.outcome === "failed") {
    return { label: "已拦截", badge: "FAILED", tone: "failed" };
  }
  return { label: "待确认", badge: "UNKNOWN", tone: "paused" };
}

/** 映射左侧会话列表状态圆点样式。 */
export function sessionDotClass(
  latest?: { state: string; outcome: string | null } | null,
): string {
  if (!latest) return "";
  if (latest.state === "running") return "mini-dot running";
  if (latest.state === "paused" || latest.outcome === "incomplete") {
    return "mini-dot paused";
  }
  if (latest.outcome === "failed" || latest.outcome === "canceled") {
    return "mini-dot failed";
  }
  if (latest.outcome === "complete") return "mini-dot done";
  return "";
}

export function mergePendingFile(
  current: InputFile[],
  uploaded: InputFile,
): InputFile[] {
  // 同一内容哈希共享 file_id，替换既有项可避免 React 列表 key 冲突与残留重复附件
  return [...current.filter((item) => item.file_id !== uploaded.file_id), uploaded];
}

export function executionsToRefresh(executions: Execution[]): Execution[] {
  // 暂停任务只需在同会话还有运行任务时刷新，避免稳定 paused 会话永久轮询。
  if (!executions.some((execution) => execution.state === "running")) return [];
  return executions.filter((execution) => execution.state !== "ended");
}

export function requestId(
  custom: string,
  generate: () => string = () => crypto.randomUUID(),
): string {
  return custom.trim() || generate();
}

export function workspaceKey(userId: string): string {
  return userId;
}

export async function pollUntilEnded(
  read: () => Promise<{ executions: Execution[]; hasPendingDispatch: boolean }>,
  publish: (executions: Execution[]) => void,
  signal: AbortSignal,
  wait: (signal: AbortSignal, delayMs?: number) => Promise<void> = waitForPoll,
): Promise<void> {
  while (!signal.aborted) {
    const { executions, hasPendingDispatch } = await read();
    if (signal.aborted) return;
    publish(executions);
    const active = executionsToRefresh(executions);
    if (!active.length && !hasPendingDispatch) return;
    const hasRunning = active.some((item) => item.state === "running");
    await wait(signal, hasRunning ? 750 : hasPendingDispatch ? 5000 : 2000);
  }
}

function waitForPoll(signal: AbortSignal, delayMs = 750): Promise<void> {
  return new Promise((resolve) => {
    function finish() {
      clearTimeout(timer);
      signal.removeEventListener("abort", finish);
      resolve();
    }
    const timer = setTimeout(finish, delayMs);
    signal.addEventListener("abort", finish, { once: true });
    if (signal.aborted) finish();
  });
}
