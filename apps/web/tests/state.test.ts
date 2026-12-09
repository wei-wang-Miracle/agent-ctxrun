import { describe, expect, it } from "vitest";
import {
  mergePendingFile,
  pollUntilEnded,
  requestId,
  workspaceKey,
} from "../src/state/execution";
import type { Execution, InputFile } from "../src/api/client";

const execution = (state: "running" | "ended") =>
  ({ execution_id: "e", state }) as Execution;

describe("执行状态", () => {
  it("轮询到终态即收敛", async () => {
    let reads = 0;
    const seen: string[] = [];
    await pollUntilEnded(
      async () => [execution(++reads === 1 ? "running" : "ended")],
      (rows) => seen.push(rows[0].state),
      new AbortController().signal,
      async () => {},
    );
    expect(seen).toEqual(["running", "ended"]);
    expect(reads).toBe(2);
  });
  it("用户切换后取消的请求不会发布过期结果", async () => {
    const controller = new AbortController();
    let published = false;
    await pollUntilEnded(
      async () => {
        controller.abort();
        return [execution("ended")];
      },
      () => {
        published = true;
      },
      controller.signal,
    );
    expect(published).toBe(false);
    expect(workspaceKey("alice")).not.toBe(workspaceKey("bob"));
  });
  it("自定义及复用请求号保持稳定，空值生成新号", () => {
    expect(requestId(" previous ", () => "new")).toBe("previous");
    expect(requestId("", () => "new")).toBe("new");
  });
  it("同内容 file_id 重复上传按最新元数据去重", () => {
    const first: InputFile = {
      file_id: "sha_1",
      filename: "a.csv",
      size_bytes: 22,
      sha256: "sha_1",
      object_key: "inputs/sha_1",
    };
    const other: InputFile = {
      file_id: "sha_2",
      filename: "b.csv",
      size_bytes: 16,
      sha256: "sha_2",
      object_key: "inputs/sha_2",
    };
    const reuploaded: InputFile = {
      ...first,
      filename: "a_copy.csv",
    };
    const merged = mergePendingFile([first, other], reuploaded);
    expect(merged.map((item) => item.file_id)).toEqual(["sha_2", "sha_1"]);
    expect(merged.find((item) => item.file_id === "sha_1")?.filename).toBe(
      "a_copy.csv",
    );
  });
});
