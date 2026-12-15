/**
 * 面向普通用户的“阶段性汇报”组件（归属左侧 Agent 响应区）。
 * 运行中呈现人话阶段进展与计时；多阶段任务展示精炼里程碑；
 * 1~2 步简单查询克制为单行提示；终态自动收起，不干扰正文阅读。
 */
import { useEffect, useState } from "react";
import type {
  Execution,
  ExecutionControlAction,
  ExecutionEvent,
} from "../api/client";
import {
  buildStageReportSummary,
  executionControlActions,
  executionDisplay,
  formatDuration,
} from "../state/execution";

interface AgentProgressReportProps {
  execution: Execution;
  events: ExecutionEvent[];
  controlPending: boolean;
  onControl: (action: ExecutionControlAction) => void;
  onConfirmWrite?: (operationId: string, decision: "approve" | "reject") => void;
  onInspect: () => void;
  onExpandRequest?: () => void;
}

export function AgentProgressReport({
  execution,
  events,
  controlPending,
  onControl,
  onConfirmWrite,
  onInspect,
  onExpandRequest,
}: AgentProgressReportProps) {
  const summary = buildStageReportSummary(events, execution);
  const status = executionDisplay(execution);
  const actions = executionControlActions(execution);
  const [expanded, setExpanded] = useState(false);
  const [nowMs, setNowMs] = useState(() => Date.now());

  const isRunning = execution.state === "running";
  const isPaused = execution.state === "paused";
  const isEnded = execution.state === "ended";

  // 仅运行中启用 1s 计时刷新，避免静止回合白白重渲染
  useEffect(() => {
    if (!isRunning) return;
    setNowMs(Date.now());
    const timer = setInterval(() => setNowMs(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [isRunning]);

  const liveElapsedMs = isRunning
    ? summary.startedAtMs !== null
      ? Math.max(0, nowMs - summary.startedAtMs)
      : null
    : summary.elapsedMs;
  const durationLabel = formatDuration(liveElapsedMs);

  const toggleEndedHistory = () => {
    const next = !expanded;
    setExpanded(next);
    if (next) {
      onExpandRequest?.();
    }
  };

  // 1. 已结束：自动收起为克制单行摘要（仅统计真正的结论型阶段汇报；简单任务极简呈现）
  if (isEnded) {
    const stageCount = summary.milestones.length;
    const summaryParts: string[] = [status.label];
    if (stageCount > 0) {
      summaryParts.push(`${stageCount} 条阶段汇报`);
    }
    if (durationLabel) {
      summaryParts.push(`用时 ${durationLabel}`);
    }
    const canExpand = stageCount > 0;
    return (
      <div className={`agent-report ended tone-${status.tone}`}>
        <div className="agent-report-collapsed">
          <button
            type="button"
            className="agent-report-toggle"
            onClick={canExpand ? toggleEndedHistory : onInspect}
            aria-expanded={canExpand ? expanded : undefined}
          >
            <span className={`report-dot ${status.tone}`} />
            <span className="report-summary-text">{summaryParts.join(" · ")}</span>
            {canExpand && (
              <span className="report-caret">{expanded ? "▴ 收起汇报" : "▾ 查看汇报"}</span>
            )}
          </button>
          <button type="button" className="report-trace-link" onClick={onInspect}>
            执行轨迹 ↗
          </button>
        </div>
        {expanded && canExpand && (
          <div className="agent-report-milestones">
            {summary.milestones.map((item) => (
              <div key={item.seq} className={`milestone-row status-${item.status}`}>
                <span className="milestone-marker">
                  {item.status === "failed" ? "×" : item.status === "paused" ? "‖" : "✓"}
                </span>
                <div className="milestone-body">
                  <span>{item.title}</span>
                  {item.detail && <small>{item.detail}</small>}
                </div>
              </div>
            ))}
          </div>
        )}
        {execution.failure_reason && execution.outcome !== "complete" && (
          <div className="agent-inline-alert danger" role="alert">
            <b>{status.label}</b>
            <span>{execution.failure_reason}</span>
          </div>
        )}
      </div>
    );
  }

  // 2. 运行中或已暂停：主标题展示最新阶段结论，副标展示当前单行瞬时动作，列表仅保留前序结论里程碑
  const priorMilestones =
    summary.milestones.length > 1 ? summary.milestones.slice(0, -1).slice(-5) : [];
  return (
    <div className={`agent-report active tone-${status.tone}`} role="status">
      <div className="agent-report-head">
        <div className="agent-report-headline">
          <span className={`report-dot ${isRunning ? "running" : "paused"}`} />
          <div className="agent-report-title-wrap">
            <span className="agent-report-title">{summary.headline}</span>
            {isRunning && summary.currentActivity && (
              <small className="agent-report-activity">{summary.currentActivity}…</small>
            )}
            {summary.detail && !execution.pending_confirmation && (
              <small className="agent-report-detail">{summary.detail}</small>
            )}
          </div>
        </div>
        <div className="agent-report-actions">
          {durationLabel && <span className="report-timer">{durationLabel}</span>}
          {actions.map((action) => (
            <button
              key={action}
              type="button"
              className={`report-ctrl-btn ${action === "cancel" ? "danger" : ""}`}
              disabled={controlPending}
              onClick={() => onControl(action)}
            >
              {action === "pause" ? "暂停" : action === "resume" ? "继续" : "取消"}
            </button>
          ))}
          <button type="button" className="report-trace-link" onClick={onInspect}>
            检查台 ↗
          </button>
        </div>
      </div>

      {priorMilestones.length > 0 && (
        <div className="agent-report-milestones">
          {priorMilestones.map((item) => (
            <div key={item.seq} className={`milestone-row status-${item.status}`}>
              <span className="milestone-marker">
                {item.status === "failed" ? "×" : item.status === "paused" ? "‖" : "✓"}
              </span>
              <div className="milestone-body">
                <span>{item.title}</span>
                {item.detail && <small>{item.detail}</small>}
              </div>
            </div>
          ))}
        </div>
      )}

      {execution.pending_confirmation && (
        <div className="confirm-banner in-agent" role="alert">
          <div className="confirm-banner-info">
            <b>需要你确认写操作：{execution.pending_confirmation.display_name}</b>
            <code>
              {execution.pending_confirmation.method}{" "}
              {execution.pending_confirmation.preview_url}
            </code>
          </div>
          <div className="confirm-banner-actions">
            <button
              type="button"
              className="tool-hub-action"
              disabled={controlPending}
              onClick={() =>
                onConfirmWrite?.(
                  execution.pending_confirmation!.operation_id,
                  "approve",
                )
              }
            >
              批准执行
            </button>
            <button
              type="button"
              className="tool-hub-action danger"
              disabled={controlPending}
              onClick={() =>
                onConfirmWrite?.(
                  execution.pending_confirmation!.operation_id,
                  "reject",
                )
              }
            >
              拒绝
            </button>
          </div>
        </div>
      )}

      {isPaused && !execution.pending_confirmation && execution.pause_reason && (
        <div className="agent-inline-alert warning">
          <b>已暂停</b>
          <span>{execution.pause_reason}</span>
        </div>
      )}
    </div>
  );
}
