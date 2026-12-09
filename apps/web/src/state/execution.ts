/** 无框架状态规则供工作台与测试共同使用。 */
import type { Execution, InputFile } from "../api/client";

export function mergePendingFile(
  current: InputFile[],
  uploaded: InputFile,
): InputFile[] {
  // 同一内容哈希共享 file_id，替换既有项可避免 React 列表 key 冲突与残留重复附件
  return [...current.filter((item) => item.file_id !== uploaded.file_id), uploaded];
}

export function runningExecutions(executions: Execution[]): Execution[] {
  return executions.filter((execution) => execution.state === "running");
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
  read: () => Promise<Execution[]>,
  publish: (executions: Execution[]) => void,
  signal: AbortSignal,
  wait: (signal: AbortSignal) => Promise<void> = waitForPoll,
): Promise<void> {
  while (!signal.aborted) {
    const executions = await read();
    if (signal.aborted) return;
    publish(executions);
    if (!runningExecutions(executions).length) return;
    await wait(signal);
  }
}

function waitForPoll(signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    function finish() {
      clearTimeout(timer);
      signal.removeEventListener("abort", finish);
      resolve();
    }
    const timer = setTimeout(finish, 750);
    signal.addEventListener("abort", finish, { once: true });
    if (signal.aborted) finish();
  });
}
