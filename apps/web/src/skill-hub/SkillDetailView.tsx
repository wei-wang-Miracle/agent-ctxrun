/** Skill 详情页：文档渲染、包内文件树预览、版本治理、可见性与群组/个人授权。 */
import { useCallback, useEffect, useMemo, useState, type FormEvent } from "react";
import { api } from "../api/client";
import {
  CategoryCombobox,
  PRESET_CAPABILITY_CATEGORIES,
} from "../components/CategoryCombobox";
import { MarkdownView } from "./MarkdownView";
import { VersionFileTree } from "./VersionFileTree";
import {
  VISIBILITY_LABELS,
  formatBytes,
  formatSkillVersionLabel,
  skillDownloadUrl,
  type ArchiveFilesResponse,
  type GroupItem,
  type SkillCategoryItem,
  type SkillDetail,
  type SkillVisibility,
} from "./types";

type DetailTab = "docs" | "files" | "manage";

export function SkillDetailView({
  skillId,
  categories,
  onBack,
  onChanged,
  onDeleted,
}: {
  skillId: string;
  categories: SkillCategoryItem[];
  onBack: () => void;
  onChanged: () => void;
  onDeleted: () => void;
}) {
  const [detail, setDetail] = useState<SkillDetail | null>(null);
  const [activeVersion, setActiveVersion] = useState("");
  const [tab, setTab] = useState<DetailTab>("docs");
  const [treeData, setTreeData] = useState<ArchiveFilesResponse | null>(null);
  const [treeLoading, setTreeLoading] = useState(false);
  const [grants, setGrants] = useState<string[]>([]);
  const [myGroups, setMyGroups] = useState<GroupItem[]>([]);
  const [granteeInput, setGranteeInput] = useState("");
  const [selectedGroupId, setSelectedGroupId] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const loadDetail = useCallback(async () => {
    const data = await api<SkillDetail>(`/skills/${encodeURIComponent(skillId)}`);
    setDetail(data);
    setActiveVersion((prev) => {
      if (prev && data.versions.some((v) => v.version === prev)) return prev;
      return data.public_latest_version || data.latest_version || data.versions[0]?.version || "";
    });
    return data;
  }, [skillId]);

  useEffect(() => {
    let active = true;
    setError("");
    setDetail(null);
    loadDetail()
      .then(() => {
        if (!active) return;
        // 静默累计浏览计数，不阻塞页面主渲染
        void api(`/skills/${encodeURIComponent(skillId)}/view`, { method: "POST" }).catch(() => {});
      })
      .catch((reason) => {
        if (active) setError(reason instanceof Error ? reason.message : "加载技能详情失败");
      });
    return () => {
      active = false;
    };
  }, [skillId, loadDetail]);

  const currentVer = useMemo(
    () => detail?.versions.find((v) => v.version === activeVersion) ?? detail?.versions[0],
    [detail, activeVersion],
  );

  // 加载包内文件树或单文件源码
  const loadFiles = useCallback(
    async (ver: string, filePath?: string) => {
      if (!ver) return;
      setTreeLoading(true);
      try {
        const query = filePath ? `?path=${encodeURIComponent(filePath)}` : "";
        const res = await api<ArchiveFilesResponse>(
          `/skills/${encodeURIComponent(skillId)}/versions/${encodeURIComponent(ver)}/files${query}`,
        );
        setTreeData(res);
      } catch (reason) {
        setError(reason instanceof Error ? reason.message : "无法读取压缩包文件树");
      } finally {
        setTreeLoading(false);
      }
    },
    [skillId],
  );

  useEffect(() => {
    if (tab === "files" && currentVer?.downloadable) {
      void loadFiles(currentVer.version);
    }
  }, [tab, currentVer?.version, currentVer?.downloadable, loadFiles]);

  // 作者打开「版本与权限」Tab 时读取直授名单与可共享群组
  useEffect(() => {
    if (!detail?.manageable) return;
    void api<string[]>(`/skills/${encodeURIComponent(skillId)}/grants`)
      .then(setGrants)
      .catch(() => {});
    void api<GroupItem[]>("/groups/my")
      .then((list) => {
        setMyGroups(list);
        if (list.length && !selectedGroupId) setSelectedGroupId(list[0].group_id);
      })
      .catch(() => {});
  }, [detail?.manageable, detail?.visibility, skillId, selectedGroupId]);

  async function toggleInteract(actionType: "like" | "star") {
    if (!detail || busy) return;
    setBusy(true);
    setError("");
    try {
      const res = await api<{
        is_liked: boolean;
        is_starred: boolean;
        like_count: number;
        star_count: number;
        hot_score: number;
      }>(`/skills/${encodeURIComponent(skillId)}/interact`, {
        method: "POST",
        body: JSON.stringify({ action_type: actionType }),
      });
      setDetail({ ...detail, ...res });
      onChanged();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "操作失败");
    } finally {
      setBusy(false);
    }
  }

  async function handleDownload() {
    if (!detail || !currentVer) return;
    setError("");
    const url = skillDownloadUrl(detail.skill_id, currentVer.version);
    const link = document.createElement("a");
    link.href = url;
    link.download = `${detail.name}-${currentVer.version}.zip`;
    document.body.appendChild(link);
    link.click();
    link.remove();
    // 稍后刷新下载统计
    setTimeout(() => {
      void loadDetail();
      onChanged();
    }, 600);
  }

  async function updateMetadata(patch: Record<string, unknown>, tip: string) {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await api(`/skills/${encodeURIComponent(skillId)}`, {
        method: "PATCH",
        body: JSON.stringify(patch),
      });
      await loadDetail();
      onChanged();
      setNotice(tip);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "更新失败");
    } finally {
      setBusy(false);
    }
  }

  async function toggleAvailability(ver: string, nextAvailable: boolean) {
    setBusy(true);
    setError("");
    try {
      await api(`/skills/${encodeURIComponent(skillId)}/versions/${encodeURIComponent(ver)}`, {
        method: "PATCH",
        body: JSON.stringify({ is_available: nextAvailable }),
      });
      await loadDetail();
      onChanged();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "切换状态失败");
    } finally {
      setBusy(false);
    }
  }

  async function deleteVersion(ver: string) {
    const label = ver === "all" ? "整个技能及全部历史版本" : `版本 ${ver}`;
    if (!window.confirm(`确认删除「${label}」吗？该操作不可撤销。`)) return;
    setBusy(true);
    setError("");
    try {
      const res = await api<{ deleted: string; remaining_versions: number }>(
        `/skills/${encodeURIComponent(skillId)}/versions/${encodeURIComponent(ver)}`,
        { method: "DELETE" },
      );
      onChanged();
      if (res.deleted === "all" || res.remaining_versions === 0) {
        onDeleted();
        return;
      }
      await loadDetail();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "删除失败");
    } finally {
      setBusy(false);
    }
  }

  async function grantUser(event: FormEvent) {
    event.preventDefault();
    const target = granteeInput.trim();
    if (!target) return;
    setBusy(true);
    setError("");
    try {
      await api(`/skills/${encodeURIComponent(skillId)}/grants/${encodeURIComponent(target)}`, {
        method: "PUT",
      });
      setGranteeInput("");
      setGrants(await api<string[]>(`/skills/${encodeURIComponent(skillId)}/grants`));
      setNotice(`已授予账号 ${target} 下载权限`);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "授权失败");
    } finally {
      setBusy(false);
    }
  }

  async function revokeUser(userId: string) {
    setBusy(true);
    setError("");
    try {
      await api(`/skills/${encodeURIComponent(skillId)}/grants/${encodeURIComponent(userId)}`, {
        method: "DELETE",
      });
      setGrants(await api<string[]>(`/skills/${encodeURIComponent(skillId)}/grants`));
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "撤销失败");
    } finally {
      setBusy(false);
    }
  }

  async function shareToGroup() {
    if (!selectedGroupId) return;
    setBusy(true);
    setError("");
    try {
      const res = await api<{ status: string }>(
        `/groups/${encodeURIComponent(selectedGroupId)}/grants`,
        {
          method: "POST",
          body: JSON.stringify({ skill_id: skillId }),
        },
      );
      setNotice(
        res.status === "approved"
          ? "已生效：该群组成员现可下载此技能"
          : "已提交共享申请，等待目标群主审批后生效",
      );
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "群组授权失败");
    } finally {
      setBusy(false);
    }
  }

  if (!detail && !error) {
    return (
      <section className="hub-panel">
        <p role="status" className="muted">正在加载技能详情...</p>
      </section>
    );
  }

  if (!detail) {
    return (
      <section className="hub-panel">
        <button type="button" className="btn-ghost" onClick={onBack}>
          ← 返回技能目录
        </button>
        {error && <p role="alert" className="hub-error">{error}</p>}
      </section>
    );
  }

  return (
    <section className="hub-detail" aria-label="技能详情">
      <div className="detail-top-nav">
        <button type="button" className="btn-ghost" onClick={onBack}>
          ← 返回技能目录
        </button>
        <div className="detail-version-picker">
          <span>当前查看版本</span>
          <select
            aria-label="选择版本"
            value={currentVer?.version ?? ""}
            onChange={(e) => setActiveVersion(e.target.value)}
          >
            {detail.versions.map((ver) => (
              <option key={ver.version} value={ver.version}>
                {formatSkillVersionLabel(ver.version)} {!ver.is_available ? "(已下线)" : ""}
              </option>
            ))}
          </select>
        </div>
      </div>

      <header className="detail-hero">
        <div className="detail-hero-main">
          <div className="badge-row">
            <span className={`vis-badge ${detail.visibility}`}>{VISIBILITY_LABELS[detail.visibility]}</span>
            <span className="cat-badge">{detail.category_name}</span>
            {detail.is_official && <span className="official-badge">官方</span>}
            {detail.access_source === "group" && <span className="group-badge">群组授权</span>}
          </div>
          <h1>{detail.display_name}</h1>
          <p className="detail-slug">
            <code>{detail.name}</code> · 作者：<strong>{detail.owner_user_id}</strong> · 热度分 {detail.hot_score}
          </p>
          <p className="detail-summary">{detail.short_desc}</p>
          {detail.tags.length > 0 && (
            <div className="tag-row">
              {detail.tags.map((tag) => (
                <span key={tag} className="tag-pill">
                  #{tag}
                </span>
              ))}
            </div>
          )}
        </div>

        <div className="detail-hero-actions">
          <div className="stat-strip">
            <span>👁 {detail.view_count} 浏览</span>
            <span>⬇ {detail.install_count} 下载</span>
            <span>👍 {detail.like_count} 点赞</span>
            <span>★ {detail.star_count} 收藏</span>
          </div>
          <div className="action-buttons">
            <button
              type="button"
              className={`btn-toggle ${detail.is_liked ? "active" : ""}`}
              disabled={busy}
              onClick={() => void toggleInteract("like")}
            >
              {detail.is_liked ? "已点赞" : "点赞"} ({detail.like_count})
            </button>
            <button
              type="button"
              className={`btn-toggle ${detail.is_starred ? "active" : ""}`}
              disabled={busy}
              onClick={() => void toggleInteract("star")}
            >
              {detail.is_starred ? "已收藏 ★" : "收藏 ☆"} ({detail.star_count})
            </button>
            {currentVer?.downloadable ? (
              <button type="button" className="btn-primary" onClick={() => void handleDownload()}>
                下载 ZIP（{formatBytes(currentVer.size_bytes)}）
              </button>
            ) : (
              <span className="denied-hint">
                {currentVer?.is_available === false ? "当前版本已下线" : "需作者或所属群组授权后下载"}
              </span>
            )}
          </div>
          {currentVer && (
            <code className="sha-line">SHA-256 {currentVer.sha256}</code>
          )}
        </div>
      </header>

      {error && <p role="alert" className="hub-error">{error}</p>}
      {notice && <p role="status" className="hub-notice">{notice}</p>}

      <div className="detail-tabs" role="tablist">
        <button
          type="button"
          className={tab === "docs" ? "active" : ""}
          onClick={() => setTab("docs")}
        >
          文档说明
        </button>
        <button
          type="button"
          className={tab === "files" ? "active" : ""}
          onClick={() => setTab("files")}
        >
          包内文件 ({currentVer?.file_count ?? 0})
        </button>
        <button
          type="button"
          className={tab === "manage" ? "active" : ""}
          onClick={() => setTab("manage")}
        >
          版本与权限 ({detail.versions.length})
        </button>
      </div>

      {tab === "docs" && (
        <div className="detail-card">
          {!detail.can_download ? (
            <p className="muted">当前为受保护技能，您尚未获得访问授权，仅可浏览基础信息。</p>
          ) : (
            <>
              {currentVer?.changelog && (
                <div className="changelog-box">
                  <strong>{formatSkillVersionLabel(currentVer.version)} 更新说明</strong>
                  <p>{currentVer.changelog}</p>
                </div>
              )}
              <MarkdownView
                markdown={currentVer?.readme_markdown || currentVer?.skill_markdown || ""}
              />
              {currentVer?.readme_markdown && currentVer.skill_markdown && (
                <details className="skill-md-fold">
                  <summary>查看原始 SKILL.md 指令定义</summary>
                  <MarkdownView markdown={currentVer.skill_markdown} />
                </details>
              )}
            </>
          )}
        </div>
      )}

      {tab === "files" && (
        <div className="detail-card files-explorer">
          {!currentVer?.downloadable ? (
            <p className="muted">
              {currentVer?.is_available === false ? "该版本已下线，暂不支持在线预览源码。" : "需要授权后才可在线查看包内文件。"}
            </p>
          ) : (
            <div className="files-split">
              <aside className="files-sidebar">
                <p className="files-sidebar-title">归档目录</p>
                {treeLoading && !treeData ? (
                  <p className="muted">解析目录中...</p>
                ) : (
                  <VersionFileTree
                    files={treeData?.files ?? []}
                    selectedPath={treeData?.selected_path ?? null}
                    onSelect={(path) => currentVer && void loadFiles(currentVer.version, path)}
                  />
                )}
              </aside>
              <div className="files-viewer">
                <div className="files-viewer-head">
                  <code>{treeData?.selected_path || "请选择左侧文件"}</code>
                  {treeData?.truncated && <span className="muted">（仅展示前 256 KiB）</span>}
                </div>
                {treeData?.content != null ? (
                  <pre className="files-code">
                    <code>{treeData.content}</code>
                  </pre>
                ) : (
                  <p className="muted">
                    {treeData?.selected_path
                      ? "二进制或非文本文件暂不支持直接预览，请下载 ZIP 查看。"
                      : "点击左侧任意文件即可在线阅读源码与配置。"}
                  </p>
                )}
              </div>
            </div>
          )}
        </div>
      )}

      {tab === "manage" && (
        <div className="detail-manage-grid">
          <div className="detail-card">
            <h3>版本历史</h3>
            <ul className="version-table">
              {detail.versions.map((ver) => (
                <li key={ver.version}>
                  <div>
                    <strong>{formatSkillVersionLabel(ver.version)}</strong>
                    <span className={`ver-state ${ver.is_available ? "on" : "off"}`}>
                      {ver.is_available ? "可用" : "已下线"}
                    </span>
                    <small>{formatBytes(ver.size_bytes)} · {ver.file_count} 文件</small>
                    {ver.changelog && <p className="ver-changelog">{ver.changelog}</p>}
                  </div>
                  <div className="ver-actions">
                    {ver.downloadable && (
                      <a href={skillDownloadUrl(detail.skill_id, ver.version)} download>
                        下载
                      </a>
                    )}
                    {detail.manageable && (
                      <>
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() => void toggleAvailability(ver.version, !ver.is_available)}
                        >
                          {ver.is_available ? "下线" : "上线"}
                        </button>
                        <button
                          type="button"
                          className="btn-danger-text"
                          disabled={busy}
                          onClick={() => void deleteVersion(ver.version)}
                        >
                          删除
                        </button>
                      </>
                    )}
                  </div>
                </li>
              ))}
            </ul>
          </div>

          {detail.manageable && (
            <div className="detail-card">
              <h3>可见性与授权管理</h3>
              <div className="manage-block">
                <label>
                  <span>可见性级别</span>
                  <select
                    aria-label="修改可见性"
                    disabled={busy}
                    value={detail.visibility}
                    onChange={(e) => {
                      const nextVis = e.target.value as SkillVisibility;
                      if (
                        nextVis === "public" &&
                        !window.confirm("设为公开后，平台内所有登录用户都可查看和下载，继续吗？")
                      ) {
                        return;
                      }
                      void updateMetadata({ visibility: nextVis }, `可见性已调整为「${VISIBILITY_LABELS[nextVis]}」`);
                    }}
                  >
                    {Object.entries(VISIBILITY_LABELS).map(([val, label]) => (
                      <option key={val} value={val}>
                        {label}
                      </option>
                    ))}
                  </select>
                </label>

                <label>
                  <span>分类调整（可选或输入自定义分类）</span>
                  <CategoryCombobox
                    commitOnBlur={false}
                    disabled={busy}
                    value={detail.category_id}
                    categories={categories}
                    presets={PRESET_CAPABILITY_CATEGORIES}
                    ariaLabel="修改分类"
                    placeholder="选择或输入新分类后回车"
                    onChange={(nextCat) => {
                      if (nextCat && nextCat !== detail.category_id) {
                        void updateMetadata({ category_id: nextCat }, "分类已更新");
                      }
                    }}
                  />
                </label>
              </div>

              {detail.visibility === "protected" && (
                <>
                  <div className="manage-block">
                    <h4>个人账号直授</h4>
                    <form className="inline-form" onSubmit={(e) => void grantUser(e)}>
                      <input
                        placeholder="输入对方用户账号（如 bob）"
                        value={granteeInput}
                        onChange={(e) => setGranteeInput(e.target.value)}
                      />
                      <button type="submit" className="btn-primary" disabled={busy}>
                        授予
                      </button>
                    </form>
                    <ul className="chip-list">
                      {grants.length === 0 ? (
                        <li className="muted">暂无个人授权记录</li>
                      ) : (
                        grants.map((u) => (
                          <li key={u} className="grant-chip">
                            <span>{u}</span>
                            <button type="button" disabled={busy} onClick={() => void revokeUser(u)}>
                              ×
                            </button>
                          </li>
                        ))
                      )}
                    </ul>
                  </div>

                  <div className="manage-block">
                    <h4>授权给我的群组</h4>
                    {myGroups.length === 0 ? (
                      <p className="muted">您尚未加入任何群组，可前往「群组协作」创建。</p>
                    ) : (
                      <div className="inline-form">
                        <select
                          aria-label="选择目标群组"
                          value={selectedGroupId}
                          onChange={(e) => setSelectedGroupId(e.target.value)}
                        >
                          {myGroups.map((grp) => (
                            <option key={grp.group_id} value={grp.group_id}>
                              {grp.name} ({grp.viewer_role === "owner" ? "群主" : "成员"})
                            </option>
                          ))}
                        </select>
                        <button
                          type="button"
                          className="btn-primary"
                          disabled={busy || !selectedGroupId}
                          onClick={() => void shareToGroup()}
                        >
                          共享到群组
                        </button>
                      </div>
                    )}
                  </div>
                </>
              )}

              <div className="manage-danger">
                <button
                  type="button"
                  className="btn-danger"
                  disabled={busy}
                  onClick={() => void deleteVersion("all")}
                >
                  删除整个技能（不可恢复）
                </button>
              </div>
            </div>
          )}
        </div>
      )}
    </section>
  );
}
