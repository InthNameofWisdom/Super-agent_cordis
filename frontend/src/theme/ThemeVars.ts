import { theme } from "ant-design-vue";
import { defineComponent, watchEffect } from "vue";
import { applyTokenVars } from "./tokenVars";

/** 无 DOM 输出的主题桥：把当前 ConfigProvider 的 token 落到 :root 的 --ant-* 变量上。 */
export default defineComponent({
  name: "ThemeVars",
  setup() {
    const { token } = theme.useToken();
    watchEffect(() => applyTokenVars(token.value, document.documentElement.style));
    return () => null;
  },
});
