/** 通用分类组合选择器：支持检索已有分类、挑选推荐起点或直接键入新建自定义分类（Skill Hub 与 Tool Hub 共用）。 */
import { useEffect, useId, useMemo, useRef, useState } from "react";

export interface CategoryOptionItem {
  category_id: string;
  category_name: string;
  count?: number;
}

export const PRESET_CAPABILITY_CATEGORIES: CategoryOptionItem[] = [
  { category_id: "research-knowledge", category_name: "研究检索" },
  { category_id: "software-development", category_name: "软件开发" },
  { category_id: "data-analysis", category_name: "数据分析" },
  { category_id: "office-productivity", category_name: "文档办公" },
  { category_id: "automation-ops", category_name: "自动化与运维" },
  { category_id: "general", category_name: "通用能力" },
];

export const PRESET_TOOL_CATEGORIES: CategoryOptionItem[] = [
  { category_id: "知识检索", category_name: "知识检索" },
  { category_id: "业务系统", category_name: "业务系统" },
  { category_id: "data-analysis", category_name: "数据分析" },
  { category_id: "automation-ops", category_name: "自动化与运维" },
  { category_id: "消息协作", category_name: "消息协作" },
  { category_id: "general", category_name: "通用能力" },
];

interface CategoryComboboxProps {
  value: string;
  onChange: (nextCategoryId: string) => void;
  categories: CategoryOptionItem[];
  presets?: CategoryOptionItem[];
  placeholder?: string;
  allowEmpty?: boolean;
  emptyLabel?: string;
  disabled?: boolean;
  ariaLabel?: string;
  compact?: boolean;
  /** 表单草稿态默认失焦即回写；详情页即时 PATCH 场景建议设为 false，仅在选中或回车时提交。 */
  commitOnBlur?: boolean;
}

function resolveDisplayLabel(
  rawId: string,
  categories: CategoryOptionItem[],
  presets: CategoryOptionItem[],
): string {
  const trimmed = rawId.trim();
  if (!trimmed) return "";
  const lower = trimmed.toLowerCase();
  const hit =
    categories.find((c) => c.category_id.toLowerCase() === lower) ||
    presets.find((c) => c.category_id.toLowerCase() === lower);
  return hit ? hit.category_name : trimmed;
}

export function CategoryCombobox({
  value,
  onChange,
  categories,
  presets = PRESET_CAPABILITY_CATEGORIES,
  placeholder = "选择或输入新分类...",
  allowEmpty = false,
  emptyLabel = "自动读取 / 默认",
  disabled = false,
  ariaLabel = "所属分类",
  compact = false,
  commitOnBlur = true,
}: CategoryComboboxProps) {
  const listboxId = useId();
  const rootRef = useRef<HTMLDivElement>(null);
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState(() =>
    resolveDisplayLabel(value, categories, presets),
  );
  const [activeIndex, setActiveIndex] = useState(-1);

  useEffect(() => {
    if (!open) {
      setQuery(resolveDisplayLabel(value, categories, presets));
    }
  }, [value, categories, presets, open]);

  useEffect(() => {
    if (!open) return;
    function handlePointerDown(event: PointerEvent) {
      if (rootRef.current && !rootRef.current.contains(event.target as Node)) {
        setOpen(false);
        if (commitOnBlur) {
          commitTypedValue(query);
        } else {
          setQuery(resolveDisplayLabel(value, categories, presets));
        }
      }
    }
    document.addEventListener("pointerdown", handlePointerDown);
    return () => document.removeEventListener("pointerdown", handlePointerDown);
  });

  const existingIds = useMemo(
    () => new Set(categories.map((c) => c.category_id.toLowerCase())),
    [categories],
  );

  const presetOnly = useMemo(
    () => presets.filter((p) => !existingIds.has(p.category_id.toLowerCase())),
    [presets, existingIds],
  );

  const normalizedQuery = query.trim().replace(/\s+/g, " ");
  const lowerQuery = normalizedQuery.toLowerCase();

  const filteredExisting = useMemo(
    () =>
      categories.filter(
        (c) =>
          !lowerQuery ||
          c.category_name.toLowerCase().includes(lowerQuery) ||
          c.category_id.toLowerCase().includes(lowerQuery),
      ),
    [categories, lowerQuery],
  );

  const filteredPresets = useMemo(
    () =>
      presetOnly.filter(
        (p) =>
          !lowerQuery ||
          p.category_name.toLowerCase().includes(lowerQuery) ||
          p.category_id.toLowerCase().includes(lowerQuery),
      ),
    [presetOnly, lowerQuery],
  );

  const exactMatch = useMemo(() => {
    if (!normalizedQuery) return null;
    const all = [...categories, ...presets];
    return (
      all.find(
        (item) =>
          item.category_id.toLowerCase() === lowerQuery ||
          item.category_name.toLowerCase() === lowerQuery,
      ) || null
    );
  }, [categories, presets, normalizedQuery, lowerQuery]);

  const canCreateCustom =
    Boolean(normalizedQuery) &&
    lowerQuery !== "all" &&
    normalizedQuery.length <= 32 &&
    !exactMatch;

  type FlatOption =
    | { kind: "empty"; id: string; label: string }
    | { kind: "existing"; item: CategoryOptionItem }
    | { kind: "preset"; item: CategoryOptionItem }
    | { kind: "create"; label: string };

  const flatOptions = useMemo<FlatOption[]>(() => {
    const list: FlatOption[] = [];
    if (allowEmpty && !lowerQuery) {
      list.push({ kind: "empty", id: "", label: emptyLabel });
    }
    for (const item of filteredExisting) {
      list.push({ kind: "existing", item });
    }
    for (const item of filteredPresets) {
      list.push({ kind: "preset", item });
    }
    if (canCreateCustom) {
      list.push({ kind: "create", label: normalizedQuery });
    }
    return list;
  }, [
    allowEmpty,
    lowerQuery,
    emptyLabel,
    filteredExisting,
    filteredPresets,
    canCreateCustom,
    normalizedQuery,
  ]);

  function selectOption(opt: FlatOption) {
    if (opt.kind === "empty") {
      onChange("");
      setQuery("");
    } else if (opt.kind === "create") {
      onChange(opt.label);
      setQuery(opt.label);
    } else {
      onChange(opt.item.category_id);
      setQuery(opt.item.category_name);
    }
    setOpen(false);
    setActiveIndex(-1);
  }

  function commitTypedValue(rawText: string) {
    const cleaned = rawText.trim().replace(/\s+/g, " ");
    if (!cleaned) {
      if (allowEmpty) {
        onChange("");
        setQuery("");
      } else {
        setQuery(resolveDisplayLabel(value, categories, presets));
      }
      return;
    }
    if (cleaned.toLowerCase() === "all") {
      setQuery(resolveDisplayLabel(value, categories, presets));
      return;
    }
    const matched = [...categories, ...presets].find(
      (item) =>
        item.category_id.toLowerCase() === cleaned.toLowerCase() ||
        item.category_name.toLowerCase() === cleaned.toLowerCase(),
    );
    if (matched) {
      onChange(matched.category_id);
      setQuery(matched.category_name);
    } else {
      const clipped = cleaned.slice(0, 32);
      onChange(clipped);
      setQuery(clipped);
    }
  }

  return (
    <div
      ref={rootRef}
      className={`cat-combobox ${compact ? "compact" : ""} ${open ? "open" : ""}`}
    >
      <div className="cat-combobox-input-wrap">
        <input
          type="text"
          role="combobox"
          aria-label={ariaLabel}
          aria-expanded={open}
          aria-controls={listboxId}
          aria-autocomplete="list"
          disabled={disabled}
          value={query}
          placeholder={placeholder}
          maxLength={32}
          onFocus={() => {
            setOpen(true);
            setActiveIndex(-1);
          }}
          onChange={(e) => {
            setQuery(e.target.value);
            setOpen(true);
            setActiveIndex(-1);
          }}
          onKeyDown={(e) => {
            if (e.nativeEvent.isComposing) return;
            if (e.key === "ArrowDown") {
              e.preventDefault();
              setOpen(true);
              setActiveIndex((prev) =>
                flatOptions.length ? (prev + 1) % flatOptions.length : -1,
              );
            } else if (e.key === "ArrowUp") {
              e.preventDefault();
              setOpen(true);
              setActiveIndex((prev) =>
                flatOptions.length
                  ? (prev - 1 + flatOptions.length) % flatOptions.length
                  : -1,
              );
            } else if (e.key === "Enter") {
              if (!open) return;
              e.preventDefault();
              if (activeIndex >= 0 && flatOptions[activeIndex]) {
                selectOption(flatOptions[activeIndex]);
              } else {
                commitTypedValue(query);
                setOpen(false);
              }
            } else if (e.key === "Escape") {
              setOpen(false);
              setQuery(resolveDisplayLabel(value, categories, presets));
            }
          }}
        />
        <button
          type="button"
          className="cat-combobox-toggle"
          tabIndex={-1}
          aria-label="展开分类选项"
          disabled={disabled}
          onClick={() => setOpen((v) => !v)}
        >
          ▾
        </button>
      </div>

      {open && !disabled && (
        <div
          id={listboxId}
          role="listbox"
          className="cat-combobox-menu"
          aria-label={`${ariaLabel}候选列表`}
        >
          {allowEmpty && !lowerQuery && (
            <button
              type="button"
              role="option"
              aria-selected={value === ""}
              className={`cat-combobox-opt ${activeIndex === 0 ? "highlighted" : ""}`}
              onClick={() =>
                selectOption({ kind: "empty", id: "", label: emptyLabel })
              }
            >
              <span>{emptyLabel}</span>
            </button>
          )}

          {filteredExisting.length > 0 && (
            <>
              <div className="cat-combobox-group">已有分类</div>
              {filteredExisting.map((item) => {
                const idx = flatOptions.findIndex(
                  (o) =>
                    o.kind === "existing" &&
                    o.item.category_id === item.category_id,
                );
                const selected =
                  value.toLowerCase() === item.category_id.toLowerCase();
                return (
                  <button
                    key={item.category_id}
                    type="button"
                    role="option"
                    aria-selected={selected}
                    className={`cat-combobox-opt ${selected ? "selected" : ""} ${idx === activeIndex ? "highlighted" : ""}`}
                    onClick={() => selectOption({ kind: "existing", item })}
                  >
                    <span>{item.category_name}</span>
                    {typeof item.count === "number" && (
                      <small>{item.count}</small>
                    )}
                  </button>
                );
              })}
            </>
          )}

          {filteredPresets.length > 0 && (
            <>
              <div className="cat-combobox-group">推荐起点</div>
              {filteredPresets.map((item) => {
                const idx = flatOptions.findIndex(
                  (o) =>
                    o.kind === "preset" &&
                    o.item.category_id === item.category_id,
                );
                const selected =
                  value.toLowerCase() === item.category_id.toLowerCase();
                return (
                  <button
                    key={item.category_id}
                    type="button"
                    role="option"
                    aria-selected={selected}
                    className={`cat-combobox-opt ${selected ? "selected" : ""} ${idx === activeIndex ? "highlighted" : ""}`}
                    onClick={() => selectOption({ kind: "preset", item })}
                  >
                    <span>{item.category_name}</span>
                    <small>推荐</small>
                  </button>
                );
              })}
            </>
          )}

          {canCreateCustom && (
            <button
              type="button"
              role="option"
              aria-selected={false}
              className={`cat-combobox-opt create ${
                flatOptions.findIndex((o) => o.kind === "create") === activeIndex
                  ? "highlighted"
                  : ""
              }`}
              onClick={() =>
                selectOption({ kind: "create", label: normalizedQuery })
              }
            >
              <span>＋ 使用新分类「{normalizedQuery}」</span>
            </button>
          )}

          {flatOptions.length === 0 && (
            <div className="cat-combobox-empty">
              {lowerQuery === "all"
                ? '"all" 为系统保留筛选词，请换一个分类名'
                : "输入自定义分类名后回车即可创建"}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
