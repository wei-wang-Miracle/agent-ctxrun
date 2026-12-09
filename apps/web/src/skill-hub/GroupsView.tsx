/** 群组协作视图：我的群组、发现群组、成员审批、群内已授权技能目录及技能共享。 */
import { useCallback, useEffect, useState, type FormEvent } from "react";
import { api } from "../api/client";
import {
  VISIBILITY_LABELS,
  formatSkillVersionLabel,
  type GrantableSkillItem,
  type GroupGrantItem,
  type GroupItem,
  type GroupJoinRequestItem,
  type GroupMemberItem,
} from "./types";

export function GroupsView({ onOpenSkill }: { onOpenSkill: (skillId: string) => void }) {
  const [subTab, setSubTab] = useState<"my" | "discover">("my");
  const [myGroups, setMyGroups] = useState<GroupItem[]>([]);
  const [discoverGroups, setDiscoverGroups] = useState<GroupItem[]>([]);
  const [selectedGroup, setSelectedGroup] = useState<GroupItem | null>(null);
  const [members, setMembers] = useState<GroupMemberItem[]>([]);
  const [joinRequests, setJoinRequests] = useState<GroupJoinRequestItem[]>([]);
  const [groupGrants, setGroupGrants] = useState<GroupGrantItem[]>([]);
  const [grantableSkills, setGrantableSkills] = useState<GrantableSkillItem[]>([]);

  const [newName, setNewName] = useState("");
  const [newDesc, setNewDesc] = useState("");
  const [newVisibility, setNewVisibility] = useState<"listed" | "private">("listed");
  const [inviteUser, setInviteUser] = useState("");
  const [shareSkillId, setShareSkillId] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const refreshLists = useCallback(async () => {
    const [mine, disc] = await Promise.all([
      api<GroupItem[]>("/groups/my"),
      api<GroupItem[]>("/groups/discover"),
    ]);
    setMyGroups(mine);
    setDiscoverGroups(disc);
  }, []);

  const loadGroupDetail = useCallback(async (groupId: string) => {
    const group = await api<GroupItem>(`/groups/${encodeURIComponent(groupId)}`);
    setSelectedGroup(group);

    if (group.viewer_role) {
      const [mList, gList, grantable] = await Promise.all([
        api<GroupMemberItem[]>(`/groups/${encodeURIComponent(groupId)}/members`),
        api<GroupGrantItem[]>(`/groups/${encodeURIComponent(groupId)}/grants`),
        api<GrantableSkillItem[]>(`/groups/grantable-skills?group_id=${encodeURIComponent(groupId)}`),
      ]);
      setMembers(mList);
      setGroupGrants(gList);
      setGrantableSkills(grantable);
      if (grantable.length && !shareSkillId) setShareSkillId(grantable[0].skill_id);
      if (group.viewer_role === "owner") {
        const reqs = await api<GroupJoinRequestItem[]>(
          `/groups/${encodeURIComponent(groupId)}/join-requests?status=pending`,
        );
        setJoinRequests(reqs);
      } else {
        setJoinRequests([]);
      }
    } else {
      setMembers([]);
      setJoinRequests([]);
      setGroupGrants([]);
      setGrantableSkills([]);
    }
  }, [shareSkillId]);

  useEffect(() => {
    void refreshLists().catch((reason) =>
      setError(reason instanceof Error ? reason.message : "加载群组列表失败"),
    );
  }, [refreshLists]);

  async function handleCreateGroup(event: FormEvent) {
    event.preventDefault();
    if (!newName.trim()) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const created = await api<GroupItem>("/groups", {
        method: "POST",
        body: JSON.stringify({
          name: newName.trim(),
          description: newDesc.trim(),
          visibility: newVisibility,
        }),
      });
      setNewName("");
      setNewDesc("");
      await refreshLists();
      await loadGroupDetail(created.group_id);
      setNotice(`已创建群组「${created.name}」`);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "创建群组失败");
    } finally {
      setBusy(false);
    }
  }

  async function requestJoin(groupId: string) {
    setBusy(true);
    setError("");
    try {
      await api(`/groups/${encodeURIComponent(groupId)}/join-requests`, {
        method: "POST",
        body: JSON.stringify({ message: "申请加入共享群组" }),
      });
      await refreshLists();
      if (selectedGroup?.group_id === groupId) await loadGroupDetail(groupId);
      setNotice("入群申请已提交，请等待群主审批");
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "提交入群申请失败");
    } finally {
      setBusy(false);
    }
  }

  async function decideJoin(requestId: string, status: "approved" | "rejected") {
    if (!selectedGroup) return;
    setBusy(true);
    setError("");
    try {
      await api(
        `/groups/${encodeURIComponent(selectedGroup.group_id)}/join-requests/${encodeURIComponent(requestId)}/decision`,
        { method: "POST", body: JSON.stringify({ status }) },
      );
      await loadGroupDetail(selectedGroup.group_id);
      await refreshLists();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "审批失败");
    } finally {
      setBusy(false);
    }
  }

  async function handleInviteMember(event: FormEvent) {
    event.preventDefault();
    if (!selectedGroup || !inviteUser.trim()) return;
    setBusy(true);
    setError("");
    try {
      await api(`/groups/${encodeURIComponent(selectedGroup.group_id)}/members`, {
        method: "PUT",
        body: JSON.stringify({ user_id: inviteUser.trim(), role: "member" }),
      });
      setInviteUser("");
      await loadGroupDetail(selectedGroup.group_id);
      await refreshLists();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "添加成员失败");
    } finally {
      setBusy(false);
    }
  }

  async function handleRemoveMember(userId: string) {
    if (!selectedGroup) return;
    setBusy(true);
    setError("");
    try {
      await api(
        `/groups/${encodeURIComponent(selectedGroup.group_id)}/members/${encodeURIComponent(userId)}`,
        { method: "DELETE" },
      );
      await loadGroupDetail(selectedGroup.group_id);
      await refreshLists();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "移除成员失败");
    } finally {
      setBusy(false);
    }
  }

  async function handleGrantSkill(event: FormEvent) {
    event.preventDefault();
    if (!selectedGroup || !shareSkillId) return;
    setBusy(true);
    setError("");
    try {
      await api(`/groups/${encodeURIComponent(selectedGroup.group_id)}/grants`, {
        method: "POST",
        body: JSON.stringify({ skill_id: shareSkillId }),
      });
      await loadGroupDetail(selectedGroup.group_id);
      await refreshLists();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "授权技能失败");
    } finally {
      setBusy(false);
    }
  }

  async function handleRevokeSkill(skillId: string) {
    if (!selectedGroup) return;
    setBusy(true);
    setError("");
    try {
      await api(
        `/groups/${encodeURIComponent(selectedGroup.group_id)}/grants/${encodeURIComponent(skillId)}`,
        { method: "DELETE" },
      );
      await loadGroupDetail(selectedGroup.group_id);
      await refreshLists();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "撤销授权失败");
    } finally {
      setBusy(false);
    }
  }

  async function handleDeleteGroup() {
    if (!selectedGroup) return;
    if (!window.confirm(`确定解散群组「${selectedGroup.name}」吗？组内全部共享授权将被解除。`)) return;
    setBusy(true);
    setError("");
    try {
      await api(`/groups/${encodeURIComponent(selectedGroup.group_id)}`, { method: "DELETE" });
      setSelectedGroup(null);
      await refreshLists();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "解散群组失败");
    } finally {
      setBusy(false);
    }
  }

  if (selectedGroup) {
    const isOwner = selectedGroup.viewer_role === "owner";
    return (
      <section className="groups-detail">
        <div className="detail-top-nav">
          <button type="button" className="btn-ghost" onClick={() => setSelectedGroup(null)}>
            ← 返回群组列表
          </button>
          {isOwner && (
            <button type="button" className="btn-danger-text" disabled={busy} onClick={() => void handleDeleteGroup()}>
              解散群组
            </button>
          )}
        </div>

        <header className="detail-card">
          <div className="badge-row">
            <span className="cat-badge">
              {selectedGroup.visibility === "listed" ? "公开可发现" : "私有群组"}
            </span>
            {selectedGroup.viewer_role && (
              <span className="group-badge">
                {selectedGroup.viewer_role === "owner" ? "我是群主" : "我是成员"}
              </span>
            )}
          </div>
          <h2>{selectedGroup.name}</h2>
          <p className="muted">{selectedGroup.description || "暂无群组描述"}</p>
          <p className="detail-slug">
            群主：{selectedGroup.owner_user_id} · {selectedGroup.member_count} 位成员 · {selectedGroup.skill_count} 个已共享技能
          </p>
          {!selectedGroup.viewer_role && (
            <div className="join-cta">
              {selectedGroup.join_request_status === "pending" ? (
                <span className="muted">入群申请审核中...</span>
              ) : (
                <button
                  type="button"
                  className="btn-primary"
                  disabled={busy}
                  onClick={() => void requestJoin(selectedGroup.group_id)}
                >
                  申请加入群组
                </button>
              )}
            </div>
          )}
        </header>

        {error && <p role="alert" className="hub-error">{error}</p>}
        {notice && <p role="status" className="hub-notice">{notice}</p>}

        {selectedGroup.viewer_role && (
          <div className="detail-manage-grid">
            <div className="detail-card">
              <h3>群内已授权技能 ({groupGrants.length})</h3>
              {grantableSkills.length > 0 && (
                <form className="inline-form" onSubmit={(e) => void handleGrantSkill(e)}>
                  <select
                    aria-label="选择可共享技能"
                    value={shareSkillId}
                    onChange={(e) => setShareSkillId(e.target.value)}
                  >
                    {grantableSkills.map((sk) => (
                      <option key={sk.skill_id} value={sk.skill_id}>
                        {sk.display_name} ({VISIBILITY_LABELS[sk.visibility]})
                      </option>
                    ))}
                  </select>
                  <button type="submit" className="btn-primary" disabled={busy}>
                    共享给本群
                  </button>
                </form>
              )}
              {groupGrants.length === 0 ? (
                <p className="muted">群内暂未授权任何技能</p>
              ) : (
                <ul className="version-table">
                  {groupGrants.map((item) => (
                    <li key={item.skill_id}>
                      <div>
                        <button
                          type="button"
                          className="link-title"
                          onClick={() => onOpenSkill(item.skill_id)}
                        >
                          {item.display_name}
                        </button>
                        <small>
                          作者 {item.owner_user_id} · {formatSkillVersionLabel(item.latest_version)}
                        </small>
                      </div>
                      {isOwner && (
                        <button
                          type="button"
                          className="btn-danger-text"
                          disabled={busy}
                          onClick={() => void handleRevokeSkill(item.skill_id)}
                        >
                          移除共享
                        </button>
                      )}
                    </li>
                  ))}
                </ul>
              )}
            </div>

            <div className="detail-card">
              <h3>群成员管理 ({members.length})</h3>
              {isOwner && (
                <form className="inline-form" onSubmit={(e) => void handleInviteMember(e)}>
                  <input
                    placeholder="直接添加成员账号（如 bob）"
                    value={inviteUser}
                    onChange={(e) => setInviteUser(e.target.value)}
                  />
                  <button type="submit" className="btn-primary" disabled={busy}>
                    添加成员
                  </button>
                </form>
              )}
              <ul className="version-table">
                {members.map((m) => (
                  <li key={m.user_id}>
                    <div>
                      <strong>{m.user_id}</strong>
                      <span className="cat-badge">{m.role === "owner" ? "群主" : "成员"}</span>
                    </div>
                    {isOwner && m.user_id !== selectedGroup.owner_user_id && (
                      <button
                        type="button"
                        className="btn-danger-text"
                        disabled={busy}
                        onClick={() => void handleRemoveMember(m.user_id)}
                      >
                        移出
                      </button>
                    )}
                  </li>
                ))}
              </ul>

              {isOwner && joinRequests.length > 0 && (
                <div className="manage-block">
                  <h4>待审批入群申请 ({joinRequests.length})</h4>
                  <ul className="version-table">
                    {joinRequests.map((req) => (
                      <li key={req.request_id}>
                        <div>
                          <strong>{req.user_id}</strong>
                          <small>{req.message || "请求加入"}</small>
                        </div>
                        <div className="ver-actions">
                          <button
                            type="button"
                            className="btn-primary"
                            disabled={busy}
                            onClick={() => void decideJoin(req.request_id, "approved")}
                          >
                            同意
                          </button>
                          <button
                            type="button"
                            disabled={busy}
                            onClick={() => void decideJoin(req.request_id, "rejected")}
                          >
                            拒绝
                          </button>
                        </div>
                      </li>
                    ))}
                  </ul>
                </div>
              )}
            </div>
          </div>
        )}
      </section>
    );
  }

  const shownGroups = subTab === "my" ? myGroups : discoverGroups;
  return (
    <section className="groups-workspace">
      <div className="detail-card">
        <h3>创建协作群组</h3>
        <form className="group-create-row" onSubmit={(e) => void handleCreateGroup(e)}>
          <input
            placeholder="群组名称（如：数据研发小组）"
            value={newName}
            onChange={(e) => setNewName(e.target.value)}
            required
          />
          <input
            placeholder="简介说明（可选）"
            value={newDesc}
            onChange={(e) => setNewDesc(e.target.value)}
          />
          <select
            aria-label="群组可见性"
            value={newVisibility}
            onChange={(e) => setNewVisibility(e.target.value as "listed" | "private")}
          >
            <option value="listed">公开可发现</option>
            <option value="private">私有（仅邀请）</option>
          </select>
          <button type="submit" className="btn-primary" disabled={busy}>
            创建群组
          </button>
        </form>
      </div>

      {error && <p role="alert" className="hub-error">{error}</p>}
      {notice && <p role="status" className="hub-notice">{notice}</p>}

      <div className="hub-subtabs">
        <button
          type="button"
          className={subTab === "my" ? "active" : ""}
          onClick={() => setSubTab("my")}
        >
          我的群组 ({myGroups.length})
        </button>
        <button
          type="button"
          className={subTab === "discover" ? "active" : ""}
          onClick={() => setSubTab("discover")}
        >
          发现公开群组 ({discoverGroups.length})
        </button>
      </div>

      {shownGroups.length === 0 ? (
        <div className="hub-empty">
          <p className="muted">{subTab === "my" ? "暂未加入任何群组" : "暂无公开群组"}</p>
        </div>
      ) : (
        <div className="hub-grid">
          {shownGroups.map((grp) => (
            <button
              key={grp.group_id}
              type="button"
              className="skill-card"
              onClick={() => void loadGroupDetail(grp.group_id)}
            >
              <div className="skill-card-head">
                <strong>{grp.name}</strong>
                <span className="cat-badge">
                  {grp.viewer_role ? (grp.viewer_role === "owner" ? "群主" : "成员") : "公开"}
                </span>
              </div>
              <p className="skill-card-desc">{grp.description || "协作共享团队受保护技能"}</p>
              <div className="skill-card-meta">
                <span>👤 {grp.member_count} 成员</span>
                <span>📦 {grp.skill_count} 技能</span>
              </div>
            </button>
          ))}
        </div>
      )}
    </section>
  );
}
