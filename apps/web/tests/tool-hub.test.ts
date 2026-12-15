import { describe, expect, it } from "vitest";
import {
  buildConfirmationControlPayload,
  buildDefaultSchemaAndBindings,
  buildDefaultTestArgs,
  buildToolParamRows,
  compileToolSchemaAndBindings,
  extractPathPlaceholders,
  extractUrlHost,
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

  it("extracts host and ordered path placeholders safely", () => {
    expect(
      extractUrlHost("https://ai.cnht.com.cn/api/open/kb/{kb_id}/files"),
    ).toBe("ai.cnht.com.cn");
    expect(extractUrlHost("not-a-url")).toBe("未识别域名");
    expect(
      extractPathPlaceholders(
        "https://api.example.com/{org_id}/repos/{repo_id}/{org_id}",
      ),
    ).toEqual(["org_id", "repo_id"]);
  });

  it("round-trips structured parameter rows to strict JSON Schema and bindings", () => {
    const compiled = compileToolSchemaAndBindings([
      {
        name: "kb_id",
        location: "path",
        type: "string",
        required: true,
        description: "知识库 ID",
      },
      {
        name: "top_k",
        location: "body",
        type: "integer",
        required: false,
        description: "召回条数",
      },
    ]);
    expect(compiled).toEqual({
      parameters_schema_json: {
        type: "object",
        properties: {
          kb_id: { type: "string", description: "知识库 ID" },
          top_k: { type: "integer", description: "召回条数" },
        },
        required: ["kb_id"],
        additionalProperties: false,
      },
      param_bindings_json: {
        kb_id: "path",
        top_k: "body",
      },
    });

    const rows = buildToolParamRows(
      compiled.parameters_schema_json,
      compiled.param_bindings_json,
    );
    expect(rows).toHaveLength(2);
    expect(rows[0]).toMatchObject({
      name: "kb_id",
      location: "path",
      type: "string",
      required: true,
      description: "知识库 ID",
    });

    expect(
      buildDefaultTestArgs(
        compiled.parameters_schema_json,
        compiled.param_bindings_json,
      ),
    ).toEqual({ kb_id: "" });
  });
});
