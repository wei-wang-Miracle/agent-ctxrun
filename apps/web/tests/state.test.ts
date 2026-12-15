import { describe, expect, it } from "vitest";
import {
  buildConversationTurns,
  buildStageReportSummary,
  executionControlActions,
  executionDisplay,
  focusedExecutionAfterReceipt,
  formatDuration,
  executionsToRefresh,
  mergeDetailMonotonic,
  mergeExecutionEvents,
  mergePendingFile,
  pollUntilEnded,
  requestId,
  sessionDotClass,
  workspaceKey,
} from "../src/state/execution";
import type { Detail, Execution, ExecutionEvent, InputFile, Message } from "../src/api/client";

const execution = (state: Execution["state"], outcome: Execution["outcome"] = null) =>
  ({ execution_id: "e", state, outcome }) as Execution;

describe("执行状态", () => {
  it("pending 回执没有 execution_id 时保留当前焦点", () => {
    expect(
      focusedExecutionAfterReceipt("exec_current", {
        execution_id: null,
      }),
    ).toBe("exec_current");
    expect(
      focusedExecutionAfterReceipt("exec_current", {
        execution_id: "exec_new",
      }),
    ).toBe("exec_new");
  });
  it("轮询经过 paused 并到终态才收敛", async () => {
    let reads = 0;
    const seen: string[] = [];
    await pollUntilEnded(
      async () => ({
        executions:
          ++reads >= 3
            ? [execution("ended", "complete"), execution("ended", "complete")]
            : [execution("running"), execution("paused")],
        hasPendingDispatch: false,
      }),
      (rows) => seen.push(rows.map((row) => row.state).join(",")),
      new AbortController().signal,
      async () => {},
    );
    expect(seen).toEqual([
      "running,paused",
      "running,paused",
      "ended,ended",
    ]);
    expect(reads).toBe(3);
  });
  it("仅在会话仍有运行任务时刷新暂停执行", () => {
    const paused = execution("paused");
    const running = execution("running");
    const ended = execution("ended", "incomplete");
    expect(executionsToRefresh([paused])).toEqual([]);
    expect(executionsToRefresh([paused, ended])).toEqual([]);
    expect(executionsToRefresh([paused, running, ended])).toEqual([paused, running]);
  });
  it("同一会话中的多个运行执行都会继续轮询", () => {
    const first = { ...execution("running"), execution_id: "exec_first" };
    const second = { ...execution("running"), execution_id: "exec_second" };

    expect(executionsToRefresh([first, second])).toEqual([first, second]);
  });
  it("只有稳定暂停执行时结束后台轮询", async () => {
    let reads = 0;
    await pollUntilEnded(
      async () => {
        reads += 1;
        return { executions: [execution("paused")], hasPendingDispatch: false };
      },
      () => {},
      new AbortController().signal,
      async () => {},
    );
    expect(reads).toBe(1);
  });
  it("仅有待投递消息时持续轮询并在投递完成后停止", async () => {
    let reads = 0;
    const delays: number[] = [];
    await pollUntilEnded(
      async () => ({
        executions: [],
        hasPendingDispatch: ++reads === 1,
      }),
      () => {},
      new AbortController().signal,
      async (_signal, delayMs) => {
        delays.push(delayMs ?? 0);
      },
    );
    expect(reads).toBe(2);
    expect(delays).toEqual([5000]);
  });

  it("准确区分 paused/incomplete/canceled/failed/complete 文案与圆点，不误标为已完成", () => {
    expect(executionDisplay(execution("paused", null))).toEqual({
      label: "已暂停",
      badge: "PAUSED",
      tone: "paused",
    });
    expect(executionDisplay(execution("ended", "incomplete"))).toEqual({
      label: "阶段未完",
      badge: "INCOMPLETE",
      tone: "paused",
    });
    expect(executionDisplay(execution("ended", "canceled"))).toEqual({
      label: "已取消",
      badge: "CANCELED",
      tone: "failed",
    });
    expect(executionDisplay(execution("ended", "failed"))).toEqual({
      label: "已拦截",
      badge: "FAILED",
      tone: "failed",
    });
    expect(executionDisplay(execution("ended", "complete"))).toEqual({
      label: "已完成",
      badge: "COMPLETE",
      tone: "complete",
    });
    expect(sessionDotClass({ state: "paused", outcome: null })).toBe("mini-dot paused");
    expect(sessionDotClass({ state: "ended", outcome: "incomplete" })).toBe("mini-dot paused");
    expect(sessionDotClass({ state: "ended", outcome: "canceled" })).toBe("mini-dot failed");
  });
  it("接棒后的暂停执行不再提供继续按钮", () => {
    expect(
      executionControlActions({
        state: "paused",
        superseded_by_execution_id: "exec_next",
      }),
    ).toEqual([]);
    expect(
      executionControlActions({
        state: "paused",
        superseded_by_execution_id: null,
      }),
    ).toEqual(["resume", "cancel"]);
    expect(
      executionControlActions({
        state: "running",
        superseded_by_execution_id: null,
      }),
    ).toEqual(["pause", "cancel"]);
  });
  it("用户切换后取消的请求不会发布过期结果", async () => {
    const controller = new AbortController();
    let published = false;
    await pollUntilEnded(
      async () => {
        controller.abort();
        return { executions: [execution("ended")], hasPendingDispatch: false };
      },
      () => {
        published = true;
      },
      controller.signal,
    );
    expect(published).toBe(false);
    expect(workspaceKey("alice")).not.toBe(workspaceKey("bob"));
  });
  it("自定义及复用请求号保持稳定，空值生成新号", () => {
    expect(requestId(" previous ", () => "new")).toBe("previous");
    expect(requestId("", () => "new")).toBe("new");
  });
  it("同内容 file_id 重复上传按最新元数据去重", () => {
    const first: InputFile = {
      file_id: "sha_1",
      filename: "a.csv",
      size_bytes: 22,
      sha256: "sha_1",
      object_key: "inputs/sha_1",
    };
    const other: InputFile = {
      file_id: "sha_2",
      filename: "b.csv",
      size_bytes: 16,
      sha256: "sha_2",
      object_key: "inputs/sha_2",
    };
    const reuploaded: InputFile = {
      ...first,
      filename: "a_copy.csv",
    };
    const merged = mergePendingFile([first, other], reuploaded);
    expect(merged.map((item) => item.file_id)).toEqual(["sha_2", "sha_1"]);
    expect(merged.find((item) => item.file_id === "sha_1")?.filename).toBe(
      "a_copy.csv",
    );
  });

  it("buildConversationTurns 在运行中无 assistant 消息时立即关联 execution 构成回合", () => {
    const messages: Message[] = [
      {
        message_id: "u1",
        role: "user",
        content: "查一下知识库",
        execution_id: "exec_1",
        attachments: [],
      },
      {
        message_id: "u2",
        role: "user",
        content: "再查一下权限",
        execution_id: "exec_2",
        attachments: [],
      },
      {
        message_id: "a1",
        role: "assistant",
        content: "共有 8 个知识库",
        execution_id: "exec_1",
        attachments: [],
      },
    ];
    const execs: Execution[] = [
      { ...execution("ended", "complete"), execution_id: "exec_1" },
      { ...execution("running"), execution_id: "exec_2" },
    ];
    const turns = buildConversationTurns(messages, execs);
    expect(turns).toHaveLength(2);
    expect(turns[0].userMessage?.message_id).toBe("u1");
    expect(turns[0].assistantMessage?.message_id).toBe("a1");
    expect(turns[0].execution?.execution_id).toBe("exec_1");
    expect(turns[1].userMessage?.message_id).toBe("u2");
    expect(turns[1].assistantMessage).toBeNull();
    expect(turns[1].execution?.state).toBe("running");
  });

  it("mergeExecutionEvents 按 seq 去重并升序排列", () => {
    const makeEv = (seq: number, title: string): ExecutionEvent => ({
      seq,
      execution_id: "exec_1",
      step_index: 1,
      audience: "user_report",
      event_type: "stage_report",
      phase: "fetching",
      status: "running",
      title,
      payload: {},
      created_at: "2026-12-15T02:00:00+00:00",
    });
    const merged = mergeExecutionEvents(
      [makeEv(2, "第二条"), makeEv(1, "第一条")],
      [makeEv(2, "第二条更新"), makeEv(3, "第三条")],
    );
    expect(merged.map((item) => item.seq)).toEqual([1, 2, 3]);
    expect(merged[1].title).toBe("第二条更新");
  });

  it("buildStageReportSummary 仅将结论型汇报沉淀为里程碑，把机械工具动作降级为运行中单行提示", () => {
    const simpleExec: Execution = {
      ...execution("running"),
      progress: { used_model_steps: 1, max_model_steps: 10 },
      coordination_phase: "executing",
    };
    const routineEvents: ExecutionEvent[] = [
      {
        seq: 1,
        execution_id: "e",
        step_index: 1,
        audience: "user_report",
        event_type: "stage_report",
        phase: "preparing",
        status: "running",
        title: "正在理解需求并规划执行",
        payload: { report_kind: "activity" },
        created_at: "2026-12-15T02:00:00.000Z",
      },
      {
        seq: 2,
        execution_id: "e",
        step_index: 1,
        audience: "user_report",
        event_type: "stage_report",
        phase: "fetching",
        status: "running",
        title: "正在查询「知识库检索」",
        payload: { report_kind: "activity" },
        created_at: "2026-12-15T02:00:01.000Z",
      },
    ];
    const simpleSummary = buildStageReportSummary(routineEvents, simpleExec);
    expect(simpleSummary.isSimpleTask).toBe(true);
    expect(simpleSummary.milestones).toHaveLength(0);
    expect(simpleSummary.headline).toBe("正在查询「知识库检索」");

    const multiExec: Execution = {
      ...execution("running"),
      progress: { used_model_steps: 6, max_model_steps: 10 },
      coordination_phase: "executing",
    };
    const mixedEvents: ExecutionEvent[] = [
      ...routineEvents,
      {
        seq: 3,
        execution_id: "e",
        step_index: 2,
        audience: "user_report",
        event_type: "stage_report",
        phase: "fetching",
        status: "running",
        title: "已找到关键公司制度文件《联合实施办法》，继续核对原文。",
        payload: { report_kind: "milestone" },
        created_at: "2026-12-15T02:00:02.000Z",
      },
      {
        seq: 4,
        execution_id: "e",
        step_index: 3,
        audience: "user_report",
        event_type: "stage_report",
        phase: "working",
        status: "running",
        title: "正在工作区处理数据与整理结果",
        payload: {},
        created_at: "2026-12-15T02:00:03.000Z",
      },
      {
        seq: 5,
        execution_id: "e",
        step_index: 4,
        audience: "user_report",
        event_type: "stage_report",
        phase: "fetching",
        status: "running",
        title: "当前制度未涵盖期权开户细则，转向检索期权专项规定。",
        payload: { report_kind: "milestone" },
        created_at: "2026-12-15T02:00:04.200Z",
      },
      {
        seq: 6,
        execution_id: "e",
        step_index: 5,
        audience: "user_report",
        event_type: "stage_report",
        phase: "fetching",
        status: "running",
        title: "正在查询「知识库检索」",
        payload: {},
        created_at: "2026-12-15T02:00:05.000Z",
      },
    ];
    const runningSummary = buildStageReportSummary(mixedEvents, multiExec);
    expect(runningSummary.milestones).toHaveLength(2);
    expect(runningSummary.headline).toBe("当前制度未涵盖期权开户细则，转向检索期权专项规定。");
    expect(runningSummary.currentActivity).toBe("正在查询「知识库检索」");

    const endedSummary = buildStageReportSummary(mixedEvents, {
      ...multiExec,
      state: "ended",
      outcome: "complete",
    });
    expect(endedSummary.milestones).toHaveLength(2);
    expect(endedSummary.milestones.every((m) => m.status === "succeeded")).toBe(true);
    expect(endedSummary.currentActivity).toBeNull();
    expect(endedSummary.elapsedMs).toBe(5000);
    expect(formatDuration(endedSummary.elapsedMs)).toBe("5.0s");
    expect(formatDuration(450)).toBe("450ms");
    expect(formatDuration(72000)).toBe("1m 12s");
  });

  it("mergeDetailMonotonic 防止已结束执行被迟到的旧 running 轮询回退覆盖", () => {
    const prev: Detail = {
      session_id: "s1",
      title: "测试",
      messages: [],
      executions: [
        {
          ...execution("ended", "complete"),
          execution_id: "exec_1",
          progress: { used_model_steps: 17, max_model_steps: 100 },
          final_answer: "已完成",
        },
      ],
    };
    const staleIncoming: Detail = {
      session_id: "s1",
      title: "测试",
      messages: [],
      executions: [
        {
          ...execution("running", null),
          execution_id: "exec_1",
          progress: { used_model_steps: 16, max_model_steps: 100 },
          final_answer: null,
        },
      ],
    };
    const merged = mergeDetailMonotonic(prev, staleIncoming);
    expect(merged?.executions[0].state).toBe("ended");
    expect(merged?.executions[0].outcome).toBe("complete");
    expect(merged?.executions[0].progress.used_model_steps).toBe(17);
  });
});
