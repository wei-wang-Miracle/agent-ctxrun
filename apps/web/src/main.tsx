import React, { useCallback, useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import {
  ApiError,
  api,
  downloadUrl,
  post,
  type Artifact,
  type Detail,
  type Execution,
  type ExecutionControlAction,
  type InputFile,
  type Receipt,
  type Session,
  type SystemStatus,
} from "./api/client";
import { ArtifactPreviewDrawer } from "./components/ArtifactPreviewDrawer";
import { MarkdownView } from "./components/MarkdownView";
import {
  executionControlActions,
  executionDisplay,
  focusedExecutionAfterReceipt,
  executionsToRefresh,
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
  const action = useRef<AbortController | null>(null);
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
    setSessionId(id);
  }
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
      () => setDetail(fresh),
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

  const focused =
    detail?.executions.find((row) => row.execution_id === focusedId) ??
    detail?.executions.at(-1);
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
            {detail?.messages.map((message) => {
              const executionId = message.execution_id;
              const linkedExecution = executionId
                ? detail.executions.find(
                    (row) => row.execution_id === executionId,
                  )
                : undefined;
              const visibleArtifacts = linkedExecution?.artifacts.filter(
                (artifact) =>
                  artifact.artifact_kind ===
                  (message.role === "user" ? "stage" : "final"),
              ) ?? [];
              const primaryArtifacts =
                message.role === "user"
                  ? visibleArtifacts
                  : visibleArtifacts.filter(
                      (artifact) => (artifact.role ?? "primary") === "primary",
                    );
              const supportingArtifacts =
                message.role === "user"
                  ? []
                  : visibleArtifacts.filter(
                      (artifact) => artifact.role === "supporting",
                    );
              return (
                <article
                  className={`message ${message.role}`}
                  key={message.message_id}
                >
                  <div className="message-label">
                    {message.role === "user" ? (
                      <>
                        <span className="avatar small">
                          {user[0].toUpperCase()}
                        </span>{" "}
                        你
                      </>
                    ) : (
                      <>
                        <span className="assistant-icon">✳</span> Agent
                      </>
                    )}
                  </div>
                  <div className="message-content">
                    {message.role === "assistant" ? (
                      <MarkdownView
                        markdown={message.content}
                        className="chat-markdown"
                        stripFrontmatter={false}
                        emptyText="（暂无文本结论，请查看下方交付产物）"
                      />
                    ) : (
                      message.content
                    )}
                    {message.dispatch_state === "pending" && (
                      <div className="dispatch-status" role="status">
                        等待 Worker 接收
                      </div>
                    )}
                    {message.attachments?.length > 0 && (
                      <div className="attachment-list">
                        {message.attachments.map((file, index) => (
                          <span
                            className="file-chip"
                            key={`${file.file_id}-${index}`}
                          >
                            ▤ {file.filename} · {formatSize(file.size_bytes)}
                          </span>
                        ))}
                      </div>
                    )}
                    {(primaryArtifacts.length > 0 || supportingArtifacts.length > 0) &&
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
                    {message.role === "user" &&
                      executionId &&
                      linkedExecution && (
                        <ExecutionBar
                          execution={linkedExecution}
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
                          onInspect={() => {
                            setFocusedId(executionId);
                            setInspector(true);
                          }}
                        />
                      )}
                  </div>
                </article>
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
          <Inspector
            execution={
              focused && {
                ...focused,
                replayed:
                  focused.replayed || focused.execution_id === replayedId,
              }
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

function ExecutionBar({
  execution,
  controlPending,
  onControl,
  onConfirmWrite,
  onInspect,
}: {
  execution?: Execution;
  controlPending: boolean;
  onControl: (actionName: ExecutionControlAction) => void;
  onConfirmWrite?: (operationId: string, decision: "approve" | "reject") => void;
  onInspect: () => void;
}) {
  if (!execution) return null;
  const status = executionDisplay(execution);
  const dotClass =
    status.tone === "failed"
      ? "status-dot bad"
      : status.tone === "running"
        ? "status-dot running"
        : status.tone === "paused"
          ? "status-dot paused"
          : "status-dot good";
  return (
    <>
    <div className="execution-bar">
      <button onClick={onInspect}>
        <span className={dotClass} />
        <code>{execution.execution_id.slice(0, 16)}…</code>
        <span>{status.label}</span>
        <span className="bar-separator">·</span>
        <code>
          {execution.progress.used_model_steps}/
          {execution.progress.max_model_steps || "—"} steps
        </code>
        {execution.coordination_phase !== "none" && (
          <span className="execution-tag">
            {coordinationLabel(execution.coordination_phase)}
          </span>
        )}
        <span className="execution-tag">
          {completionScopeLabel(execution.completion_scope)}
        </span>
        {execution.superseded_by_execution_id && (
          <span className="execution-tag">
            SUPERSEDED → {execution.superseded_by_execution_id.slice(0, 12)}
          </span>
        )}
      </button>
      <ExecutionControls
        execution={execution}
        pending={controlPending}
        onControl={onControl}
      />
      <button className="inspect-link" onClick={onInspect}>
        查看检查台 ↗
      </button>
    </div>
    {execution.pending_confirmation && (
      <div className="confirm-banner" role="alert">
        <div className="confirm-banner-info">
          <b>待确认写操作：{execution.pending_confirmation.display_name}</b>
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
    </>
  );
}

function Inspector({
  execution,
  controlPending,
  onControl,
  onClose,
  onPreview,
}: {
  execution?: Execution;
  controlPending: boolean;
  onControl: (actionName: ExecutionControlAction) => void;
  onClose: () => void;
  onPreview: (artifact: Artifact) => void;
}) {
  return (
    <aside className="inspector">
      <div className="inspector-head">
        <div>
          <p className="eyebrow">EXECUTION TRACE</p>
          <h2>内核检查台</h2>
        </div>
        <button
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
          <small>选择一条会话消息查看生命周期、预算与核验证据。</small>
        </div>
      ) : (
        <div className="inspector-scroll">
          <section className="trace-card">
            <div className="card-heading">
              <span>01 / LIFECYCLE</span>
              <StateBadge execution={execution} />
            </div>
            <dl>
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
                  <dt>superseded_by_execution_id</dt>
                  <dd>{execution.superseded_by_execution_id}</dd>
                </>
              )}
              <dt>replayed</dt>
              <dd>{execution.replayed ? "是 · 幂等重放" : "否 · 新执行"}</dd>
            </dl>
          </section>
          <section className="trace-card">
            <div className="card-heading">
              <span>02 / MODEL BUDGET</span>
              <span className="budget-value">
                {execution.progress.used_model_steps} <i>/</i>{" "}
                {execution.progress.max_model_steps || "—"}
              </span>
            </div>
            <div className="budget-track">
              <i
                style={{
                  width: `${Math.min(100, execution.progress.max_model_steps ? (execution.progress.used_model_steps / execution.progress.max_model_steps) * 100 : 0)}%`,
                }}
              />
            </div>
            <small>MAX_MODEL_STEPS · Worker 模型调用预算</small>
          </section>
          <section className="trace-card">
            <div className="card-heading">
              <span>03 / INPUTS & ARTIFACTS</span>
            </div>
            <ExecutionControls
              execution={execution}
              pending={controlPending}
              onControl={onControl}
            />
            {execution.verification?.inputs?.map((file) => (
              <Resource
                key={file.sha256}
                title={file.filename}
                subtitle={`INPUT · ${formatSize(file.size_bytes)}`}
                digest={file.sha256}
                href="#"
              />
            ))}
            {execution.artifacts.map((artifact) => (
              <Resource
                key={artifact.sha256}
                title={artifact.filename}
                subtitle={`${artifactLabel(artifact)} · ${formatSize(artifact.size_bytes)}`}
                digest={artifact.sha256}
                href={downloadUrl(execution.execution_id, artifact.artifact_id)}
                onPreview={() => onPreview(artifact)}
              />
            ))}
            {!execution.artifacts.length &&
              !execution.verification?.inputs?.length && (
                <p className="empty-inline">暂无文件输入或交付产物</p>
              )}
          </section>
          <section className="trace-card">
            <div className="card-heading">
              <span>04 / VERIFICATION GATE</span>
              {execution.verification?.rule_version && (
                <code>{execution.verification.rule_version}</code>
              )}
            </div>
            {execution.verification?.checks.map((check, index) => (
              <div className="check-row" key={`${check.name}-${index}`}>
                <span
                  className={
                    check.passed ? "check-mark pass" : "check-mark fail"
                  }
                >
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

function ExecutionControls({
  execution,
  pending,
  onControl,
}: {
  execution: Execution;
  pending: boolean;
  onControl: (actionName: ExecutionControlAction) => void;
}) {
  const actions = executionControlActions(execution);
  if (!actions.length) return null;
  const labels: Record<ExecutionControlAction, string> = {
    pause: "暂停",
    resume: "继续",
    cancel: "取消",
  };
  return (
    <div className="execution-controls" aria-label="执行控制">
      {actions.map((actionName) => (
        <button
          key={actionName}
          type="button"
          disabled={pending}
          onClick={() => onControl(actionName)}
        >
          {pending ? "处理中" : labels[actionName]}
        </button>
      ))}
    </div>
  );
}

function coordinationLabel(phase: Execution["coordination_phase"]): string {
  const labels = {
    none: "",
    pending_intent: "COORDINATING",
    waiting_handover: "WAITING HANDOVER",
    executing: "EXECUTING",
    completed_control: "CONTROL",
  };
  return labels[phase];
}

function completionScopeLabel(scope: Execution["completion_scope"]): string {
  const labels = {
    goal_delivery: "GOAL DELIVERY",
    stage_delivery: "STAGE DELIVERY",
    control_action: "CONTROL",
  };
  return labels[scope];
}

function artifactLabel(artifact: Artifact): string {
  const kind = artifact.artifact_kind === "stage" ? "STAGE" : "FINAL";
  return `${kind} · ${artifact.is_verified ? "VERIFIED" : "UNVERIFIED"}`;
}

function Resource({
  title,
  subtitle,
  digest,
  href,
  onPreview,
}: {
  title: string;
  subtitle: string;
  digest: string;
  href: string;
  onPreview?: () => void;
}) {
  return (
    <div className="resource">
      <span className="resource-glyph">▤</span>
      <div>
        <b>{title}</b>
        <small>{subtitle}</small>
        <code>SHA256 · {digest.slice(0, 24)}…</code>
      </div>
      {href !== "#" && (
        <div className="resource-actions">
          {onPreview && (
            <button
              type="button"
              onClick={onPreview}
              aria-label={`预览${title}`}
              title="在线预览"
            >
              预览
            </button>
          )}
          <a href={href} aria-label={`下载${title}`} title="下载文件">
            ↓
          </a>
        </div>
      )}
    </div>
  );
}
function StateBadge({ execution }: { execution: Execution }) {
  const status = executionDisplay(execution);
  return (
    <span className={`state-badge ${status.tone}`}>
      <i />
      {status.badge}
    </span>
  );
}
function formatValue(value: unknown) {
  return typeof value === "string"
    ? value
    : value == null
      ? "—"
      : JSON.stringify(value);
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
