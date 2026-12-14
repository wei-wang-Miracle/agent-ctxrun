import { describe, expect, it } from "vitest";
import {
  buildConfirmationControlPayload,
  formatAuthorizedToolTokens,
} from "../src/tool-hub/api";

describe("ToolHub helpers", () => {
  it("deduplicates and prefixes authorized tool ids with tool:", () => {
    expect(formatAuthorizedToolTokens(["tool_a", "tool_b", "tool_a", ""])).toEqual([
      "tool:tool_a",
      "tool:tool_b",
    ]);
  });

  it("pairs resume with operation id and decision", () => {
    expect(buildConfirmationControlPayload("req-1", "op-1", "approve")).toEqual({
      request_id: "req-1",
      action: "resume",
      confirm_operation_id: "op-1",
      confirm_decision: "approve",
    });
  });
});
