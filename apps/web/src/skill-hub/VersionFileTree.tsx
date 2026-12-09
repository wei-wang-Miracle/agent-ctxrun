/** 迁移自 upstream versionFileTree.ts 的包内目录树组织与在线文件选择视图。 */
import { useMemo, useState } from "react";
import { formatBytes, type ArchiveFileEntry } from "./types";

interface TreeNode {
  name: string;
  path: string;
  kind: "dir" | "file";
  size?: number;
  isText?: boolean;
  children: TreeNode[];
}

function buildTree(entries: ArchiveFileEntry[]): TreeNode[] {
  const roots: TreeNode[] = [];
  const dirMap = new Map<string, TreeNode>();

  for (const entry of entries) {
    const parts = entry.path.split("/").filter(Boolean);
    let parentChildren = roots;
    let prefix = "";
    for (let i = 0; i < parts.length; i++) {
      const part = parts[i];
      prefix = prefix ? `${prefix}/${part}` : part;
      const isFile = i === parts.length - 1;
      if (isFile) {
        parentChildren.push({
          name: part,
          path: entry.path,
          kind: "file",
          size: entry.size_bytes,
          isText: entry.is_text,
          children: [],
        });
      } else {
        let dir = dirMap.get(prefix);
        if (!dir) {
          dir = { name: part, path: prefix, kind: "dir", children: [] };
          dirMap.set(prefix, dir);
          parentChildren.push(dir);
        }
        parentChildren = dir.children;
      }
    }
  }

  function sortNodes(nodes: TreeNode[]) {
    nodes.sort((a, b) => {
      if (a.kind !== b.kind) return a.kind === "dir" ? -1 : 1;
      return a.name.localeCompare(b.name, undefined, { sensitivity: "base" });
    });
    for (const node of nodes) {
      if (node.children.length) sortNodes(node.children);
    }
  }
  sortNodes(roots);
  return roots;
}

function TreeBranch({
  nodes,
  depth,
  selectedPath,
  onSelect,
}: {
  nodes: TreeNode[];
  depth: number;
  selectedPath: string | null;
  onSelect: (path: string) => void;
}) {
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});
  return (
    <ul className="tree-list" style={{ paddingLeft: depth ? 14 : 0 }}>
      {nodes.map((node) => {
        if (node.kind === "dir") {
          const isClosed = Boolean(collapsed[node.path]);
          return (
            <li key={node.path}>
              <button
                type="button"
                className="tree-node tree-dir"
                onClick={() =>
                  setCollapsed((prev) => ({ ...prev, [node.path]: !prev[node.path] }))
                }
              >
                <span>{isClosed ? "▸" : "▾"} 📁 {node.name}</span>
              </button>
              {!isClosed && (
                <TreeBranch
                  nodes={node.children}
                  depth={depth + 1}
                  selectedPath={selectedPath}
                  onSelect={onSelect}
                />
              )}
            </li>
          );
        }
        const active = selectedPath === node.path;
        return (
          <li key={node.path}>
            <button
              type="button"
              className={`tree-node tree-file ${active ? "active" : ""}`}
              onClick={() => onSelect(node.path)}
            >
              <span>📄 {node.name}</span>
              <small>{formatBytes(node.size ?? 0)}</small>
            </button>
          </li>
        );
      })}
    </ul>
  );
}

/** 展示版本包文件目录树，点击文件触发服务端按需安全预览。 */
export function VersionFileTree({
  files,
  selectedPath,
  onSelect,
}: {
  files: ArchiveFileEntry[];
  selectedPath: string | null;
  onSelect: (path: string) => void;
}) {
  const tree = useMemo(() => buildTree(files), [files]);
  if (!files.length) {
    return <p className="muted">压缩包内没有可展示文件。</p>;
  }
  return (
    <TreeBranch nodes={tree} depth={0} selectedPath={selectedPath} onSelect={onSelect} />
  );
}
