/** 无框架状态规则与状态映射供工作台与单测共用。 */
import type {
  Detail,
  Execution,
  ExecutionControlAction,
  ExecutionEvent,
  InputFile,
  Message,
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

export interface ConversationTurn {
  turnId: string;
  userMessage: Message | null;
  assistantMessage: Message | null;
  execution: Execution | null;
}

/**
 * 将平铺的会话消息与执行投影配对为“你 → Agent”回合视图。
 * 这样在执行刚启动、assistant 尚未落库时，左侧 Agent 响应区就能立刻出现并承接阶段性汇报。
 */
export function buildConversationTurns(
  messages: Message[],
  executions: Execution[],
): ConversationTurn[] {
  const execMap = new Map(executions.map((item) => [item.execution_id, item]));
  const assistantByExec = new Map<string, Message>();
  for (const msg of messages) {
    if (msg.role === "assistant" && msg.execution_id) {
      assistantByExec.set(msg.execution_id, msg);
    }
  }

  const turns: ConversationTurn[] = [];
  const consumedAssistantIds = new Set<string>();

  for (const msg of messages) {
    if (msg.role === "user") {
      const execution = msg.execution_id ? (execMap.get(msg.execution_id) ?? null) : null;
      const assistant = msg.execution_id ? (assistantByExec.get(msg.execution_id) ?? null) : null;
      if (assistant) {
        consumedAssistantIds.add(assistant.message_id);
      }
      turns.push({
        turnId: msg.execution_id || msg.message_id,
        userMessage: msg,
        assistantMessage: assistant,
        execution,
      });
    } else if (!consumedAssistantIds.has(msg.message_id)) {
      turns.push({
        turnId: msg.message_id,
        userMessage: null,
        assistantMessage: msg,
        execution: msg.execution_id ? (execMap.get(msg.execution_id) ?? null) : null,
      });
    }
  }
  return turns;
}

/** 按单调序号 `seq` 去重并升序合并执行事件，兼容 SSE 断线重连与 REST 补拉。 */
export function mergeExecutionEvents(
  existing: ExecutionEvent[],
  incoming: ExecutionEvent[],
): ExecutionEvent[] {
  if (!incoming.length) return existing;
  const bySeq = new Map<number, ExecutionEvent>();
  for (const item of existing) {
    bySeq.set(item.seq, item);
  }
  for (const item of incoming) {
    bySeq.set(item.seq, item);
  }
  return Array.from(bySeq.values()).sort((a, b) => a.seq - b.seq);
}

export interface StageMilestone {
  seq: number;
  phase: string;
  title: string;
  detail?: string | null;
  status: "running" | "succeeded" | "failed" | "paused" | "info";
  createdAt: string;
}

export interface StageReportSummary {
  headline: string;
  currentActivity?: string | null;
  detail?: string | null;
  phase: string;
  milestones: StageMilestone[];
  isSimpleTask: boolean;
  toolCallCount: number;
  startedAtMs: number | null;
  endedAtMs: number | null;
  elapsedMs: number | null;
}

/** 识别机械兜底的工具动作提示（仅作运行中实时活体状态，不沉淀为结论型里程碑）。 */
const ROUTINE_ACTIVITY_PATTERN =
  /^正在(理解需求并规划执行|查询「|执行「|工作区|查阅并分析|检索外部信息|读取参考网页|调用外部接口|下载参考文件|获取外部数据|整理并登记交付产物|处理任务)/;

function isRoutineActivityEvent(ev: ExecutionEvent): boolean {
  const kind = ev.payload?.report_kind;
  if (kind === "activity") return true;
  if (kind === "milestone") return false;
  if (ev.event_type === "confirmation_requested" || ev.event_type === "confirmation_resolved" || ev.event_type === "control_applied") {
    return false;
  }
  return ev.event_type === "stage_report" && ROUTINE_ACTIVITY_PATTERN.test(ev.title.trim());
}

/**
 * 将底层事件账本提炼为面向用户的“阶段性结论汇报”视图：
 * - `milestones` 仅沉淀高信息密度的结论型阶段汇报（查到了什么 / 怎么判断 / 下一步做什么）及确认/控制节点；
 * - 机械工具动作（如“正在查询「知识库检索」”“正在工作区处理数据”）只作为运行中的单行 `currentActivity` 实时提示，不污染里程碑列表。
 */
export function buildStageReportSummary(
  events: ExecutionEvent[],
  execution: Execution,
): StageReportSummary {
  const userEvents = events.filter((item) => item.audience === "user_report");
  const toolCallCount = events.filter((item) => item.event_type === "tool_started").length;

  const rawMilestones: StageMilestone[] = [];
  let latestActivity: ExecutionEvent | null = null;

  for (const item of userEvents) {
    if (item.event_type === "execution_ended") continue;
    if (isRoutineActivityEvent(item)) {
      latestActivity = item;
      continue;
    }
    const prev = rawMilestones.at(-1);
    if (prev && prev.title === item.title) {
      continue;
    }
    rawMilestones.push({
      seq: item.seq,
      phase: item.phase,
      title: item.title,
      detail: item.detail,
      status:
        item.status === "paused" || item.status === "failed"
          ? item.status
          : "running",
      createdAt: item.created_at,
    });
  }

  // 根据执行终态或新阶段推进，把已完成的前序里程碑标记为 succeeded
  const milestones: StageMilestone[] = rawMilestones.map((item, idx) => {
    const isLast = idx === rawMilestones.length - 1;
    if (!isLast) {
      return { ...item, status: item.status === "failed" ? "failed" : "succeeded" };
    }
    if (execution.state === "ended") {
      return {
        ...item,
        status:
          execution.outcome === "complete"
            ? "succeeded"
            : execution.outcome === "incomplete"
              ? "paused"
              : "failed",
      };
    }
    if (execution.state === "paused") {
      return { ...item, status: "paused" };
    }
    return { ...item, status: "running" };
  });

  const latestMilestone = milestones.at(-1) ?? null;
  const latestToolStarted = [...events]
    .reverse()
    .find((ev) => ev.event_type === "tool_started");
  const rawLiveActivity =
    latestActivity?.title ||
    (latestToolStarted
      ? `正在执行 ${String(latestToolStarted.payload?.display_name || latestToolStarted.title)}`
      : null);

  let headline = "";
  let currentActivity: string | null = null;
  let detail: string | null | undefined = null;

  if (execution.state === "running") {
    if (latestMilestone) {
      headline = latestMilestone.title;
      detail = latestMilestone.detail;
      if (rawLiveActivity && rawLiveActivity !== headline) {
        currentActivity = rawLiveActivity;
      }
    } else {
      headline =
        rawLiveActivity ||
        execution.current_report?.title ||
        (execution.coordination_phase === "pending_intent"
          ? "正在理解你的补充指令"
          : execution.coordination_phase === "waiting_handover"
            ? "正在衔接上一轮任务进展"
            : "正在理解需求并规划执行");
      detail = latestActivity?.detail ?? execution.current_report?.detail;
    }
  } else if (execution.state === "paused") {
    headline =
      execution.pending_confirmation
        ? `需要你确认写操作：${execution.pending_confirmation.display_name}`
        : execution.pause_reason || latestMilestone?.title || "执行已暂停，等待你的指示";
    detail = execution.pending_confirmation?.summary ?? latestMilestone?.detail;
  } else if (execution.outcome === "complete") {
    headline = "已完成任务";
  } else if (execution.outcome === "incomplete") {
    headline = "已保存当前阶段进展（达到步数上限）";
    detail = execution.failure_reason;
  } else if (execution.outcome === "canceled") {
    headline = "任务已取消";
  } else {
    headline = "任务执行未通过";
    detail = execution.failure_reason;
  }

  const timestamps = events
    .map((ev) => Date.parse(ev.created_at))
    .filter((value) => Number.isFinite(value));
  const fallbackStart = execution.current_report?.started_at
    ? Date.parse(execution.current_report.started_at)
    : NaN;
  const startedAtMs = timestamps.length
    ? timestamps[0]
    : Number.isFinite(fallbackStart)
      ? fallbackStart
      : null;
  const endedAtMs =
    execution.state === "ended" && timestamps.length >= 1
      ? timestamps[timestamps.length - 1]
      : null;
  const elapsedMs =
    startedAtMs !== null && endedAtMs !== null
      ? Math.max(0, endedAtMs - startedAtMs)
      : null;

  const isSimpleTask =
    execution.progress.used_model_steps <= 2 && milestones.length <= 1;

  return {
    headline,
    currentActivity,
    detail,
    phase: latestMilestone?.phase ?? latestActivity?.phase ?? execution.current_report?.phase ?? "preparing",
    milestones,
    isSimpleTask,
    toolCallCount,
    startedAtMs,
    endedAtMs,
    elapsedMs,
  };
}

export function formatDuration(ms: number | null | undefined): string {
  if (ms === null || ms === undefined || !Number.isFinite(ms) || ms < 0) {
    return "";
  }
  if (ms < 1000) return `${Math.round(ms)}ms`;
  const seconds = ms / 1000;
  if (seconds < 60) return `${seconds.toFixed(1)}s`;
  const mins = Math.floor(seconds / 60);
  const rem = Math.round(seconds % 60);
  return `${mins}m ${rem}s`;
}

/**
 * 合并新拉取的会话详情时守住终态单调性：
 * 已进入不可逆 `ended` 态的执行绝不被迟到的旧轮询 `running`/`paused` 投影回退覆盖，
 * 避免 SSE 率先送达终态后与 Gateway 未同步投影来回切换引发界面闪烁。
 */
export function mergeDetailMonotonic(
  prev: Detail | undefined,
  incoming: Detail | undefined,
): Detail | undefined {
  if (!incoming) return incoming;
  if (!prev || prev.session_id !== incoming.session_id) return incoming;
  const endedPrev = new Map(
    prev.executions
      .filter((row) => row.state === "ended")
      .map((row) => [row.execution_id, row]),
  );
  if (!endedPrev.size) return incoming;

  let preservedAny = false;
  const mergedExecutions = incoming.executions.map((row) => {
    if (row.state === "ended") return row;
    const prevEnded = endedPrev.get(row.execution_id);
    if (!prevEnded) return row;
    preservedAny = true;
    return {
      ...row,
      state: prevEnded.state,
      outcome: prevEnded.outcome,
      progress: {
        used_model_steps: Math.max(
          row.progress.used_model_steps,
          prevEnded.progress.used_model_steps,
        ),
        max_model_steps:
          prevEnded.progress.max_model_steps || row.progress.max_model_steps,
      },
      current_report: prevEnded.current_report ?? row.current_report,
      final_answer: prevEnded.final_answer ?? row.final_answer,
      failure_reason: prevEnded.failure_reason ?? row.failure_reason,
    };
  });
  return preservedAny ? { ...incoming, executions: mergedExecutions } : incoming;
}
