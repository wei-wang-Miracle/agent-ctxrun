import { describe, expect, it } from "vitest";
import {
  buildZipFromFolderFiles,
  formatSkillVersionLabel,
  sha256Hex,
} from "../src/skill-hub/types";

describe("Skill Hub 前端工具", () => {
  it("版本号统一格式化显示", () => {
    expect(formatSkillVersionLabel("1.0.0")).toBe("v1.0.0");
    expect(formatSkillVersionLabel("v2.1.3")).toBe("v2.1.3");
    expect(formatSkillVersionLabel("")).toBe("-");
  });

  it("目录直传可自动识别 SKILL.md 并打包为合法 ZIP", async () => {
    const skillMd = new File(
      ["---\nname: local-pack\ndescription: 浏览器自动打包\n---\n\n# Local\n"],
      "SKILL.md",
      { type: "text/markdown" },
    );
    Object.defineProperty(skillMd, "webkitRelativePath", {
      value: "my-folder/SKILL.md",
    });

    const helper = new File(["print(42)\n"], "run.py", { type: "text/plain" });
    Object.defineProperty(helper, "webkitRelativePath", {
      value: "my-folder/scripts/run.py",
    });

    const ignored = new File(["secret"], ".env", { type: "text/plain" });
    Object.defineProperty(ignored, "webkitRelativePath", {
      value: "my-folder/.env",
    });

    const built = await buildZipFromFolderFiles([skillMd, helper, ignored]);
    expect(built.detectedName).toBe("local-pack");
    expect(built.fileCount).toBe(2);
    expect(built.zipFile.name).toBe("local-pack.zip");

    const raw = new Uint8Array(await built.zipFile.arrayBuffer());
    // PK\x03\x04 ZIP 魔数与 SHA-256 摘要长度校验
    expect(raw[0]).toBe(0x50);
    expect(raw[1]).toBe(0x4b);
    const hex = await sha256Hex(raw);
    expect(hex).toMatch(/^[0-9a-f]{64}$/);
  });
});
