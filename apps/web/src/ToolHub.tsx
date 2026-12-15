/** Tool Hub 全宽三段式工作台：左栏动态分类导航 + 中栏检索与分组索引 + 右栏契约详情与 Tesla 暗色试调舱。 */
import { useCallback, useEffect, useMemo, useState } from "react";
import {
  TOOL_VISIBILITY_LABELS,
  extractUrlHost,
  fetchToolCatalog,
  listToolCategories,
  patchTool,
  deleteTool,
  type ToolCategoryItem,
  type ToolRecord,
  type ToolSideEffect,
  type ToolVisibility,
} from "./tool-hub/api";
import { ToolDetailPane } from "./tool-hub/ToolDetailPane";
import {
  ToolEditorDrawer,
  type ToolDrawerMode,
} from "./tool-hub/ToolEditorDrawer";
import { ToolPlayground } from "./tool-hub/ToolPlayground";

const PAGE_SIZE = 30;

type GroupByMode = "flat" | "category" | "host";

export function ToolHub({ currentUser }: { currentUser: string }) {
  const [scope, setScope] = useState<"usable" | "mine" | "all">("usable");
  const [categoryId, setCategoryId] = useState<string>("all");
  const [catSearch, setCatSearch] = useState("");
  const [searchInput, setSearchInput] = useState("");
  const [searchKeyword, setSearchKeyword] = useState("");
  const [statusFilter, setStatusFilter] = useState<"" | "active" | "disabled">(
    "",
  );
  const [sideEffectFilter, setSideEffectFilter] = useState<
    "" | ToolSideEffect
  >("");
  const [visibilityFilter, setVisibilityFilter] = useState<
    "" | ToolVisibility
  >("");
  const [tagFilter, setTagFilter] = useState("");
  const [groupBy, setGroupBy] = useState<GroupByMode>("flat");
  const [page, setPage] = useState(1);

  const [railOpen, setRailOpen] = useState(true);
  const [narrowTab, setNarrowTab] = useState<"detail" | "playground">("detail");
  const [collapsedGroups, setCollapsedGroups] = useState<Record<string, boolean>>(
    {},
  );

  const [items, setItems] = useState<ToolRecord[]>([]);
  const [total, setTotal] = useState(0);
  const [categories, setCategories] = useState<ToolCategoryItem[]>([]);
  const [selectedId, setSelectedId] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");

  const [drawerOpen, setDrawerOpen] = useState(false);
  const [drawerMode, setDrawerMode] = useState<ToolDrawerMode>("create");
  const [drawerSource, setDrawerSource] = useState<ToolRecord | null>(null);

  // 搜索防抖：停顿 220ms 后请求后端
  useEffect(() => {
    const timer = setTimeout(() => {
      setSearchKeyword(searchInput);
      setPage(1);
    }, 220);
    return () => clearTimeout(timer);
  }, [searchInput]);

  const loadCategories = useCallback(async () => {
    try {
      const list = await listToolCategories();
      setCategories(list);
    } catch {
      // 分类加载失败不阻断列表
    }
  }, []);

  const reload = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const res = await fetchToolCatalog({
        scope,
        category_id: categoryId,
        tag: tagFilter || undefined,
        visibility: visibilityFilter,
        status: statusFilter,
        side_effect: sideEffectFilter,
        search_keyword: searchKeyword,
        page,
        page_size: PAGE_SIZE,
      });
      setItems(res.items);
      setTotal(res.total);
      setSelectedId((prev) =>
        res.items.some((t) => t.tool_id === prev)
          ? prev
          : res.items[0]?.tool_id || "",
      );
    } catch (e) {
      setError(e instanceof Error ? e.message : "加载 Tool 列表失败");
    } finally {
      setLoading(false);
    }
  }, [
    scope,
    categoryId,
    tagFilter,
    visibilityFilter,
    statusFilter,
    sideEffectFilter,
    searchKeyword,
    page,
  ]);

  useEffect(() => {
    void loadCategories();
  }, [loadCategories]);

  useEffect(() => {
    void reload();
  }, [reload]);

  const selected = useMemo(
    () => items.find((t) => t.tool_id === selectedId) ?? null,
    [items, selectedId],
  );

  const visibleCategories = useMemo(() => {
    const kw = catSearch.trim().toLowerCase();
    if (!kw) return categories;
    return categories.filter(
      (c) =>
        c.category_name.toLowerCase().includes(kw) ||
        c.category_id.toLowerCase().includes(kw),
    );
  }, [categories, catSearch]);

  const allCategoryTotal = useMemo(
    () => categories.reduce((sum, c) => sum + c.count, 0),
    [categories],
  );

  const groupedItems = useMemo(() => {
    if (groupBy === "flat") {
      return [{ key: "__all__", label: "", items }];
    }
    const groups = new Map<string, { label: string; items: ToolRecord[] }>();
    for (const tool of items) {
      const key =
        groupBy === "category"
          ? tool.category_id || "general"
          : extractUrlHost(tool.url_template);
      const label =
        groupBy === "category" ? tool.category_name || "通用能力" : key;
      const bucket = groups.get(key);
      if (bucket) {
        bucket.items.push(tool);
      } else {
        groups.set(key, { label, items: [tool] });
      }
    }
    return Array.from(groups.entries()).map(([key, val]) => ({
      key,
      label: val.label,
      items: val.items,
    }));
  }, [items, groupBy]);

  const hasActiveFilters =
    categoryId !== "all" ||
    Boolean(statusFilter) ||
    Boolean(sideEffectFilter) ||
    Boolean(visibilityFilter) ||
    Boolean(tagFilter) ||
    Boolean(searchKeyword.trim());

  function resetAllFilters() {
    setCategoryId("all");
    setStatusFilter("");
    setSideEffectFilter("");
    setVisibilityFilter("");
    setTagFilter("");
    setSearchInput("");
    setSearchKeyword("");
    setPage(1);
  }

  function openDrawer(mode: ToolDrawerMode, source: ToolRecord | null = null) {
    setDrawerMode(mode);
    setDrawerSource(source);
    setDrawerOpen(true);
  }

  async function handleToggleStatus() {
    if (!selected) return;
    setError("");
    try {
      await patchTool(selected.tool_id, {
        status: selected.status === "active" ? "disabled" : "active",
      });
      await Promise.all([reload(), loadCategories()]);
    } catch (err) {
      setError(err instanceof Error ? err.message : "更新状态失败");
    }
  }

  async function handleUpdateCategory(nextCategoryId: string) {
    if (!selected) return;
    setError("");
    try {
      await patchTool(selected.tool_id, { category_id: nextCategoryId });
      await Promise.all([reload(), loadCategories()]);
    } catch (err) {
      setError(err instanceof Error ? err.message : "更新分类失败");
    }
  }

  async function handleDelete() {
    if (!selected) return;
    setError("");
    try {
      await deleteTool(selected.tool_id);
      await Promise.all([reload(), loadCategories()]);
    } catch (err) {
      setError(err instanceof Error ? err.message : "删除 Tool 失败");
    }
  }

  const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE));

  return (
    <div className={`tool-workbench ${railOpen ? "rail-open" : "rail-collapsed"}`}>
      {/* 左栏：动态分类导航轨 */}
      {railOpen && (
        <aside className="tool-rail" aria-label="Tool 分类与视角导航">
          <div className="tool-rail-scroll">
            <div className="tool-rail-section">
              <div className="tool-rail-title">查看视角</div>
              <div className="tool-rail-list">
                {(
                  [
                    { id: "usable", label: "我可用的" },
                    { id: "mine", label: "我创建的" },
                    { id: "all", label: "全部可见" },
                  ] as const
                ).map((item) => (
                  <button
                    key={item.id}
                    type="button"
                    className={`tool-rail-btn ${scope === item.id ? "active" : ""}`}
                    onClick={() => {
                      setScope(item.id);
                      setPage(1);
                    }}
                  >
                    <span>{item.label}</span>
                  </button>
                ))}
              </div>
            </div>

            <div className="tool-rail-section">
              <div className="tool-rail-title-row">
                <span className="tool-rail-title">工具分类</span>
                <span className="tool-rail-count">{categories.length}</span>
              </div>

              {categories.length > 8 && (
                <input
                  type="search"
                  className="tool-rail-cat-search"
                  aria-label="筛选分类名称"
                  placeholder="筛选分类..."
                  value={catSearch}
                  onChange={(e) => setCatSearch(e.target.value)}
                />
              )}

              <div className="tool-rail-list">
                <button
                  type="button"
                  className={`tool-rail-btn ${categoryId === "all" ? "active" : ""}`}
                  onClick={() => {
                    setCategoryId("all");
                    setPage(1);
                  }}
                >
                  <span>全部分类</span>
                  <small>{allCategoryTotal}</small>
                </button>
                {visibleCategories.map((cat) => (
                  <button
                    key={cat.category_id}
                    type="button"
                    className={`tool-rail-btn ${
                      categoryId.toLowerCase() === cat.category_id.toLowerCase()
                        ? "active"
                        : ""
                    }`}
                    onClick={() => {
                      setCategoryId(cat.category_id);
                      setPage(1);
                    }}
                  >
                    <span className="tool-rail-cat-name">
                      {cat.category_name}
                    </span>
                    <small>{cat.count}</small>
                  </button>
                ))}
                {visibleCategories.length === 0 && categories.length > 0 && (
                  <p className="tool-rail-empty">无匹配分类</p>
                )}
              </div>
            </div>

            <div className="tool-rail-section">
              <div className="tool-rail-title">快捷筛选</div>
              <div className="tool-rail-facets">
                <button
                  type="button"
                  className={`tool-facet-chip ${sideEffectFilter === "write" ? "active" : ""}`}
                  onClick={() => {
                    setSideEffectFilter((v) => (v === "write" ? "" : "write"));
                    setPage(1);
                  }}
                >
                  写入类 Tool
                </button>
                <button
                  type="button"
                  className={`tool-facet-chip ${statusFilter === "disabled" ? "active" : ""}`}
                  onClick={() => {
                    setStatusFilter((v) =>
                      v === "disabled" ? "" : "disabled",
                    );
                    setPage(1);
                  }}
                >
                  已停用
                </button>
                <button
                  type="button"
                  className={`tool-facet-chip ${visibilityFilter === "protected" ? "active" : ""}`}
                  onClick={() => {
                    setVisibilityFilter((v) =>
                      v === "protected" ? "" : "protected",
                    );
                    setPage(1);
                  }}
                >
                  受保护
                </button>
                <button
                  type="button"
                  className={`tool-facet-chip ${visibilityFilter === "public" ? "active" : ""}`}
                  onClick={() => {
                    setVisibilityFilter((v) => (v === "public" ? "" : "public"));
                    setPage(1);
                  }}
                >
                  团队公开
                </button>
              </div>
            </div>
          </div>

          <div className="tool-rail-foot">
            <button
              type="button"
              className="btn-primary tool-rail-cta"
              onClick={() => openDrawer("create", null)}
            >
              ＋ 注册 HTTP Tool
            </button>
          </div>
        </aside>
      )}

      {/* 中栏：检索、紧凑筛选与索引列表 */}
      <section className="tool-index-col" aria-label="Tool 索引列表">
        <div className="tool-index-head">
          <div className="tool-index-top-row">
            <button
              type="button"
              className="btn-small"
              aria-pressed={railOpen}
              onClick={() => setRailOpen((v) => !v)}
              title={railOpen ? "收起分类导航" : "展开分类导航"}
            >
              {railOpen ? "收起分类" : "分类导航"}
            </button>

            <search className="tool-index-search">
              <input
                type="search"
                aria-label="搜索 Tool 名称、标识、描述或 URL"
                placeholder="搜索名称 / slug / URL..."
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
            </search>

            {!railOpen && (
              <button
                type="button"
                className="btn-small-primary"
                onClick={() => openDrawer("create", null)}
              >
                ＋ 注册
              </button>
            )}
          </div>

          <div className="tool-index-filter-row">
            <select
              className="tool-select"
              aria-label="分组方式"
              value={groupBy}
              onChange={(e) => setGroupBy(e.target.value as GroupByMode)}
            >
              <option value="flat">平铺列表</option>
              <option value="category">按分类分组</option>
              <option value="host">按域名分组</option>
            </select>
            <select
              className="tool-select"
              aria-label="状态筛选"
              value={statusFilter}
              onChange={(e) => {
                setStatusFilter(e.target.value as typeof statusFilter);
                setPage(1);
              }}
            >
              <option value="">全部状态</option>
              <option value="active">仅启用</option>
              <option value="disabled">仅停用</option>
            </select>
            <select
              className="tool-select"
              aria-label="读写属性筛选"
              value={sideEffectFilter}
              onChange={(e) => {
                setSideEffectFilter(e.target.value as typeof sideEffectFilter);
                setPage(1);
              }}
            >
              <option value="">读写不限</option>
              <option value="read">只读</option>
              <option value="write">写入</option>
            </select>
          </div>

          <div className="tool-index-summary">
            <span>
              共 <strong>{total}</strong> 项
            </span>
            {hasActiveFilters && (
              <button
                type="button"
                className="btn-link"
                onClick={resetAllFilters}
              >
                重置筛选
              </button>
            )}
          </div>

          {tagFilter && (
            <div className="tool-active-tag-bar">
              <span>标签筛选：#{tagFilter}</span>
              <button
                type="button"
                className="btn-link"
                onClick={() => {
                  setTagFilter("");
                  setPage(1);
                }}
              >
                清除
              </button>
            </div>
          )}
        </div>

        {error && (
          <div role="alert" className="tool-hub-error tool-index-error">
            {error}
          </div>
        )}

        <div className="tool-index-scroll">
          {loading ? (
            <div className="tool-index-empty">正在加载 Tool 目录...</div>
          ) : items.length === 0 ? (
            <div className="tool-index-empty">
              <p>当前条件下暂无匹配的 Tool。</p>
              {hasActiveFilters ? (
                <button
                  type="button"
                  className="btn-small"
                  onClick={resetAllFilters}
                >
                  清除筛选条件
                </button>
              ) : (
                <button
                  type="button"
                  className="btn-small-primary"
                  onClick={() => openDrawer("create", null)}
                >
                  注册第一个 HTTP Tool
                </button>
              )}
            </div>
          ) : (
            groupedItems.map((group) => {
              const isCollapsed = Boolean(collapsedGroups[group.key]);
              return (
                <div key={group.key} className="tool-index-group">
                  {group.label && (
                    <button
                      type="button"
                      className="tool-index-group-head"
                      aria-expanded={!isCollapsed}
                      onClick={() =>
                        setCollapsedGroups((prev) => ({
                          ...prev,
                          [group.key]: !prev[group.key],
                        }))
                      }
                    >
                      <span>
                        {isCollapsed ? "▸" : "▾"} {group.label}
                      </span>
                      <small>{group.items.length}</small>
                    </button>
                  )}

                  {!isCollapsed &&
                    group.items.map((tool) => (
                      <button
                        key={tool.tool_id}
                        type="button"
                        className={`tool-index-row ${
                          selectedId === tool.tool_id ? "selected" : ""
                        } ${tool.status === "disabled" ? "is-disabled" : ""}`}
                        onClick={() => setSelectedId(tool.tool_id)}
                      >
                        <div className="tool-index-row-top">
                          <span
                            className={`tool-method-badge method-${tool.http_method.toLowerCase()}`}
                          >
                            {tool.http_method}
                          </span>
                          <strong className="tool-index-name">
                            {tool.display_name}
                          </strong>
                          <span
                            className={`tool-dot ${tool.status}`}
                            title={tool.status === "active" ? "启用" : "停用"}
                          />
                        </div>

                        <div className="tool-index-row-sub">
                          <code className="tool-row-slug">{tool.name}</code>
                          <div className="tool-row-pills">
                            <span className="tool-mini-pill cat">
                              {tool.category_name || "通用能力"}
                            </span>
                            <span
                              className={`tool-mini-pill effect-${tool.side_effect}`}
                            >
                              {tool.side_effect === "write" ? "写入" : "只读"}
                            </span>
                            {tool.require_confirmation && (
                              <span className="tool-mini-pill confirm">
                                需确认
                              </span>
                            )}
                            <span className={`tool-mini-pill vis-${tool.visibility}`}>
                              {TOOL_VISIBILITY_LABELS[tool.visibility]}
                            </span>
                          </div>
                        </div>
                      </button>
                    ))}
                </div>
              );
            })
          )}
        </div>

        {totalPages > 1 && (
          <div className="tool-index-pagination">
            <button
              type="button"
              className="btn-small"
              disabled={page <= 1}
              onClick={() => setPage((p) => Math.max(1, p - 1))}
            >
              上一页
            </button>
            <span>
              {page} / {totalPages}
            </span>
            <button
              type="button"
              className="btn-small"
              disabled={page >= totalPages}
              onClick={() => setPage((p) => Math.min(totalPages, p + 1))}
            >
              下一页
            </button>
          </div>
        )}
      </section>

      {/* 右栏：宽屏并排（契约卡 + 碳黑试调舱），窄屏 Tab 切换 */}
      <main
        className="tool-workspace"
        data-narrow-tab={narrowTab}
        aria-label="Tool 契约详情与在线试调"
      >
        {selected ? (
          <>
            <div className="tool-workspace-tabs" role="tablist">
              <button
                type="button"
                role="tab"
                aria-selected={narrowTab === "detail"}
                className={narrowTab === "detail" ? "active" : ""}
                onClick={() => setNarrowTab("detail")}
              >
                契约与权限
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={narrowTab === "playground"}
                className={narrowTab === "playground" ? "active" : ""}
                onClick={() => setNarrowTab("playground")}
              >
                在线试调
              </button>
            </div>

            <div className="tool-workspace-split">
              <div className="tool-workspace-detail">
                <ToolDetailPane
                  tool={selected}
                  currentUser={currentUser}
                  categories={categories}
                  onEdit={() => openDrawer("edit", selected)}
                  onClone={() => openDrawer("clone", selected)}
                  onToggleStatus={handleToggleStatus}
                  onUpdateCategory={handleUpdateCategory}
                  onDelete={handleDelete}
                  onError={setError}
                />
              </div>

              <div className="tool-workspace-play">
                <ToolPlayground tool={selected} />
              </div>
            </div>
          </>
        ) : (
          <div className="tool-workspace-empty">
            <div className="tool-workspace-empty-card">
              <p className="eyebrow">TOOL HUB · API REGISTRY</p>
              <h2>选择左侧 Tool 查看契约与试调</h2>
              <p className="tool-hub-muted">
                按分类或服务域名快速筛选接口；点击「注册 HTTP Tool」可配置新的只读或受控写入 API 工具，支持自定义分类与 Worker SSRF 在线试调。
              </p>
              <button
                type="button"
                className="btn-primary"
                onClick={() => openDrawer("create", null)}
              >
                ＋ 注册 HTTP Tool
              </button>
            </div>
          </div>
        )}
      </main>

      <ToolEditorDrawer
        open={drawerOpen}
        mode={drawerMode}
        sourceTool={drawerSource}
        categories={categories}
        onClose={() => setDrawerOpen(false)}
        onSaved={(saved) => {
          setDrawerOpen(false);
          if (
            categoryId !== "all" &&
            categoryId.toLowerCase() !== (saved.category_id || "").toLowerCase()
          ) {
            setCategoryId("all");
          }
          setSelectedId(saved.tool_id);
          void Promise.all([reload(), loadCategories()]);
        }}
      />
    </div>
  );
}
