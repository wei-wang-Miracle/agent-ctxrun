import { describe, expect, it } from "vitest";
import {
  executionDisplay,
  mergePendingFile,
  pollUntilEnded,
  requestId,
  sessionDotClass,
  workspaceKey,
} from "../src/state/execution";
import type { Execution, InputFile } from "../src/api/client";

const execution = (state: Execution["state"], outcome: Execution["outcome"] = null) =>
  ({ execution_id: "e", state, outcome }) as Execution;

describe("执行状态", () => {
  it("轮询经过 paused 并到终态才收敛", async () => {
    let reads = 0;
    const seen: string[] = [];
    await pollUntilEnded(
      async () => [
        execution(++reads === 1 ? "running" : reads === 2 ? "paused" : "ended", reads >= 3 ? "complete" : null),
      ],
      (rows) => seen.push(rows[0].state),
      new AbortController().signal,
      async () => {},
    );
    expect(seen).toEqual(["running", "paused", "ended"]);
    expect(reads).toBe(3);
  });

  it("准确区分 paused/incomplete/canceled/failed/complete 文案与圆点，不误标为已完成", () => {
    expect(executionDisplay(execution("paused", null))).toEqual({
      label: "已暂停",
      badge: "PAUSED",
      tone: "paused",
    });
    expect(executionDisplay(execution("ended", "incomplete"))).toEqual({
      label: "阶段未完",
      badge: "INCOMPLETE",
      tone: "paused",
    });
    expect(executionDisplay(execution("ended", "canceled"))).toEqual({
      label: "已取消",
      badge: "CANCELED",
      tone: "failed",
    });
    expect(executionDisplay(execution("ended", "failed"))).toEqual({
      label: "已拦截",
      badge: "FAILED",
      tone: "failed",
    });
    expect(executionDisplay(execution("ended", "complete"))).toEqual({
      label: "已完成",
      badge: "COMPLETE",
      tone: "complete",
    });
    expect(sessionDotClass({ state: "paused", outcome: null })).toBe("mini-dot paused");
    expect(sessionDotClass({ state: "ended", outcome: "incomplete" })).toBe("mini-dot paused");
    expect(sessionDotClass({ state: "ended", outcome: "canceled" })).toBe("mini-dot failed");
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
