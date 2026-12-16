import { theme } from "ant-design-vue";

/**
 * 主题定制只走 ConfigProvider（这里由 XProvider 转交）：算法用 antd 预设的 defaultAlgorithm，
 * 字体回落系统栈（刻意不含 Inter/Roboto），不写任何自创色值。
 *
 * 不写死类型注解：XProvider 的 theme 声明为带索引签名的宽松结构，
 * 对象字面量推断出的类型才同时满足 ConfigProvider 的 ThemeConfig 与它。
 */
export const appTheme = {
  algorithm: theme.defaultAlgorithm,
  token: {
    fontFamily:
      "system-ui, -apple-system, 'Segoe UI', 'PingFang SC', 'Microsoft YaHei', 'Helvetica Neue', sans-serif",
  },
};
