import { describe, expect, it } from "vitest";
import {
  buildConfirmationControlPayload,
  buildDefaultSchemaAndBindings,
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

  it("derives valid skill-hub schema and path bindings from url template", () => {
    expect(
      buildDefaultSchemaAndBindings("https://api.example.com/v1/orders/{order_id}/items/{item_id}"),
    ).toEqual({
      parameters_schema_json: {
        type: "object",
        properties: {
          order_id: { type: "string" },
          item_id: { type: "string" },
        },
        required: ["order_id", "item_id"],
      },
      param_bindings_json: {
        order_id: "path",
        item_id: "path",
      },
    });
    expect(buildDefaultSchemaAndBindings("https://api.example.com/v1/health")).toEqual({
      parameters_schema_json: { type: "object", properties: {} },
      param_bindings_json: {},
    });
  });
});
