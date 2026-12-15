import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import {
  ApiError,
  api,
  consumeExecutionStream,
  downloadUrl,
  fetchExecutionEvents,
  post,
  type Artifact,
  type Detail,
  type Execution,
  type ExecutionControlAction,
  type ExecutionEvent,
  type InputFile,
  type Receipt,
  type Session,
  type SystemStatus,
} from "./api/client";
import { AgentProgressReport } from "./components/AgentProgressReport";
import { ArtifactPreviewDrawer } from "./components/ArtifactPreviewDrawer";
import { ExecutionInspector } from "./components/ExecutionInspector";
import { MarkdownView } from "./components/MarkdownView";
import {
  buildConversationTurns,
  focusedExecutionAfterReceipt,
  executionsToRefresh,
  mergeDetailMonotonic,
  mergeExecutionEvents,
  mergePendingFile,
  pollUntilEnded,
  requestId,
  sessionDotClass,
  workspaceKey,
} from "./state/execution";
import "./styles.css";
import { SkillHub } from "./SkillHub";
import { ToolHub } from "./ToolHub";
import {
  buildConfirmationControlPayload,
  formatAuthorizedToolTokens,
  listTools,
  type ToolRecord,
} from "./tool-hub/api";

function App() {
  const [user, setUser] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [status, setStatus] = useState<SystemStatus>();
  useEffect(() => {
    const controller = new AbortController();
    api<{ user_id: string }>("/auth/me", { signal: controller.signal })
      .then((value) => setUser(value.user_id))
      .catch(() => {});
    const refresh = () =>
      api<SystemStatus>("/system/status", { signal: controller.signal })
        .then(setStatus)
        .catch(() => {});
    void refresh();
    const timer = setInterval(refresh, 5000);
    return () => {
      controller.abort();
      clearInterval(timer);
    };
  }, []);
  async function switchUser(next: string) {
    setPending(true);
    setError("");
    try {
      if (next) await post("/auth/dev-login", { user_id: next });
      else await post("/auth/logout", {});
      setUser(next);
    } catch (reason) {
      setError(message(reason));
    } finally {
      setPending(false);
    }
  }
  if (pending) return <main className="login">正在切换会话…</main>;
  if (user)
    return (
      <Workspace
        key={workspaceKey(user)}
        user={user}
        switchUser={switchUser}
        status={status}
        loginError={error}
      />
    );
  return (
    <main className="login">
      <div className="brand-mark">✳</div>
      <h1>
        <span className="statement-sans">agent-ctxrun</span>{" "}
        <span className="statement-serif">在硬隔离与独立核验下交付可信任务。</span>
      </h1>
      <p className="muted">选择开发态账号进入工作台或 Skill Hub</p>
      <div className="login-row">
        {["alice", "bob", "accept-user"].map((id) => (
          <button key={id} onClick={() => void switchUser(id)}>
            {id} ↗
          </button>
        ))}
      </div>
      {error && <p role="alert">{error}</p>}
      <footer>AGENT-CTXRUN · VERIFIABLE RUNTIME · SKILL HUB</footer>
    </main>
  );
}

function Workspace({
  user,
  switchUser,
  status,
  loginError,
}: {
  user: string;
  switchUser: (next: string) => Promise<void>;
  status?: SystemStatus;
  loginError: string;
}) {
  const [workspaceView, setWorkspaceView] = useState<"chat" | "skills" | "tools">("chat");
  const [availableTools, setAvailableTools] = useState<ToolRecord[]>([]);
  const [selectedToolIds, setSelectedToolIds] = useState<string[]>([]);
  const [sessions, setSessions] = useState<Session[]>([]);
  const [sessionId, setSessionId] = useState("");
  const [detail, setDetail] = useState<Detail>();
  const [goal, setGoal] = useState("");
  const [files, setFiles] = useState<InputFile[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [inspector, setInspector] = useState(true);
  const [focusedId, setFocusedId] = useState("");
  const [advanced, setAdvanced] = useState(false);
  const [systemPrompt, setSystemPrompt] = useState("");
  const [customRequestId, setCustomRequestId] = useState("");
  const [lastRequestId, setLastRequestId] = useState("");
  const [replayedId, setReplayedId] = useState("");
  const [controlPendingId, setControlPendingId] = useState("");
  const [revision, setRevision] = useState(0);
  const [previewTarget, setPreviewTarget] = useState<{
    executionId: string;
    artifact: Artifact;
  } | null>(null);
  const [eventsByExec, setEventsByExec] = useState<Record<string, ExecutionEvent[]>>({});
  const [loadedEventsExecs, setLoadedEventsExecs] = useState<Record<string, boolean>>({});
  const [loadingEventsId, setLoadingEventsId] = useState("");
  const [streamedAnswers, setStreamedAnswers] = useState<Record<string, string>>({});
  const [streamedThinking, setStreamedThinking] = useState<Record<string, string>>({});
  const action = useRef<AbortController | null>(null);
  const eventsRef = useRef<Record<string, ExecutionEvent[]>>({});
  eventsRef.current = eventsByExec;
  useEffect(() => {
    const controller = new AbortController();
    action.current = controller;
    api<Session[]>("/sessions", { signal: controller.signal })
      .then(setSessions)
      .catch((reason) => {
        if (!controller.signal.aborted) setError(message(reason));
      });
    return () => controller.abort();
  }, []);
  const reloadSessions = useCallback(async () => {
    setSessions(
      await api<Session[]>("/sessions", { signal: action.current?.signal }),
    );
  }, []);
  function openSession(id: string) {
    // 新建或切换会话时清空待发送草稿、附件、预览弹窗与上一会话错误提示，防止跨会话串台
    setDetail(undefined);
    setFocusedId("");
    setPreviewTarget(null);
    setGoal("");
    setFiles([]);
    setError("");
    setNotice("");
    setStreamedAnswers({});
    setStreamedThinking({});
    setSessionId(id);
  }
  const ensureExecutionEvents = useCallback(async (executionId: string) => {
    if (!executionId) return;
    const existing = eventsRef.current[executionId] ?? [];
    const afterSeq = existing.length ? existing[existing.length - 1].seq : 0;
    setLoadingEventsId(executionId);
    try {
      const page = await fetchExecutionEvents(executionId, afterSeq, 500, action.current?.signal);
      setEventsByExec((prev) => ({
        ...prev,
        [executionId]: mergeExecutionEvents(prev[executionId] ?? [], page.events),
      }));
      setLoadedEventsExecs((prev) => ({ ...prev, [executionId]: true }));
    } catch {
      // 网络抖动或旧执行无事件时不打断主对话体验
    } finally {
      setLoadingEventsId((cur) => (cur === executionId ? "" : cur));
    }
  }, []);
  useEffect(() => {
    if (!sessionId) return;
    const controller = new AbortController();
    const { signal } = controller;
    let fresh: Detail | undefined;
    void pollUntilEnded(
      async () => {
        if (fresh)
          await Promise.all(
            executionsToRefresh(fresh.executions)
              .map((row) =>
                api<Execution>(`/executions/${row.execution_id}`, { signal }),
              ),
          );
        fresh = await api<Detail>(`/sessions/${sessionId}`, { signal });
        return {
          executions: fresh.executions,
          hasPendingDispatch: fresh.messages.some(
            (message) => message.dispatch_state === "pending",
          ),
        };
      },
      () => setDetail((prev) => mergeDetailMonotonic(prev, fresh)),
      signal,
    )
      .then(() => {
        if (!signal.aborted) return reloadSessions();
      })
      .catch((reason) => {
        if (!signal.aborted) setError(message(reason));
      });
    return () => controller.abort();
  }, [sessionId, revision, reloadSessions]);

  async function createSession() {
    try {
      const created = await post<Session>(
        "/sessions",
        { title: "新任务" },
        action.current?.signal,
      );
      await reloadSessions();
      await openSession(created.session_id);
    } catch (reason) {
      setError(message(reason));
    }
  }

  async function upload(selected: FileList | File[] | null) {
    const picked = selected ? Array.from(selected) : [];
    if (!picked.length || !status?.capabilities.files) return;
    setError("");
    try {
      for (const file of picked) {
        const form = new FormData();
        form.append("file", file);
        const uploaded = await api<InputFile>("/files", {
          method: "POST",
          body: form,
          signal: action.current?.signal,
        });
        setFiles((current) => mergePendingFile(current, uploaded));
      }
    } catch (reason) {
      setError(message(reason));
    }
  }

  async function send() {
    if (!goal.trim() || busy) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const activeSession =
        sessionId ||
        (
          await post<Session>(
            "/sessions",
            { title: goal.trim().slice(0, 48) },
            action.current?.signal,
          )
        ).session_id;
      if (!sessionId) {
        setSessionId(activeSession);
        await reloadSessions();
      }
      const id = requestId(customRequestId);
      setLastRequestId(id);
      const receipt = await post<Receipt>(
        `/sessions/${activeSession}/messages`,
        {
          request_id: id,
          goal: goal.trim(),
          ...(systemPrompt.trim()
            ? { system_prompt: systemPrompt.trim() }
            : {}),
          ...(files.length
            ? { input_file_ids: files.map((file) => file.file_id) }
            : {}),
          ...(selectedToolIds.length
            ? { authorized_tools: formatAuthorizedToolTokens(selectedToolIds) }
            : {}),
        },
        action.current?.signal,
      );
      setGoal("");
      setFiles([]);
      setFocusedId((current) => focusedExecutionAfterReceipt(current, receipt));
      setRevision((value) => value + 1);
      if (receipt.execution_id && receipt.replayed) {
        setReplayedId(receipt.execution_id);
      }
      if (receipt.state === "pending") {
        setNotice("消息已保存，正在等待前序消息完成投递。");
      } else if (receipt.replayed) {
        setError("已重放既有 request_id，没有创建重复执行。");
      }
    } catch (reason) {
      setError(message(reason));
    } finally {
      setBusy(false);
    }
  }

  async function controlExecution(
    executionId: string,
    actionName: ExecutionControlAction,
  ) {
    setControlPendingId(executionId);
    setError("");
    try {
      await post<Receipt>(`/executions/${executionId}/controls`, {
        request_id: requestId(""),
        action: actionName,
      });
      setFocusedId(executionId);
      setRevision((value) => value + 1);
    } catch (reason) {
      setError(message(reason));
      setRevision((value) => value + 1);
    } finally {
      setControlPendingId("");
    }
  }

  useEffect(() => {
    void listTools("usable")
      .then((rows) => setAvailableTools(rows.filter((t) => t.status === "active")))
      .catch(() => setAvailableTools([]));
  }, [user, workspaceView]);

  async function confirmWriteOperation(
    executionId: string,
    operationId: string,
    decision: "approve" | "reject",
  ) {
    setControlPendingId(executionId);
    setError("");
    try {
      await post<Receipt>(
        `/executions/${executionId}/controls`,
        buildConfirmationControlPayload(requestId(""), operationId, decision),
      );
      setFocusedId(executionId);
      setRevision((value) => value + 1);
    } catch (reason) {
      setError(message(reason));
      setRevision((value) => value + 1);
    } finally {
      setControlPendingId("");
    }
  }

  const syncExecutionAndSession = useCallback(
    async (execId: string) => {
      if (!sessionId) return;
      const sig = action.current?.signal;
      try {
        // 关键顺序：先调 GET /executions/{id} 驱动 Gateway 从 Worker 同步权威终态并落盘 assistant 消息，
        // 再读 GET /sessions/{id} 刷新完整会话投影，彻底避免读回未同步的旧 running 造成闪烁循环。
        await api<Execution>(`/executions/${execId}`, { signal: sig });
        const synced = await api<Detail>(`/sessions/${sessionId}`, { signal: sig });
        setDetail((prev) => mergeDetailMonotonic(prev, synced));
        await reloadSessions();
      } catch {
        // 网络抖动时交由兜底轮询在下一周期补同步
      }
    },
    [sessionId, reloadSessions],
  );

  const runningExecutionKey = useMemo(() => {
    if (!detail) return "";
    return detail.executions
      .filter((row) => row.state === "running")
      .map((row) => row.execution_id)
      .sort()
      .join(",");
  }, [detail]);

  // 为当前会话所有 running 执行建立 SSE 实时流，毫秒级更新阶段汇报、检查台轨迹与打字机正文
  useEffect(() => {
    if (!runningExecutionKey) return;
    const ids = runningExecutionKey.split(",").filter(Boolean);
    const controller = new AbortController();
    const { signal } = controller;

    for (const execId of ids) {
      void (async () => {
        while (!signal.aborted) {
          const existing = eventsRef.current[execId] ?? [];
          const afterSeq = existing.length ? existing[existing.length - 1].seq : 0;
          let streamEnded = false;
          try {
            await consumeExecutionStream(execId, {
              afterSeq,
              signal,
              onTraceEvent: (ev) => {
                setEventsByExec((prev) => ({
                  ...prev,
                  [execId]: mergeExecutionEvents(prev[execId] ?? [], [ev]),
                }));
                setLoadedEventsExecs((prev) => ({ ...prev, [execId]: true }));
                if (ev.event_type === "tool_started" || ev.event_type === "stage_report") {
                  setStreamedAnswers((prev) =>
                    prev[execId] ? { ...prev, [execId]: "" } : prev,
                  );
                }
                if (ev.audience === "user_report") {
                  setDetail((prev) => {
                    if (!prev) return prev;
                    return {
                      ...prev,
                      executions: prev.executions.map((row) =>
                        row.execution_id === execId
                          ? {
                              ...row,
                              current_report: {
                                phase: ev.phase,
                                title: ev.title,
                                detail: ev.detail ?? null,
                                step_index: ev.step_index,
                                started_at: ev.created_at,
                              },
                            }
                          : row,
                      ),
                    };
                  });
                }
              },
              onAnswerDelta: (payload) => {
                setStreamedAnswers((prev) => ({
                  ...prev,
                  [execId]: (prev[execId] ?? "") + payload.delta,
                }));
              },
              onThinkingDelta: (payload) => {
                setStreamedThinking((prev) => ({
                  ...prev,
                  [execId]: (prev[execId] ?? "") + payload.delta,
                }));
              },
              onState: (st) => {
                setDetail((prev) => {
                  if (!prev) return prev;
                  return {
                    ...prev,
                    executions: prev.executions.map((row) => {
                      if (row.execution_id !== execId) return row;
                      if (row.state === "ended" && st.state !== "ended") return row;
                      return {
                        ...row,
                        state: st.state,
                        outcome: st.outcome,
                        progress: {
                          used_model_steps: st.used_model_steps,
                          max_model_steps: st.max_model_steps,
                        },
                        current_report: st.current_report ?? row.current_report,
                        pause_reason: st.pause_reason ?? row.pause_reason,
                        failure_reason: st.failure_reason ?? row.failure_reason,
                      };
                    }),
                  };
                });
                if (st.state === "ended" || st.state === "paused") {
                  streamEnded = true;
                  setStreamedAnswers((prev) => {
                    if (!(execId in prev)) return prev;
                    const next = { ...prev };
                    delete next[execId];
                    return next;
                  });
                  setStreamedThinking((prev) => {
                    if (!(execId in prev)) return prev;
                    const next = { ...prev };
                    delete next[execId];
                    return next;
                  });
                  void syncExecutionAndSession(execId);
                }
              },
            });
          } catch {
            // 连接中断时下方按 1.5s 退避重连，同时仍有 pollUntilEnded 兜底
          }
          if (streamEnded || signal.aborted) break;
          await new Promise((resolve) => setTimeout(resolve, 1500));
        }
      })();
    }

    return () => controller.abort();
  }, [runningExecutionKey, syncExecutionAndSession]);

  const focused =
    detail?.executions.find((row) => row.execution_id === focusedId) ??
    detail?.executions.at(-1);

  useEffect(() => {
    if (!inspector || !focused) return;
    if (focused.state === "running") return;
    if (loadedEventsExecs[focused.execution_id]) return;
    void ensureExecutionEvents(focused.execution_id);
  }, [inspector, focused, loadedEventsExecs, ensureExecutionEvents]);

  const turns = useMemo(
    () => buildConversationTurns(detail?.messages ?? [], detail?.executions ?? []),
    [detail?.messages, detail?.executions],
  );
  const currentError = error || loginError;
  return (
    <div className="app-shell" key={workspaceKey(user)}>
      <header className="topbar">
        <div className="brand">
          <span className="brand-mark">✳</span>
          <b>agent-ctxrun</b>
          <span className="slash">/</span>
          <span className="current-title">{detail?.title || "工作台"}</span>
        </div>
        <div className="top-actions">
          <button
            type="button"
            className="hub-switch-button"
            aria-pressed={workspaceView === "skills"}
            onClick={() =>
              setWorkspaceView((v) => (v === "skills" ? "chat" : "skills"))
            }
          >
            {workspaceView === "skills" ? "返回对话" : "Skill Hub"}
          </button>
          <button
            type="button"
            className="hub-switch-button"
            aria-pressed={workspaceView === "tools"}
            onClick={() =>
              setWorkspaceView((v) => (v === "tools" ? "chat" : "tools"))
            }
          >
            {workspaceView === "tools" ? "返回对话" : "Tool Hub"}
          </button>
          <div className="worker-state">
            <i className={status?.connected ? "led on" : "led"}></i>
            <span>
              {status?.mode === "mock" ? "Mock A-Stage" : "Real Worker"}
            </span>
            <small>
              {status?.capabilities.files ? "CHAT · FILES · VERIFY" : "CHAT"}
            </small>
          </div>
          <select
            id="dev-user-select"
            name="dev_user_id"
            aria-label="开发态用户"
            value={user}
            onChange={(event) => void switchUser(event.target.value)}
          >
            <option>alice</option>
            <option>bob</option>
            <option>accept-user</option>
          </select>
          <button
            className="icon-button"
            onClick={() => setInspector((value) => !value)}
            aria-label="切换内核检查台"
          >
            ◫
          </button>
        </div>
      </header>
      {workspaceView === "skills" && <SkillHub />}
      {workspaceView === "tools" && <ToolHub currentUser={user} />}
      <div className="layout" hidden={workspaceView !== "chat"}>
        <aside className="sidebar">
          <button className="new-task" onClick={createSession}>
            <span>＋</span> 新建任务{" "}
          </button>
          <p className="section-label">
            最近会话 <span>{sessions.length}</span>
          </p>
          <nav>
            {sessions.map((item) => (
              <button
                key={item.session_id}
                className={`session-link ${sessionId === item.session_id ? "selected" : ""}`}
                onClick={() => void openSession(item.session_id)}
              >
                <span className="session-glyph">◦</span>
                <span className="session-name">{item.title}</span>
                <i className={sessionDotClass(item.latest_execution)} />
              </button>
            ))}
          </nav>
          <div className="side-bottom">
            <span className="avatar">{user[0].toUpperCase()}</span>
            <span>
              <b>{user}</b>
              <small>开发态用户</small>
            </span>
            <button title="退出登录" onClick={() => void switchUser("")}>
              ↪
            </button>
          </div>
        </aside>
        <main className="conversation">
          <div className="conversation-inner">
            {!detail?.messages.length && (
              <section className="welcome">
                <p className="eyebrow">AGENT-CTXRUN · VERIFIABLE RUNTIME</p>
                <h1>
                  <span className="statement-sans">你好，{user}。</span>
                  <span className="statement-serif">今天想交付哪项可信任务？</span>
                </h1>
                <p className="welcome-copy">
                  描述你要完成的工作。每次执行的输入摘要、步骤预算与服务侧核验证据都会在右侧检查台留档。
                </p>
                <div className="suggestions">
                  <button
                    onClick={() =>
                      setGoal("请读取并解析上传文件的内容结构、行数和核心结论。")
                    }
                  >
                    <span>↗</span>
                    <b>解析上传文件</b>
                    <small>支持 CSV、JSON、文本等通用分析</small>
                  </button>
                  <button
                    onClick={() =>
                      setGoal("按输入顺序追加 CSV，保留重复行和一个表头")
                    }
                  >
                    <span>▤</span>
                    <b>追加 CSV 文件</b>
                    <small>保留顺序、原始记录与重复行</small>
                  </button>
                  <button onClick={() => setGoal("合并它们")}>
                    <span>⌁</span>
                    <b>检查规则歧义</b>
                    <small>验证缺少规则时如何处理</small>
                  </button>
                </div>
              </section>
            )}
            {turns.map((turn) => {
              const linkedExecution = turn.execution;
              const executionId = linkedExecution?.execution_id ?? null;
              const turnEvents = executionId ? (eventsByExec[executionId] ?? []) : [];
              const liveDraft = executionId ? (streamedAnswers[executionId] ?? "") : "";
              const visibleArtifacts = linkedExecution?.artifacts ?? [];
              const primaryArtifacts = visibleArtifacts.filter(
                (artifact) =>
                  artifact.artifact_kind === "stage" ||
                  (artifact.role ?? "primary") === "primary",
              );
              const supportingArtifacts = visibleArtifacts.filter(
                (artifact) =>
                  artifact.artifact_kind !== "stage" &&
                  artifact.role === "supporting",
              );
              const hasAgentBlock = Boolean(linkedExecution || turn.assistantMessage);
              const isFocusedTurn = Boolean(executionId && focused?.execution_id === executionId);

              return (
                <section
                  className={`turn ${isFocusedTurn ? "focused" : ""}`}
                  key={turn.turnId}
                >
                  {turn.userMessage && (
                    <div className="turn-user">
                      <div className="user-bubble">
                        <div className="user-bubble-text">{turn.userMessage.content}</div>
                        {turn.userMessage.attachments?.length > 0 && (
                          <div className="attachment-list">
                            {turn.userMessage.attachments.map((file, index) => (
                              <span
                                className="file-chip"
                                key={`${file.file_id}-${index}`}
                              >
                                ▤ {file.filename} · {formatSize(file.size_bytes)}
                              </span>
                            ))}
                          </div>
                        )}
                        {turn.userMessage.dispatch_state === "pending" && (
                          <div className="dispatch-status" role="status">
                            等待 Worker 接收…
                          </div>
                        )}
                      </div>
                    </div>
                  )}

                  {hasAgentBlock && (
                    <div className="turn-agent">
                      <div className="agent-header">
                        <span className="assistant-icon">✳</span>
                        <span className="agent-name">Agent</span>
                        {linkedExecution?.superseded_by_execution_id && (
                          <span className="agent-superseded-pill">
                            已由新指令接棒 → {linkedExecution.superseded_by_execution_id.slice(0, 10)}
                          </span>
                        )}
                      </div>

                      {linkedExecution && (
                        <AgentProgressReport
                          execution={linkedExecution}
                          events={turnEvents}
                          controlPending={
                            controlPendingId === linkedExecution.execution_id
                          }
                          onControl={(actionName) =>
                            void controlExecution(
                              linkedExecution.execution_id,
                              actionName,
                            )
                          }
                          onConfirmWrite={(opId, decision) =>
                            void confirmWriteOperation(
                              linkedExecution.execution_id,
                              opId,
                              decision,
                            )
                          }
                          onExpandRequest={() => {
                            if (
                              executionId &&
                              !loadedEventsExecs[executionId]
                            ) {
                              void ensureExecutionEvents(executionId);
                            }
                          }}
                          onInspect={() => {
                            if (executionId) {
                              setFocusedId(executionId);
                              setInspector(true);
                              if (!loadedEventsExecs[executionId]) {
                                void ensureExecutionEvents(executionId);
                              }
                            }
                          }}
                        />
                      )}

                      {turn.assistantMessage ? (
                        <div className="agent-answer">
                          <MarkdownView
                            markdown={turn.assistantMessage.content}
                            className="chat-markdown"
                            stripFrontmatter={false}
                            emptyText="（暂无文本结论，请查看下方交付产物）"
                          />
                        </div>
                      ) : (
                        linkedExecution?.state === "running" &&
                        liveDraft.trim().length > 0 && (
                          <div className="agent-answer streaming">
                            <MarkdownView
                              markdown={liveDraft}
                              className="chat-markdown"
                              stripFrontmatter={false}
                            />
                            <span className="stream-cursor" aria-hidden="true" />
                          </div>
                        )
                      )}

                      {(primaryArtifacts.length > 0 ||
                        supportingArtifacts.length > 0) &&
                        linkedExecution && (
                          <div className="artifact-delivery-list">
                            {primaryArtifacts.map((artifact) => (
                              <div
                                className="artifact-delivery-card"
                                key={artifact.artifact_id}
                              >
                                <span className="artifact-delivery-glyph">▤</span>
                                <div className="artifact-delivery-meta">
                                  <b>{artifact.filename}</b>
                                  <small>
                                    {artifact.artifact_kind === "stage"
                                      ? "阶段材料 · "
                                      : artifact.description
                                        ? `${artifact.description} · `
                                        : ""}
                                    {formatSize(artifact.size_bytes)}
                                  </small>
                                </div>
                                <div className="artifact-delivery-actions">
                                  <button
                                    type="button"
                                    className="artifact-action-btn"
                                    onClick={() =>
                                      setPreviewTarget({
                                        executionId: linkedExecution.execution_id,
                                        artifact,
                                      })
                                    }
                                  >
                                    预览
                                  </button>
                                  <a
                                    className="artifact-action-btn primary"
                                    href={downloadUrl(
                                      linkedExecution.execution_id,
                                      artifact.artifact_id,
                                    )}
                                  >
                                    ↓ 下载
                                  </a>
                                </div>
                              </div>
                            ))}
                            {supportingArtifacts.length > 0 && (
                              <details className="artifact-supporting-group">
                                <summary className="artifact-supporting-summary">
                                  核验与辅助材料（{supportingArtifacts.length}）：
                                  {supportingArtifacts
                                    .map((item) => item.filename)
                                    .join("、")}
                                </summary>
                                <div className="artifact-supporting-list">
                                  {supportingArtifacts.map((artifact) => (
                                    <div
                                      className="artifact-supporting-row"
                                      key={artifact.artifact_id}
                                    >
                                      <div className="artifact-supporting-meta">
                                        <span>{artifact.filename}</span>
                                        <small>
                                          {artifact.description
                                            ? `${artifact.description} · `
                                            : ""}
                                          {formatSize(artifact.size_bytes)}
                                        </small>
                                      </div>
                                      <div className="artifact-delivery-actions">
                                        <button
                                          type="button"
                                          className="artifact-action-btn"
                                          onClick={() =>
                                            setPreviewTarget({
                                              executionId:
                                                linkedExecution.execution_id,
                                              artifact,
                                            })
                                          }
                                        >
                                          预览
                                        </button>
                                        <a
                                          className="artifact-action-btn"
                                          href={downloadUrl(
                                            linkedExecution.execution_id,
                                            artifact.artifact_id,
                                          )}
                                        >
                                          ↓ 下载
                                        </a>
                                      </div>
                                    </div>
                                  ))}
                                </div>
                              </details>
                            )}
                          </div>
                        )}
                    </div>
                  )}
                </section>
              );
            })}
            {currentError && (
              <div
                className={`notice ${currentError.startsWith("已重放") ? "info" : ""}`}
                role="alert"
              >
                {currentError}
                <button onClick={() => setError("")}>×</button>
              </div>
            )}
            {notice && (
              <div className="notice info" role="status">
                {notice}
                <button onClick={() => setNotice("")}>×</button>
              </div>
            )}
            <div className="composer-wrap">
              <div className="composer">
                <textarea
                  id="goal-input"
                  name="goal"
                  aria-label="描述你的目标"
                  placeholder="描述你希望完成的工作…"
                  value={goal}
                  onChange={(event) => setGoal(event.target.value)}
                  onKeyDown={(event) => {
                    if (
                      event.key === "Enter" &&
                      !event.shiftKey &&
                      !event.nativeEvent.isComposing
                    ) {
                      event.preventDefault();
                      void send();
                    }
                  }}
                  onDragOver={(event) => event.preventDefault()}
                  onDrop={(event) => {
                    event.preventDefault();
                    void upload(event.dataTransfer.files);
                  }}
                />
                <div className="composer-footer">
                  <div className="composer-tools">
                    <label
                      className={`tool-button ${status?.capabilities.files ? "" : "disabled"}`}
                      title={
                        status?.capabilities.files
                          ? "添加文件（最大 64 MiB）"
                          : "当前 Worker 模式不支持文件"
                      }
                    >
                      ＋<span>添加文件</span>
                      <input
                        id="file-upload"
                        name="file"
                        type="file"
                        multiple
                        disabled={!status?.capabilities.files}
                        onChange={(event) => {
                          const selected = Array.from(event.currentTarget.files ?? []);
                          event.currentTarget.value = "";
                          void upload(selected);
                        }}
                      />
                    </label>
                    <button
                      className="tool-button"
                      onClick={() => setAdvanced((value) => !value)}
                    >
                      ⚙<span>联调参数</span>
                    </button>
                  </div>
                  <span className="enter-hint">
                    Enter 发送 · Shift + Enter 换行
                  </span>
                  <button
                    className="send-button"
                    aria-label="发送"
                    disabled={busy || !goal.trim()}
                    onClick={() => void send()}
                  >
                    {busy ? <span className="spinner" /> : "↑"}
                  </button>
                </div>
                {availableTools.length > 0 && (
                  <div className="tool-chip-bar" aria-label="授权 Tool">
                    {availableTools.map((tool) => {
                      const active = selectedToolIds.includes(tool.tool_id);
                      return (
                        <button
                          key={tool.tool_id}
                          type="button"
                          className={`tool-chip ${active ? "active" : ""}`}
                          onClick={() =>
                            setSelectedToolIds((prev) =>
                              prev.includes(tool.tool_id)
                                ? prev.filter((id) => id !== tool.tool_id)
                                : [...prev, tool.tool_id],
                            )
                          }
                        >
                          {tool.display_name}
                        </button>
                      );
                    })}
                  </div>
                )}
                {files.length > 0 && (
                  <div className="pending-files">
                    {files.map((file) => (
                      <span key={file.file_id} className="file-chip">
                        ▤ {file.filename} · {formatSize(file.size_bytes)}{" "}
                        <button
                          onClick={() =>
                            setFiles((current) =>
                              current.filter(
                                (item) => item.file_id !== file.file_id,
                              ),
                            )
                          }
                        >
                          ×
                        </button>
                      </span>
                    ))}
                  </div>
                )}
                {advanced && (
                  <div className="advanced-panel">
                    <label>
                      System prompt
                      <textarea
                        id="system-prompt-input"
                        name="system_prompt"
                        value={systemPrompt}
                        onChange={(event) =>
                          setSystemPrompt(event.target.value)
                        }
                        placeholder="可选的执行指引"
                      />
                    </label>
                    <label>
                      request_id
                      <div className="request-input">
                        <input
                          id="request-id-input"
                          name="request_id"
                          value={customRequestId}
                          onChange={(event) =>
                            setCustomRequestId(event.target.value)
                          }
                          placeholder="自动生成唯一请求号"
                        />
                        <button
                          onClick={() => setCustomRequestId(lastRequestId)}
                          disabled={!lastRequestId}
                        >
                          复用上一条
                        </button>
                      </div>
                    </label>
                  </div>
                )}
              </div>
              <p className="composer-note">
                执行状态由 Worker 提供 · 独立核验后才发布交付产物
              </p>
            </div>
          </div>
        </main>
        {inspector && (
          <ExecutionInspector
            execution={
              focused && {
                ...focused,
                replayed:
                  focused.replayed || focused.execution_id === replayedId,
              }
            }
            events={focused ? (eventsByExec[focused.execution_id] ?? []) : []}
            loadingEvents={Boolean(
              focused && loadingEventsId === focused.execution_id,
            )}
            streamedThinking={
              focused ? (streamedThinking[focused.execution_id] ?? "") : ""
            }
            onClose={() => setInspector(false)}
            controlPending={controlPendingId === focused?.execution_id}
            onControl={(actionName) =>
              focused && void controlExecution(focused.execution_id, actionName)
            }
            onPreview={(artifact) =>
              focused &&
              setPreviewTarget({
                executionId: focused.execution_id,
                artifact,
              })
            }
          />
        )}
      </div>
      <ArtifactPreviewDrawer
        executionId={previewTarget?.executionId ?? ""}
        artifact={previewTarget?.artifact ?? null}
        onClose={() => setPreviewTarget(null)}
      />
    </div>
  );
}

function formatSize(size: number) {
  return size < 1024 ? `${size} B` : `${(size / 1024).toFixed(1)} KB`;
}
function message(reason: unknown) {
  return reason instanceof ApiError
    ? reason.message
    : reason instanceof Error
      ? reason.message
      : "请求未完成，请检查 Gateway 状态后重试。";
}

createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <App />
  </React.StrictMode>,
);
