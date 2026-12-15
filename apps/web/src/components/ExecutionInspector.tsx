/**
 * 右侧碳黑座舱“EXECUTION TRACE / 内核检查台”。
 * 聚焦展示完整步骤级时间线（含脱敏工具入参、状态码、返回预览、思考摘要、耗时），
 * 并将生命周期元数据收拢为顶部紧凑区，彻底修复长键名重叠问题。
 */
import { useMemo, useState } from "react";
import {
  downloadUrl,
  type Artifact,
  type Execution,
  type ExecutionControlAction,
  type ExecutionEvent,
} from "../api/client";
import {
  executionControlActions,
  executionDisplay,
  formatDuration,
} from "../state/execution";

type TimelineFilter = "all" | "tools" | "reports" | "alerts";

interface ExecutionInspectorProps {
  execution?: Execution;
  events: ExecutionEvent[];
  loadingEvents: boolean;
  streamedThinking: string;
  controlPending: boolean;
  onControl: (actionName: ExecutionControlAction) => void;
  onClose: () => void;
  onPreview: (artifact: Artifact) => void;
}

export function ExecutionInspector({
  execution,
  events,
  loadingEvents,
  streamedThinking,
  controlPending,
  onControl,
  onClose,
  onPreview,
}: ExecutionInspectorProps) {
  const [filter, setFilter] = useState<TimelineFilter>("all");
  const [expandedSeqs, setExpandedSeqs] = useState<Record<number, boolean>>({});
  const [metaOpen, setMetaOpen] = useState(false);
  const [copiedSeq, setCopiedSeq] = useState<number | null>(null);

  const filteredEvents = useMemo(() => {
    return events.filter((ev) => {
      if (filter === "tools") {
        return ev.event_type === "tool_started" || ev.event_type === "tool_finished";
      }
      if (filter === "reports") {
        return ev.audience === "user_report";
      }
      if (filter === "alerts") {
        return (
          ev.status === "failed" ||
          ev.status === "paused" ||
          ev.event_type === "guard_notice" ||
          ev.event_type === "confirmation_requested"
        );
      }
      // 全部视图默认隐藏与 tool_finished 紧邻配对的已完成 tool_started 噪音，或保留完整时间线
      return true;
    });
  }, [events, filter]);

  const totalElapsedMs = useMemo(() => {
    const stamps = events
      .map((item) => Date.parse(item.created_at))
      .filter((n) => Number.isFinite(n));
    if (stamps.length < 2) return null;
    return Math.max(0, stamps[stamps.length - 1] - stamps[0]);
  }, [events]);

  const toggleSeq = (seq: number) => {
    setExpandedSeqs((prev) => ({ ...prev, [seq]: !prev[seq] }));
  };

  const copyPayload = async (seq: number, text: string) => {
    try {
      await navigator.clipboard.writeText(text);
      setCopiedSeq(seq);
      setTimeout(() => setCopiedSeq((cur) => (cur === seq ? null : cur)), 1500);
    } catch {
      // 非 HTTPS 环境下静默降级
    }
  };

  const actions = execution ? executionControlActions(execution) : [];
  const status = execution ? executionDisplay(execution) : null;
  const budgetPct = execution?.progress.max_model_steps
    ? Math.min(
        100,
        (execution.progress.used_model_steps / execution.progress.max_model_steps) * 100,
      )
    : 0;

  return (
    <aside className="inspector">
      <div className="inspector-head">
        <div>
          <p className="eyebrow">EXECUTION TRACE</p>
          <h2>内核检查台</h2>
        </div>
        <button
          type="button"
          className="icon-button light"
          onClick={onClose}
          aria-label="收起检查台"
        >
          ×
        </button>
      </div>

      {!execution ? (
        <div className="inspector-empty">
          <span>◈</span>
          <p>执行轨迹将在这里呈现</p>
          <small>发起提问或选择任意回合，实时查看每一步推理、工具调用、入参明细与核验证据。</small>
        </div>
      ) : (
        <div className="inspector-scroll">
          {/* 顶部紧凑运行总览：合并生命周期状态、预算进度与可折叠底层元数据 */}
          <section className="trace-card trace-overview">
            <div className="card-heading">
              <span>OVERVIEW</span>
              <span className={`state-badge ${status?.tone ?? ""}`}>
                <i />
                {status?.badge}
              </span>
            </div>

            <div className="overview-metrics">
              <div className="overview-metric">
                <small>MODEL STEPS</small>
                <strong>
                  {execution.progress.used_model_steps}
                  <i> / {execution.progress.max_model_steps || "—"}</i>
                </strong>
              </div>
              <div className="overview-metric">
                <small>TRACE EVENTS</small>
                <strong>{events.length}</strong>
              </div>
              <div className="overview-metric">
                <small>DURATION</small>
                <strong>{formatDuration(totalElapsedMs) || (execution.state === "running" ? "进行中" : "—")}</strong>
              </div>
            </div>

            <div className="budget-track">
              <i style={{ width: `${budgetPct}%` }} />
            </div>

            {actions.length > 0 && (
              <div className="execution-controls">
                {actions.map((action) => (
                  <button
                    key={action}
                    type="button"
                    className={`control-button ${action === "cancel" ? "danger" : ""}`}
                    disabled={controlPending}
                    onClick={() => onControl(action)}
                  >
                    {action === "pause" ? "暂停执行" : action === "resume" ? "恢复执行" : "取消执行"}
                  </button>
                ))}
              </div>
            )}

            <button
              type="button"
              className="meta-collapse-toggle"
              onClick={() => setMetaOpen((v) => !v)}
              aria-expanded={metaOpen}
            >
              <span>执行元数据（ID / 协调阶段 / 交付范围）</span>
              <span>{metaOpen ? "▴" : "▾"}</span>
            </button>

            {metaOpen && (
              <dl className="trace-meta-dl">
                <dt>execution_id</dt>
                <dd>{execution.execution_id}</dd>
                <dt>request_id</dt>
                <dd>{execution.request_id}</dd>
                <dt>state</dt>
                <dd>
                  {execution.state}
                  {execution.outcome ? ` / ${execution.outcome}` : ""}
                </dd>
                <dt>coordination_phase</dt>
                <dd>{coordinationLabel(execution.coordination_phase) || "NONE"}</dd>
                <dt>completion_scope</dt>
                <dd>{completionScopeLabel(execution.completion_scope)}</dd>
                {execution.superseded_by_execution_id && (
                  <>
                    <dt>superseded_by</dt>
                    <dd>{execution.superseded_by_execution_id}</dd>
                  </>
                )}
                <dt>replayed</dt>
                <dd>{execution.replayed ? "是 · 幂等重放" : "否 · 新执行"}</dd>
              </dl>
            )}
          </section>

          {/* 01 / EXECUTION TIMELINE：核心步骤轨迹主视口 */}
          <section className="trace-card trace-timeline-card">
            <div className="card-heading">
              <span>01 / EXECUTION TIMELINE</span>
              <span className="timeline-count">{filteredEvents.length} 条</span>
            </div>

            <div className="timeline-filters" role="tablist" aria-label="轨迹筛选">
              {(
                [
                  ["all", "全部"],
                  ["tools", "工具"],
                  ["reports", "汇报"],
                  ["alerts", "告警"],
                ] as const
              ).map(([key, label]) => (
                <button
                  key={key}
                  type="button"
                  role="tab"
                  aria-selected={filter === key}
                  className={`timeline-filter-pill ${filter === key ? "active" : ""}`}
                  onClick={() => setFilter(key)}
                >
                  {label}
                </button>
              ))}
            </div>

            {loadingEvents && !events.length ? (
              <p className="empty-inline">正在加载执行轨迹…</p>
            ) : !filteredEvents.length && !streamedThinking ? (
              <p className="empty-inline">
                {events.length
                  ? "当前筛选条件下暂无匹配事件"
                  : execution.state === "running"
                    ? "等待 Worker 上报第一条轨迹事件…"
                    : "该历史执行未记录细粒度轨迹"}
              </p>
            ) : (
              <ol className="trace-timeline-list">
                {filteredEvents.map((ev) => {
                  const isOpen = Boolean(expandedSeqs[ev.seq]);
                  const tone = timelineTone(ev);
                  const hasDetail = hasExpandableDetails(ev);
                  const argsObj = ev.payload?.arguments as Record<string, unknown> | undefined;
                  const resultPreview =
                    typeof ev.payload?.result_preview === "string"
                      ? ev.payload.result_preview
                      : "";
                  const thinkingSummary =
                    typeof ev.payload?.thinking_summary === "string"
                      ? ev.payload.thinking_summary
                      : "";
                  const contentPreview =
                    typeof ev.payload?.content_preview === "string"
                      ? ev.payload.content_preview
                      : "";

                  return (
                    <li
                      key={ev.seq}
                      className={`timeline-item tone-${tone} status-${ev.status} ${isOpen ? "open" : ""}`}
                    >
                      <button
                        type="button"
                        className="timeline-row-btn"
                        onClick={() => hasDetail && toggleSeq(ev.seq)}
                        aria-expanded={hasDetail ? isOpen : undefined}
                      >
                        <span className={`timeline-node tone-${tone}`} />
                        <div className="timeline-row-main">
                          <div className="timeline-row-top">
                            <span className="timeline-title">{ev.title}</span>
                            <span className="timeline-badges">
                              {ev.step_index > 0 && (
                                <code className="timeline-step">S{ev.step_index}</code>
                              )}
                              {ev.duration_ms !== null && ev.duration_ms !== undefined && (
                                <code className="timeline-dur">
                                  {formatDuration(ev.duration_ms)}
                                </code>
                              )}
                              {hasDetail && (
                                <span className="timeline-chevron">{isOpen ? "▴" : "▾"}</span>
                              )}
                            </span>
                          </div>
                          {ev.detail && <small className="timeline-sub">{ev.detail}</small>}
                        </div>
                      </button>

                      {isOpen && hasDetail && (
                        <div className="timeline-detail-panel">
                          {thinkingSummary && (
                            <div className="detail-block">
                              <div className="detail-block-head">
                                <span>思考摘要</span>
                              </div>
                              <pre>{thinkingSummary}</pre>
                            </div>
                          )}
                          {argsObj && Object.keys(argsObj).length > 0 && (
                            <div className="detail-block">
                              <div className="detail-block-head">
                                <span>业务入参（已脱敏）</span>
                                <button
                                  type="button"
                                  onClick={() =>
                                    void copyPayload(ev.seq, JSON.stringify(argsObj, null, 2))
                                  }
                                >
                                  {copiedSeq === ev.seq ? "已复制" : "复制"}
                                </button>
                              </div>
                              <pre>{JSON.stringify(argsObj, null, 2)}</pre>
                            </div>
                          )}
                          {resultPreview && (
                            <div className="detail-block">
                              <div className="detail-block-head">
                                <span>
                                  返回预览
                                  {typeof ev.payload?.status_code === "number"
                                    ? ` · HTTP ${ev.payload.status_code}`
                                    : typeof ev.payload?.exit_code === "number"
                                      ? ` · exit ${ev.payload.exit_code}`
                                      : ""}
                                </span>
                                <button
                                  type="button"
                                  onClick={() => void copyPayload(ev.seq, resultPreview)}
                                >
                                  {copiedSeq === ev.seq ? "已复制" : "复制"}
                                </button>
                              </div>
                              <pre>{resultPreview}</pre>
                            </div>
                          )}
                          {!resultPreview && contentPreview && ev.event_type === "model_step_finished" && (
                            <div className="detail-block">
                              <div className="detail-block-head">
                                <span>
                                  模型输出摘要
                                  {typeof ev.payload?.output_tokens === "number" &&
                                  ev.payload.output_tokens > 0
                                    ? ` · ${ev.payload.output_tokens} tok`
                                    : ""}
                                </span>
                              </div>
                              <pre>{contentPreview}</pre>
                            </div>
                          )}
                          {!thinkingSummary &&
                            (!argsObj || !Object.keys(argsObj).length) &&
                            !resultPreview &&
                            !contentPreview &&
                            Object.keys(ev.payload || {}).length > 0 && (
                              <div className="detail-block">
                                <div className="detail-block-head">
                                  <span>事件载荷</span>
                                </div>
                                <pre>{JSON.stringify(ev.payload, null, 2)}</pre>
                              </div>
                            )}
                        </div>
                      )}
                    </li>
                  );
                })}
              </ol>
            )}

            {execution.state === "running" && streamedThinking.trim() && (
              <div className="live-thinking-box">
                <div className="live-thinking-head">
                  <span className="report-dot running" />
                  <span>实时推理流</span>
                </div>
                <pre>{streamedThinking.slice(-1500)}</pre>
              </div>
            )}
          </section>

          {/* 02 / INPUTS & ARTIFACTS */}
          <section className="trace-card">
            <div className="card-heading">
              <span>02 / INPUTS & ARTIFACTS</span>
              <span className="timeline-count">
                {(execution.verification?.inputs?.length ?? 0) + execution.artifacts.length}
              </span>
            </div>
            {execution.verification?.inputs?.map((file) => (
              <div className="resource" key={file.sha256}>
                <span className="resource-glyph">▤</span>
                <div>
                  <b>{file.filename}</b>
                  <small>INPUT · {formatSize(file.size_bytes)}</small>
                  <code>SHA256 · {file.sha256.slice(0, 24)}…</code>
                </div>
              </div>
            ))}
            {execution.artifacts.map((artifact) => (
              <div className="resource" key={artifact.sha256}>
                <span className="resource-glyph">▤</span>
                <div>
                  <b>{artifact.filename}</b>
                  <small>
                    {artifactLabel(artifact)} · {formatSize(artifact.size_bytes)}
                  </small>
                  <code>SHA256 · {artifact.sha256.slice(0, 24)}…</code>
                </div>
                <div className="resource-actions">
                  <button
                    type="button"
                    onClick={() => onPreview(artifact)}
                    aria-label={`预览${artifact.filename}`}
                    title="在线预览"
                  >
                    预览
                  </button>
                  <a
                    href={downloadUrl(execution.execution_id, artifact.artifact_id)}
                    aria-label={`下载${artifact.filename}`}
                    title="下载文件"
                  >
                    ↓
                  </a>
                </div>
              </div>
            ))}
            {!execution.artifacts.length && !execution.verification?.inputs?.length && (
              <p className="empty-inline">暂无文件输入或交付产物</p>
            )}
          </section>

          {/* 03 / VERIFICATION GATE */}
          <section className="trace-card">
            <div className="card-heading">
              <span>03 / VERIFICATION GATE</span>
              {execution.verification?.rule_version && (
                <code>{execution.verification.rule_version}</code>
              )}
            </div>
            {execution.verification?.checks.map((check, index) => (
              <div className="check-row" key={`${check.name}-${index}`}>
                <span className={check.passed ? "check-mark pass" : "check-mark fail"}>
                  {check.passed ? "✓" : "×"}
                </span>
                <div>
                  <b>{check.name}</b>
                  <small>
                    {check.detail ||
                      `期望 ${formatValue(check.expected)} · 实测 ${formatValue(check.actual)}`}
                  </small>
                </div>
                <strong className={check.passed ? "pass-text" : "fail-text"}>
                  {check.passed ? "PASS" : "FAIL"}
                </strong>
              </div>
            ))}
            {!execution.verification?.checks.length && (
              <p className="empty-inline">当前执行没有文件核验项</p>
            )}
            {execution.verification?.artifact_version && (
              <div className="evidence-digest">
                <small>ARTIFACT SHA-256</small>
                <code>{execution.verification.artifact_version}</code>
              </div>
            )}
          </section>

          {execution.pause_reason && execution.state === "paused" && (
            <div className="pause-card">
              <b>执行已暂停</b>
              <p>{execution.pause_reason}</p>
            </div>
          )}
          {execution.failure_reason && (
            <div className="failure-card">
              <b>执行未通过</b>
              <p>{execution.failure_reason}</p>
            </div>
          )}
        </div>
      )}
    </aside>
  );
}

function timelineTone(ev: ExecutionEvent): "thinking" | "read" | "edit" | "done" | "error" {
  if (ev.status === "failed") return "error";
  if (ev.phase === "done" || ev.event_type === "verification_finished" || ev.event_type === "artifact_published") {
    return "done";
  }
  if (ev.phase === "fetching") return "read";
  if (ev.event_type === "tool_started" || ev.event_type === "tool_finished" || ev.phase === "working") {
    return "edit";
  }
  return "thinking";
}

function hasExpandableDetails(ev: ExecutionEvent): boolean {
  const payload = ev.payload || {};
  return Boolean(
    payload.thinking_summary ||
      payload.result_preview ||
      payload.content_preview ||
      (payload.arguments && Object.keys(payload.arguments as object).length > 0) ||
      Object.keys(payload).length > 0,
  );
}

function coordinationLabel(phase: Execution["coordination_phase"]): string {
  if (phase === "pending_intent") return "PENDING INTENT";
  if (phase === "waiting_handover") return "WAITING HANDOVER";
  if (phase === "executing") return "EXECUTING";
  if (phase === "completed_control") return "CONTROL DONE";
  return "";
}

function completionScopeLabel(scope: Execution["completion_scope"]): string {
  if (scope === "stage_delivery") return "STAGE DELIVERY";
  if (scope === "control_action") return "CONTROL ACTION";
  return "GOAL DELIVERY";
}

function artifactLabel(artifact: Artifact): string {
  if (artifact.artifact_kind === "stage") return "STAGE";
  return artifact.is_verified ? "VERIFIED" : "UNVERIFIED";
}

function formatValue(value: unknown): string {
  if (value === undefined || value === null) return "—";
  if (typeof value === "string" || typeof value === "number") return String(value);
  return JSON.stringify(value);
}

function formatSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  return `${(bytes / 1024).toFixed(1)} KB`;
}
