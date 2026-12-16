import { describe, expect, it } from "vitest";
import { tokenToVarEntries, tokenVarName } from "../src/theme/tokenVars";

/**
 * token → --ant-* 的换算契约：长度类补 px，比例类（行高/字重/透明度…）必须保持无单位。
 * 首屏大标题用 var(--ant-line-height-heading2)，这条一旦被补成 px，30px 的标题就会塌成 1.27px 的行盒。
 */

const asMap = (token: object): Map<string, string> => new Map(tokenToVarEntries(token));

describe("token 展开成 --ant-* 变量", () => {
  it("camelCase 一律转 kebab-case", () => {
    expect(tokenVarName("paddingSM")).toBe("--ant-padding-sm");
    expect(tokenVarName("lineHeightHeading2")).toBe("--ant-line-height-heading2");
  });

  it("行高（含标题行高）保持无单位，尺寸类补 px", () => {
    const vars = asMap({
      lineHeight: 1.5714,
      lineHeightHeading2: 1.2667,
      fontSizeHeading2: 30,
      padding: 16,
      borderRadius: 6,
      colorText: "rgba(0, 0, 0, 0.88)",
    });

    expect(vars.get("--ant-line-height")).toBe("1.5714");
    expect(vars.get("--ant-line-height-heading2")).toBe("1.2667");
    expect(vars.get("--ant-font-size-heading2")).toBe("30px");
    expect(vars.get("--ant-padding")).toBe("16px");
    expect(vars.get("--ant-border-radius")).toBe("6px");
    expect(vars.get("--ant-color-text")).toBe("rgba(0, 0, 0, 0.88)");
  });

  it("空值不落成空变量（宁可缺变量，也不要覆盖成空串）", () => {
    const vars = asMap({ colorPrimary: "", colorLink: undefined, zIndexPopupBase: 1000 });
    expect(vars.has("--ant-color-primary")).toBe(false);
    expect(vars.has("--ant-color-link")).toBe(false);
    expect(vars.get("--ant-z-index-popup-base")).toBe("1000");
  });
});
