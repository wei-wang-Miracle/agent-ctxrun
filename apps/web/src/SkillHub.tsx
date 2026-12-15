/** Skill Hub 工作区主入口（承载于 Capability Hub 服务体系）：市场发现、个人中心、群组协作、技能详情与发布抽屉。 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api } from "./api/client";
import { GroupsView } from "./skill-hub/GroupsView";
import { PublishModal } from "./skill-hub/PublishModal";
import { SkillDetailView } from "./skill-hub/SkillDetailView";
import {
  VISIBILITY_LABELS,
  fetchSkillCatalog,
  formatSkillVersionLabel,
  type SkillCatalogItem,
  type SkillCategoryItem,
  type SkillScope,
  type SkillSortField,
  type SkillTagItem,
} from "./skill-hub/types";

type HubSection = "market" | "profile" | "groups";
type ProfileTab = "mine" | "starred" | "liked";

const PAGE_SIZE = 12;

export function SkillHub() {
  const [section, setSection] = useState<HubSection>("market");
  const [profileTab, setProfileTab] = useState<ProfileTab>("mine");
  const [visibilityFilter, setVisibilityFilter] = useState("");
  const [categoryId, setCategoryId] = useState("all");
  const [selectedTags, setSelectedTags] = useState<string[]>([]);
  const [searchInput, setSearchInput] = useState("");
  const [searchKeyword, setSearchKeyword] = useState("");
  const [orderBy, setOrderBy] = useState<SkillSortField>("hot_score");
  const [page, setPage] = useState(1);

  const [items, setItems] = useState<SkillCatalogItem[]>([]);
  const [total, setTotal] = useState(0);
  const [categories, setCategories] = useState<SkillCategoryItem[]>([]);
  const [popularTags, setPopularTags] = useState<SkillTagItem[]>([]);
  const [moreCatsOpen, setMoreCatsOpen] = useState(false);
  const [moreCatQuery, setMoreCatQuery] = useState("");
  const moreCatsRef = useRef<HTMLDivElement>(null);
  const [activeSkillId, setActiveSkillId] = useState("");
  const [publishOpen, setPublishOpen] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);

  // 搜索防抖：停顿 220ms 后再发出列表检索，避免每次按键刷请求
  useEffect(() => {
    const timer = setTimeout(() => {
      setSearchKeyword(searchInput);
      setPage(1);
    }, 220);
    return () => clearTimeout(timer);
  }, [searchInput]);

  const effectiveScope: SkillScope =
    section === "profile" ? profileTab : "market";

  const refreshMeta = useCallback(async () => {
    try {
      const [cats, tags] = await Promise.all([
        api<SkillCategoryItem[]>("/skills/categories"),
        api<SkillTagItem[]>("/skills/tags?limit=16"),
      ]);
      setCategories(cats);
      setPopularTags(tags);
    } catch {
      // 元数据失败不阻断主体报错
    }
  }, []);

  useEffect(() => {
    void refreshMeta();
  }, [refreshMeta, revision]);

  useEffect(() => {
    if (!moreCatsOpen) return;
    function handleOutside(event: PointerEvent) {
      if (moreCatsRef.current && !moreCatsRef.current.contains(event.target as Node)) {
        setMoreCatsOpen(false);
      }
    }
    document.addEventListener("pointerdown", handleOutside);
    return () => document.removeEventListener("pointerdown", handleOutside);
  }, [moreCatsOpen]);

  const inlineCategories = useMemo(() => {
    const top = categories.slice(0, 8);
    if (
      categoryId !== "all" &&
      !top.some((c) => c.category_id === categoryId)
    ) {
      const selectedCat = categories.find((c) => c.category_id === categoryId);
      if (selectedCat) return [...top, selectedCat];
    }
    return top;
  }, [categories, categoryId]);

  const filteredAllCategories = useMemo(() => {
    const kw = moreCatQuery.trim().toLowerCase();
    if (!kw) return categories;
    return categories.filter(
      (c) =>
        c.category_name.toLowerCase().includes(kw) ||
        c.category_id.toLowerCase().includes(kw),
    );
  }, [categories, moreCatQuery]);

  useEffect(() => {
    if (section === "groups" || activeSkillId) return;
    let alive = true;
    setLoading(true);
    setError("");
    fetchSkillCatalog({
      scope: effectiveScope,
      categoryId: section === "market" ? categoryId : "all",
      visibility: section === "profile" && profileTab === "mine" ? visibilityFilter : undefined,
      searchKeyword,
      tags: section === "market" ? selectedTags : [],
      orderBy,
      page,
      pageSize: PAGE_SIZE,
    })
      .then((res) => {
        if (!alive) return;
        setItems(res.items);
        setTotal(res.total);
      })
      .catch((reason) => {
        if (alive) {
          setError(reason instanceof Error ? reason.message : "加载技能目录失败");
        }
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [
    section,
    effectiveScope,
    profileTab,
    visibilityFilter,
    categoryId,
    selectedTags,
    searchKeyword,
    orderBy,
    page,
    activeSkillId,
    revision,
  ]);

  function toggleTag(tag: string) {
    setPage(1);
    setSelectedTags((prev) =>
      prev.includes(tag) ? prev.filter((item) => item !== tag) : [...prev, tag],
    );
  }

  async function quickInteract(
    event: React.MouseEvent,
    skillId: string,
    actionType: "like" | "star",
  ) {
    event.stopPropagation();
    try {
      const updated = await api<{
        is_liked: boolean;
        is_starred: boolean;
        like_count: number;
        star_count: number;
        hot_score: number;
      }>(`/skills/${encodeURIComponent(skillId)}/interact`, {
        method: "POST",
        body: JSON.stringify({ action_type: actionType }),
      });
      setItems((prev) =>
        prev.map((item) => (item.skill_id === skillId ? { ...item, ...updated } : item)),
      );
      if (section === "profile") {
        setRevision((v) => v + 1);
      }
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "互动操作失败");
    }
  }

  const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE));

  return (
    <div className="skill-hub-shell">
      <main className="skill-hub">
        <header className="hub-hero">
          <div className="hub-brand-title">
            <p className="eyebrow">AGENT-CTXRUN · SKILL HUB</p>
            <h1>
              <span className="statement-sans">Skill Hub</span>{" "}
              <span className="statement-serif">技能编目、文档审阅与团队协作共享。</span>
            </h1>
            <p className="muted">
              基于 PostgreSQL 账本与 MinIO 不可变归档的独立技能仓库
            </p>
          </div>

          <div className="hub-toolbar-right">
            <nav className="hub-nav" aria-label="Skill Hub 视图切换">
              <button
                type="button"
                className={section === "market" && !activeSkillId ? "active" : ""}
                onClick={() => {
                  setActiveSkillId("");
                  setSection("market");
                }}
              >
                技能市场
              </button>
              <button
                type="button"
                className={section === "profile" && !activeSkillId ? "active" : ""}
                onClick={() => {
                  setActiveSkillId("");
                  setSection("profile");
                  setPage(1);
                }}
              >
                个人中心
              </button>
              <button
                type="button"
                className={section === "groups" && !activeSkillId ? "active" : ""}
                onClick={() => {
                  setActiveSkillId("");
                  setSection("groups");
                }}
              >
                群组协作
              </button>
            </nav>

            <button
              type="button"
              className="btn-primary"
              onClick={() => setPublishOpen(true)}
            >
              ＋ 发布技能
            </button>
          </div>
        </header>

      <PublishModal
        open={publishOpen}
        categories={categories}
        onClose={() => setPublishOpen(false)}
        onPublished={(newSkillId) => {
          setPublishOpen(false);
          setActiveSkillId(newSkillId);
          setRevision((v) => v + 1);
        }}
      />

      {activeSkillId ? (
        <SkillDetailView
          skillId={activeSkillId}
          categories={categories}
          onBack={() => setActiveSkillId("")}
          onChanged={() => setRevision((v) => v + 1)}
          onDeleted={() => {
            setActiveSkillId("");
            setRevision((v) => v + 1);
          }}
        />
      ) : section === "groups" ? (
        <GroupsView onOpenSkill={(id) => setActiveSkillId(id)} />
      ) : (
        <>
          {section === "profile" && (
            <div className="hub-subtabs">
              <button
                type="button"
                className={profileTab === "mine" ? "active" : ""}
                onClick={() => {
                  setProfileTab("mine");
                  setPage(1);
                }}
              >
                我发布的
              </button>
              <button
                type="button"
                className={profileTab === "starred" ? "active" : ""}
                onClick={() => {
                  setProfileTab("starred");
                  setPage(1);
                }}
              >
                我的收藏
              </button>
              <button
                type="button"
                className={profileTab === "liked" ? "active" : ""}
                onClick={() => {
                  setProfileTab("liked");
                  setPage(1);
                }}
              >
                我的点赞
              </button>
              {profileTab === "mine" && (
                <select
                  aria-label="按可见性筛选"
                  value={visibilityFilter}
                  onChange={(e) => {
                    setVisibilityFilter(e.target.value);
                    setPage(1);
                  }}
                >
                  <option value="">全部可见性</option>
                  <option value="public">公开</option>
                  <option value="protected">受保护</option>
                  <option value="private">私有</option>
                </select>
              )}
            </div>
          )}

          <section className="hub-filters">
            <div className="section-count-bar">
              <div className="section-count-label">
                {total} <span>SKILLS IN CATALOG</span>
              </div>
              <div className="filter-top-row">
                <div className="search-box">
                  <input
                    type="search"
                    aria-label="搜索技能名称、标题、描述或作者"
                    placeholder="搜索技能名称、描述或作者..."
                    value={searchInput}
                    onChange={(e) => setSearchInput(e.target.value)}
                  />
                  {searchInput && (
                    <button
                      type="button"
                      aria-label="清空搜索"
                      onClick={() => {
                        setSearchInput("");
                        setSearchKeyword("");
                      }}
                    >
                      ×
                    </button>
                  )}
                </div>

                <div className="sort-box">
                  <span>排序</span>
                  <select
                    aria-label="排序方式"
                    value={orderBy}
                    onChange={(e) => {
                      setOrderBy(e.target.value as SkillSortField);
                      setPage(1);
                    }}
                  >
                    <option value="hot_score">热门综合</option>
                    <option value="update_time">最近更新</option>
                    <option value="install_count">下载最多</option>
                    <option value="like_count">点赞最多</option>
                    <option value="star_count">收藏最多</option>
                  </select>
                </div>
              </div>
            </div>

            {section === "market" && (
              <>
                <div className="category-strip" role="group" aria-label="技能分类">
                  <button
                    type="button"
                    className={categoryId === "all" ? "active" : ""}
                    onClick={() => {
                      setCategoryId("all");
                      setPage(1);
                    }}
                  >
                    全部分类
                  </button>
                  {inlineCategories.map((cat) => (
                    <button
                      key={cat.category_id}
                      type="button"
                      className={categoryId === cat.category_id ? "active" : ""}
                      onClick={() => {
                        setCategoryId(cat.category_id);
                        setPage(1);
                      }}
                    >
                      {cat.category_name} <small>{cat.count}</small>
                    </button>
                  ))}
                  {categories.length > 8 && (
                    <div ref={moreCatsRef} className="cat-more-wrap">
                      <button
                        type="button"
                        className={moreCatsOpen ? "active" : ""}
                        aria-expanded={moreCatsOpen}
                        onClick={() => setMoreCatsOpen((v) => !v)}
                      >
                        更多分类 ({categories.length}) ▾
                      </button>
                      {moreCatsOpen && (
                        <div className="cat-more-popover" role="dialog" aria-label="全部分类筛选">
                          <input
                            type="search"
                            placeholder="搜索分类..."
                            value={moreCatQuery}
                            onChange={(e) => setMoreCatQuery(e.target.value)}
                          />
                          <div className="cat-more-list">
                            {filteredAllCategories.map((cat) => (
                              <button
                                key={cat.category_id}
                                type="button"
                                className={
                                  categoryId === cat.category_id ? "active" : ""
                                }
                                onClick={() => {
                                  setCategoryId(cat.category_id);
                                  setPage(1);
                                  setMoreCatsOpen(false);
                                }}
                              >
                                <span>{cat.category_name}</span>
                                <small>{cat.count}</small>
                              </button>
                            ))}
                            {filteredAllCategories.length === 0 && (
                              <div className="cat-combobox-empty">无匹配分类</div>
                            )}
                          </div>
                        </div>
                      )}
                    </div>
                  )}
                </div>

                {popularTags.length > 0 && (
                  <div className="tag-strip" role="group" aria-label="热门标签">
                    <span className="muted">标签：</span>
                    {popularTags.map((item) => {
                      const active = selectedTags.includes(item.tag);
                      return (
                        <button
                          key={item.tag}
                          type="button"
                          className={`tag-filter-chip ${active ? "active" : ""}`}
                          onClick={() => toggleTag(item.tag)}
                        >
                          #{item.tag} <small>{item.count}</small>
                        </button>
                      );
                    })}
                    {selectedTags.length > 0 && (
                      <button
                        type="button"
                        className="btn-link"
                        onClick={() => setSelectedTags([])}
                      >
                        清除标签
                      </button>
                    )}
                  </div>
                )}
              </>
            )}
          </section>

          {error && <p role="alert" className="hub-error">{error}</p>}

          {loading ? (
            <p role="status" className="muted">正在加载技能列表...</p>
          ) : items.length === 0 ? (
            <div className="hub-empty">
              <p>当前条件下暂无匹配的技能资产。</p>
              <button type="button" className="btn-primary" onClick={() => setPublishOpen(true)}>
                发布第一个 Skill
              </button>
            </div>
          ) : (
            <>
              <div className="hub-grid">
                {items.map((item) => (
                  <article
                    key={item.skill_id}
                    className="skill-card"
                    role="button"
                    tabIndex={0}
                    onClick={() => setActiveSkillId(item.skill_id)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" || e.key === " ") {
                        e.preventDefault();
                        setActiveSkillId(item.skill_id);
                      }
                    }}
                  >
                    <div className="card-eyebrow">
                      <span className="dots-pill" aria-hidden="true">···</span>
                      <span>{item.category_name}</span>
                      <span>·</span>
                      <span>{item.owner_user_id}</span>
                    </div>

                    <div className="skill-card-head">
                      <div>
                        <strong>{item.display_name}</strong>
                        <small className="card-sub">
                          {item.name} · {formatSkillVersionLabel(item.active_version)}
                        </small>
                      </div>
                      <span className={`vis-badge ${item.visibility}`}>
                        {VISIBILITY_LABELS[item.visibility]}
                      </span>
                    </div>

                    <p className="skill-card-desc">{item.short_desc}</p>

                    <div className="skill-card-tags">
                      {item.tags.slice(0, 3).map((tag) => (
                        <span key={tag} className="tag-pill">
                          #{tag}
                        </span>
                      ))}
                    </div>

                    <div className="skill-card-foot">
                      <div className="skill-card-meta">
                        <span title="浏览">👁 {item.view_count}</span>
                        <span title="下载">⬇ {item.install_count}</span>
                      </div>
                      <div className="skill-card-quick-actions">
                        <button
                          type="button"
                          className={item.is_liked ? "active" : ""}
                          aria-label={`点赞 ${item.display_name}`}
                          onClick={(e) => void quickInteract(e, item.skill_id, "like")}
                        >
                          👍 {item.like_count}
                        </button>
                        <button
                          type="button"
                          className={item.is_starred ? "active" : ""}
                          aria-label={`收藏 ${item.display_name}`}
                          onClick={(e) => void quickInteract(e, item.skill_id, "star")}
                        >
                          {item.is_starred ? "★" : "☆"} {item.star_count}
                        </button>
                      </div>
                    </div>
                  </article>
                ))}
              </div>

              {totalPages > 1 && (
                <div className="hub-pagination">
                  <button
                    type="button"
                    disabled={page <= 1}
                    onClick={() => setPage((p) => Math.max(1, p - 1))}
                  >
                    上一页
                  </button>
                  <span>
                    第 {page} / {totalPages} 页（共 {total} 项）
                  </span>
                  <button
                    type="button"
                    disabled={page >= totalPages}
                    onClick={() => setPage((p) => Math.min(totalPages, p + 1))}
                  >
                    下一页
                  </button>
                </div>
              )}
            </>
          )}
        </>
      )}
      </main>
      <footer className="hub-footer">
        <div className="hub-footer-inner">
          <span className="hub-footer-brand">agent-ctxrun · Capability Hub · Skill Hub</span>
          <span className="hub-footer-meta">DESIGN STANDARD · APPS/WEB/DESIGN.MD · POSTGRESQL + MINIO</span>
        </div>
      </footer>
    </div>
  );
}
