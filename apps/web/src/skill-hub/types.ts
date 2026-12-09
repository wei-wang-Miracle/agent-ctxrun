/** Skill Hub 前端类型定义、接口调用封装与浏览器端文件夹自动打 ZIP / SHA-256 工具。 */
import { api } from "../api/client";

export type SkillVisibility = "public" | "protected" | "private";
export type SkillScope = "market" | "mine" | "starred" | "liked" | "group";
export type SkillSortField =
  | "hot_score"
  | "update_time"
  | "install_count"
  | "like_count"
  | "star_count";

export const VISIBILITY_LABELS: Record<SkillVisibility, string> = {
  public: "公开",
  protected: "受保护",
  private: "私有",
};

export interface SkillCategoryItem {
  category_id: string;
  category_name: string;
  count: number;
}

export interface SkillTagItem {
  tag: string;
  count: number;
}

export interface SkillCatalogItem {
  skill_id: string;
  name: string;
  display_name: string;
  short_desc: string;
  owner_user_id: string;
  category_id: string;
  category_name: string;
  tags: string[];
  visibility: SkillVisibility;
  latest_version: string | null;
  public_latest_version: string | null;
  active_version: string | null;
  all_versions: string[];
  available_versions: string[];
  view_count: number;
  install_count: number;
  like_count: number;
  star_count: number;
  hot_score: number;
  is_official: boolean;
  is_liked: boolean;
  is_starred: boolean;
  manageable: boolean;
  downloadable: boolean;
  access_source: string | null;
  created_at: string;
  updated_at: string;
}

export interface SkillCatalogPage {
  items: SkillCatalogItem[];
  total: number;
  page: number;
  page_size: number;
}

export interface SkillVersionDetail {
  version_id: string;
  version: string;
  description: string;
  changelog: string;
  sha256: string;
  size_bytes: number;
  has_icon: boolean;
  file_count: number;
  is_available: boolean;
  downloadable: boolean;
  skill_markdown: string;
  readme_markdown: string;
  created_at: string;
}

export interface SkillDetail {
  skill_id: string;
  name: string;
  display_name: string;
  short_desc: string;
  owner_user_id: string;
  category_id: string;
  category_name: string;
  tags: string[];
  visibility: SkillVisibility;
  latest_version: string | null;
  public_latest_version: string | null;
  view_count: number;
  install_count: number;
  like_count: number;
  star_count: number;
  hot_score: number;
  is_official: boolean;
  is_liked: boolean;
  is_starred: boolean;
  manageable: boolean;
  can_download: boolean;
  access_source: string | null;
  created_at: string;
  updated_at: string;
  versions: SkillVersionDetail[];
}

export interface ArchiveFileEntry {
  path: string;
  size_bytes: number;
  is_text: boolean;
}

export interface ArchiveFilesResponse {
  skill_id: string;
  version: string;
  files: ArchiveFileEntry[];
  selected_path: string | null;
  content: string | null;
  truncated: boolean;
}

export interface GroupItem {
  group_id: string;
  name: string;
  description: string;
  owner_user_id: string;
  visibility: "listed" | "private";
  member_count: number;
  skill_count: number;
  viewer_role: "owner" | "member" | null;
  join_request_status: string | null;
  created_at: string;
  updated_at: string;
}

export interface GroupMemberItem {
  group_id: string;
  user_id: string;
  role: "owner" | "member";
  created_at: string;
  updated_at: string;
}

export interface GroupJoinRequestItem {
  request_id: string;
  group_id: string;
  user_id: string;
  message: string;
  status: "pending" | "approved" | "rejected";
  operator_user_id: string | null;
  created_at: string;
  updated_at: string;
}

export interface GroupGrantItem {
  group_id: string;
  skill_id: string;
  status: "pending" | "approved" | "rejected";
  requested_by_user_id: string;
  operator_user_id: string | null;
  name: string;
  display_name: string;
  owner_user_id: string;
  visibility: SkillVisibility;
  latest_version: string | null;
  updated_at: string;
}

export interface GrantableSkillItem {
  skill_id: string;
  name: string;
  display_name: string;
  visibility: SkillVisibility;
  latest_version: string | null;
  grant_status: string | null;
}

export function skillDownloadUrl(skillId: string, version: string): string {
  return `/api/skills/${encodeURIComponent(skillId)}/versions/${encodeURIComponent(version)}/download`;
}

export function formatSkillVersionLabel(version: string | null | undefined): string {
  const clean = (version || "").trim();
  if (!clean) return "-";
  return clean.startsWith("v") ? clean : `v${clean}`;
}

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MiB`;
}

/** 构造查询参数并调用 Skill Hub 列表接口。 */
export function fetchSkillCatalog(params: {
  scope: SkillScope;
  groupId?: string;
  categoryId?: string;
  visibility?: string;
  searchKeyword?: string;
  tags?: string[];
  orderBy?: SkillSortField;
  page?: number;
  pageSize?: number;
}): Promise<SkillCatalogPage> {
  const query = new URLSearchParams();
  query.set("scope", params.scope);
  if (params.groupId) query.set("group_id", params.groupId);
  if (params.categoryId && params.categoryId !== "all") {
    query.set("category_id", params.categoryId);
  }
  if (params.visibility) query.set("visibility", params.visibility);
  if (params.searchKeyword?.trim()) {
    query.set("search_keyword", params.searchKeyword.trim());
  }
  if (params.tags?.length) query.set("tags", params.tags.join(","));
  if (params.orderBy) query.set("order_by", params.orderBy);
  query.set("page", String(params.page ?? 1));
  query.set("page_size", String(params.pageSize ?? 12));
  return api<SkillCatalogPage>(`/skills?${query.toString()}`);
}

/** 计算二进制数据的 SHA-256 十六进制摘要（优先调用浏览器原生 WebCrypto）。 */
export async function sha256Hex(bytes: Uint8Array): Promise<string> {
  if (typeof crypto !== "undefined" && crypto.subtle) {
    const copied = new Uint8Array(bytes.byteLength);
    copied.set(bytes);
    const digest = await crypto.subtle.digest("SHA-256", copied.buffer);
    return Array.from(new Uint8Array(digest))
      .map((item) => item.toString(16).padStart(2, "0"))
      .join("");
  }
  return "";
}

const CRC32_TABLE = (() => {
  const table = new Uint32Array(256);
  for (let i = 0; i < 256; i++) {
    let c = i;
    for (let j = 0; j < 8; j++) {
      c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    }
    table[i] = c >>> 0;
  }
  return table;
})();

function crc32(bytes: Uint8Array): number {
  let crc = 0xffffffff;
  for (let i = 0; i < bytes.length; i++) {
    crc = CRC32_TABLE[(crc ^ bytes[i]) & 0xff] ^ (crc >>> 8);
  }
  return (crc ^ 0xffffffff) >>> 0;
}

const IGNORED_SEGMENTS = new Set([
  ".git",
  ".venv",
  "venv",
  "__pycache__",
  "node_modules",
  ".DS_Store",
  "__MACOSX",
]);

function extractFrontmatterName(skillMd: string): string | null {
  const lines = skillMd.replace(/^\uFEFF/, "").split(/\r?\n/);
  if (lines[0]?.trim() !== "---") return null;
  for (let i = 1; i < lines.length; i++) {
    if (lines[i].trim() === "---") break;
    const match = lines[i].match(/^name\s*:\s*['"]?([a-z0-9-]+)['"]?\s*$/);
    if (match) return match[1];
  }
  return null;
}

/**
 * 将本地文件夹选择的 File 列表打包为无加密标准 UTF-8 ZIP 归档。
 * 自动忽略 .git / .venv / __pycache__，并根据 SKILL.md 中的 name 对齐外层目录名。
 */
export async function buildZipFromFolderFiles(fileList: File[]): Promise<{
  zipFile: File;
  fileCount: number;
  detectedName: string | null;
}> {
  const cleanedEntries: Array<{ relPath: string; file: File }> = [];
  for (const file of fileList) {
    const rawRel = (file.webkitRelativePath || file.name).replace(/\\/g, "/");
    const segments = rawRel.split("/").filter(Boolean);
    const inner = segments.length > 1 ? segments.slice(1) : segments;
    if (!inner.length || inner.some((seg) => IGNORED_SEGMENTS.has(seg) || seg.startsWith("."))) {
      continue;
    }
    cleanedEntries.push({ relPath: inner.join("/"), file });
  }

  const skillEntry = cleanedEntries.find((item) => item.relPath === "SKILL.md");
  if (!skillEntry) {
    throw new Error("所选文件夹根目录缺少核心 SKILL.md 文件");
  }
  const skillText = await skillEntry.file.text();
  const detectedName = extractFrontmatterName(skillText);
  const rootPrefix = detectedName ? `${detectedName}/` : "";

  const encoder = new TextEncoder();
  const localParts: Uint8Array[] = [];
  const centralParts: Uint8Array[] = [];
  let offset = 0;

  for (const item of cleanedEntries) {
    const data = new Uint8Array(await item.file.arrayBuffer());
    const nameBytes = encoder.encode(rootPrefix + item.relPath);
    const sum = crc32(data);

    // Local File Header (30 bytes + filename)
    const localHeader = new Uint8Array(30 + nameBytes.length);
    const lv = new DataView(localHeader.buffer);
    lv.setUint32(0, 0x04034b50, true);
    lv.setUint16(4, 20, true);
    lv.setUint16(6, 0x0800, true); // UTF-8 文件名标记
    lv.setUint16(8, 0, true); // STORE
    lv.setUint32(14, sum, true);
    lv.setUint32(18, data.length, true);
    lv.setUint32(22, data.length, true);
    lv.setUint16(26, nameBytes.length, true);
    localHeader.set(nameBytes, 30);

    // Central Directory Header (46 bytes + filename)
    const central = new Uint8Array(46 + nameBytes.length);
    const cv = new DataView(central.buffer);
    cv.setUint32(0, 0x02014b50, true);
    cv.setUint16(4, 20, true);
    cv.setUint16(6, 20, true);
    cv.setUint16(8, 0x0800, true);
    cv.setUint16(10, 0, true);
    cv.setUint32(16, sum, true);
    cv.setUint32(20, data.length, true);
    cv.setUint32(24, data.length, true);
    cv.setUint16(28, nameBytes.length, true);
    cv.setUint32(38, 0o100644 << 16, true);
    cv.setUint32(42, offset, true);
    central.set(nameBytes, 46);

    localParts.push(localHeader, data);
    centralParts.push(central);
    offset += localHeader.length + data.length;
  }

  const centralSize = centralParts.reduce((acc, part) => acc + part.length, 0);
  const eocd = new Uint8Array(22);
  const ev = new DataView(eocd.buffer);
  ev.setUint32(0, 0x06054b50, true);
  ev.setUint16(8, cleanedEntries.length, true);
  ev.setUint16(10, cleanedEntries.length, true);
  ev.setUint32(12, centralSize, true);
  ev.setUint32(16, offset, true);

  const totalSize = offset + centralSize + eocd.length;
  const archiveBytes = new Uint8Array(totalSize);
  let cursor = 0;
  for (const part of [...localParts, ...centralParts, eocd]) {
    archiveBytes.set(part, cursor);
    cursor += part.length;
  }

  const zipName = `${detectedName || "skill-package"}.zip`;
  return {
    zipFile: new File([archiveBytes], zipName, { type: "application/zip" }),
    fileCount: cleanedEntries.length,
    detectedName,
  };
}
