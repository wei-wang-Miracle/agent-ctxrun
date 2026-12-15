/** Skill 发布抽屉：同时支持 ZIP 直接上传与本地 Skill 文件夹自动打包上传。 */
import { useEffect, useRef, useState, type FormEvent } from "react";
import { api } from "../api/client";
import {
  CategoryCombobox,
  PRESET_CAPABILITY_CATEGORIES,
} from "../components/CategoryCombobox";
import {
  VISIBILITY_LABELS,
  buildZipFromFolderFiles,
  formatBytes,
  sha256Hex,
  type SkillCategoryItem,
  type SkillVisibility,
} from "./types";

export function PublishModal({
  open,
  categories,
  onClose,
  onPublished,
}: {
  open: boolean;
  categories: SkillCategoryItem[];
  onClose: () => void;
  onPublished: (skillId: string) => void;
}) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const [sourceMode, setSourceMode] = useState<"zip" | "folder">("zip");
  const [zipFile, setZipFile] = useState<File | null>(null);
  const [folderSummary, setFolderSummary] = useState("");
  const [version, setVersion] = useState("1.0.0");
  const [visibility, setVisibility] = useState<SkillVisibility>("public");
  const [displayName, setDisplayName] = useState("");
  const [shortDesc, setShortDesc] = useState("");
  const [categoryId, setCategoryId] = useState("");
  const [tags, setTags] = useState("");
  const [changelog, setChangelog] = useState("");
  const [force, setForce] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    const dialog = dialogRef.current;
    if (open && !dialog?.open) dialog?.showModal();
    if (!open && dialog?.open) dialog.close();
  }, [open]);

  function resetForm() {
    setZipFile(null);
    setFolderSummary("");
    setVersion("1.0.0");
    setVisibility("public");
    setDisplayName("");
    setShortDesc("");
    setCategoryId("");
    setTags("");
    setChangelog("");
    setForce(false);
    setError("");
  }

  async function handleFolderSelect(files: FileList | null) {
    if (!files?.length) return;
    setError("");
    try {
      const built = await buildZipFromFolderFiles(Array.from(files));
      setZipFile(built.zipFile);
      if (built.detectedName && !displayName) {
        setDisplayName(built.detectedName);
      }
      setFolderSummary(
        `已自动打包 ${built.fileCount} 个文件为 ${built.zipFile.name}（${formatBytes(built.zipFile.size)}）`,
      );
    } catch (reason) {
      setZipFile(null);
      setFolderSummary("");
      setError(reason instanceof Error ? reason.message : "打包目录失败");
    }
  }

  async function handleSubmit(event: FormEvent) {
    event.preventDefault();
    if (!zipFile) {
      setError("请先选择技能 ZIP 包或本地 Skill 文件夹");
      return;
    }
    setBusy(true);
    setError("");
    try {
      const bytes = new Uint8Array(await zipFile.arrayBuffer());
      const checksum = await sha256Hex(bytes);

      const form = new FormData();
      form.append("file", zipFile);
      form.append("version", version.trim());
      form.append("visibility", visibility);
      if (displayName.trim()) form.append("display_name", displayName.trim());
      if (shortDesc.trim()) form.append("short_desc", shortDesc.trim());
      if (categoryId.trim()) form.append("category_id", categoryId.trim());
      if (tags.trim()) form.append("tags", tags.trim());
      if (changelog.trim()) form.append("changelog", changelog.trim());
      if (force) form.append("force", "true");

      const published = await api<{ skill_id: string }>("/skills", {
        method: "POST",
        body: form,
        headers: checksum ? { "X-Checksum-SHA256": checksum } : undefined,
      });
      resetForm();
      onPublished(published.skill_id);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "发布失败");
    } finally {
      setBusy(false);
    }
  }

  return (
    <dialog
      ref={dialogRef}
      className="market-drawer"
      aria-labelledby="publish-drawer-title"
      onCancel={(event) => {
        event.preventDefault();
        if (!busy) onClose();
      }}
      onClick={(event) => {
        if (event.target === event.currentTarget && !busy) onClose();
      }}
    >
      <section className="drawer-body">
        <header className="drawer-header">
          <div>
            <h2 id="publish-drawer-title">发布 Skill 资产</h2>
            <p className="muted">校验 SKILL.md 与 ZIP 安全边界后存入共享仓库</p>
          </div>
          <button
            type="button"
            className="icon-close"
            aria-label="关闭发布面板"
            disabled={busy}
            onClick={onClose}
          >
            ×
          </button>
        </header>

        <div className="mode-switch" role="tablist" aria-label="上传方式">
          <button
            type="button"
            className={sourceMode === "zip" ? "active" : ""}
            onClick={() => {
              setSourceMode("zip");
              setZipFile(null);
              setFolderSummary("");
              setError("");
            }}
          >
            上传 .zip 压缩包
          </button>
          <button
            type="button"
            className={sourceMode === "folder" ? "active" : ""}
            onClick={() => {
              setSourceMode("folder");
              setZipFile(null);
              setFolderSummary("");
              setError("");
            }}
          >
            选择本地文件夹自动打包
          </button>
        </div>

        <form className="skill-publish-form" onSubmit={(e) => void handleSubmit(e)}>
          {sourceMode === "zip" ? (
            <label>
              <span>技能压缩包（须包含 SKILL.md，最大 16 MiB）</span>
              <input
                name="skill_zip"
                type="file"
                accept=".zip,application/zip"
                required={!zipFile}
                onChange={(e) => {
                  const picked = e.currentTarget.files?.[0] ?? null;
                  setZipFile(picked);
                  setFolderSummary(
                    picked ? `已选文件：${picked.name}（${formatBytes(picked.size)}）` : "",
                  );
                }}
              />
            </label>
          ) : (
            <label>
              <span>本地 Skill 文件夹（根目录含 SKILL.md，自动忽略 .git/.venv）</span>
              <input
                name="skill_folder"
                type="file"
                webkitdirectory=""
                multiple
                onChange={(e) => void handleFolderSelect(e.currentTarget.files)}
              />
            </label>
          )}
          {folderSummary && <p className="upload-hint">{folderSummary}</p>}

          <div className="form-grid-2">
            <label>
              <span>语义版本号（x.y.z）*</span>
              <input
                name="version"
                value={version}
                onChange={(e) => setVersion(e.target.value)}
                placeholder="1.0.0"
                required
              />
            </label>
            <label>
              <span>可见性（初次发布生效）</span>
              <select
                name="visibility"
                value={visibility}
                onChange={(e) => setVisibility(e.target.value as SkillVisibility)}
              >
                {Object.entries(VISIBILITY_LABELS).map(([val, label]) => (
                  <option key={val} value={val}>
                    {label}
                  </option>
                ))}
              </select>
            </label>
          </div>

          <div className="form-grid-2">
            <label>
              <span>展示标题（可选，默认取 SKILL.md name）</span>
              <input
                name="display_name"
                value={displayName}
                onChange={(e) => setDisplayName(e.target.value)}
                placeholder="例如：代码架构审查助手"
                maxLength={128}
              />
            </label>
            <label>
              <span>所属分类（可选、可自定义，覆盖 SKILL.md）</span>
              <CategoryCombobox
                allowEmpty
                emptyLabel="自动读取 SKILL.md / 默认"
                value={categoryId}
                onChange={setCategoryId}
                categories={categories}
                presets={PRESET_CAPABILITY_CATEGORIES}
                placeholder="自动读取或输入新分类..."
                ariaLabel="技能所属分类"
              />
            </label>
          </div>

          <label>
            <span>简短摘要（可选，默认读取 SKILL.md description）</span>
            <input
              name="short_desc"
              value={shortDesc}
              onChange={(e) => setShortDesc(e.target.value)}
              placeholder="一句话说明这个技能解决什么问题"
              maxLength={1024}
            />
          </label>

          <label>
            <span>标签（逗号分隔，可选覆盖 SKILL.md tags）</span>
            <input
              name="tags"
              value={tags}
              onChange={(e) => setTags(e.target.value)}
              placeholder="python, code-review, fastapi"
            />
          </label>

          <label>
            <span>本次更新日志（changelog）</span>
            <textarea
              name="changelog"
              rows={2}
              value={changelog}
              onChange={(e) => setChangelog(e.target.value)}
              placeholder="记录本版本新增能力或修复内容..."
            />
          </label>

          <label className="checkbox-inline">
            <input
              type="checkbox"
              checked={force}
              onChange={(e) => setForce(e.target.checked)}
            />
            <span>若同版本号已存在且内容变化，强制覆盖该版本</span>
          </label>

          {error && <p role="alert" className="hub-error">{error}</p>}

          <div className="drawer-actions">
            <button type="button" className="btn-ghost" disabled={busy} onClick={onClose}>
              取消
            </button>
            <button type="submit" className="btn-primary" disabled={busy}>
              {busy ? "校验并发布中..." : "发布版本"}
            </button>
          </div>
        </form>
      </section>
    </dialog>
  );
}
