// @vitest-environment happy-dom
import { flushPromises, mount } from "@vue/test-utils";
import { describe, expect, it, vi } from "vitest";
import MessageText from "../src/components/MessageText.vue";

/**
 * ComfyUI 产物预览：对话里的 `/media/{sid}/comfy_out/...` 直接内嵌成 <img>/<video>。
 * 只认同源 /media 路径 —— 外链永不内嵌；代码块/行内 code 里的路径不动。
 */

const PNG = "/media/s-1/comfy_out/x.png";
const MP4 = "/media/s-1/comfy_out/x.mp4";

describe("/media 图片预览", () => {
  it("Markdown 图片语法 → <img src> 正确，且点了能新标签打开", () => {
    const wrapper = mount(MessageText, { props: { text: `看这张：![海报](${PNG})` } });

    const img = wrapper.find("img");
    expect(img.exists()).toBe(true);
    expect(img.attributes("src")).toBe(PNG);
    expect(img.attributes("alt")).toBe("海报");

    const link = wrapper.find("a.media");
    expect(link.exists()).toBe(true);
    expect(link.attributes("href")).toBe(PNG);
    expect(link.attributes("target")).toBe("_blank");
    expect(link.attributes("rel")).toContain("noopener");
    // 正文文字仍在
    expect(wrapper.text()).toContain("看这张：");
  });

  it("裸文本里的 /media/...png 也识别（工具结果里常见）", () => {
    const wrapper = mount(MessageText, {
      props: { text: `产物已落盘：${PNG}\n（点击可放大）` },
    });

    const img = wrapper.find("img");
    expect(img.exists()).toBe(true);
    expect(img.attributes("src")).toBe(PNG);
    // 裸路径不再以文字形式重复出现
    expect(wrapper.text()).not.toContain(PNG);
    expect(wrapper.text()).toContain("产物已落盘：");
    expect(wrapper.text()).toContain("（点击可放大）");
  });

  it("裸路径紧跟中文句号：只内嵌路径，句号留在正文", () => {
    const wrapper = mount(MessageText, { props: { text: `见 ${PNG}。` } });

    expect(wrapper.find("img").attributes("src")).toBe(PNG);
    expect(wrapper.text()).toContain("。");
  });

  it("真实 ComfyUI 产物命名（时间戳 + 下划线 + 前导目录）识别", () => {
    const real = "/media/s-abcdef12/comfy_out/20261225-001636_zimage_20261225-001520_00001_.png";
    const wrapper = mount(MessageText, { props: { text: `![out](${real})` } });
    expect(wrapper.find("img").attributes("src")).toBe(real);
  });
});

describe("/media 视频预览", () => {
  it("裸文本 /media/...mp4 → <video controls playsinline preload=metadata>", () => {
    const wrapper = mount(MessageText, { props: { text: `镜头一：${MP4}` } });

    const video = wrapper.find("video");
    expect(video.exists()).toBe(true);
    expect(video.attributes("src")).toBe(MP4);
    expect(video.attributes("controls")).toBeDefined();
    expect(video.attributes("playsinline")).toBeDefined();
    expect(video.attributes("preload")).toBe("metadata");
    expect(wrapper.find("img").exists()).toBe(false);
  });

  it("Markdown 链接指向 /media/...mp4 也渲染成视频；.webm 同理", () => {
    const webm = "/media/s-1/comfy_out/clip.webm";
    const wrapper = mount(MessageText, {
      props: { text: `[点我播放](${MP4})\n[备用](${webm})` },
    });

    const videos = wrapper.findAll("video");
    expect(videos.map((node) => node.attributes("src"))).toEqual([MP4, webm]);
    expect(videos.every((node) => node.attributes("controls") !== undefined)).toBe(true);
  });
});

describe("安全边界：只内嵌 /media，外链不动", () => {
  it("外链 Markdown 图片不渲染成 <img>", () => {
    const wrapper = mount(MessageText, {
      props: { text: "![a](https://evil.example/x.png)" },
    });

    expect(wrapper.find("img").exists()).toBe(false);
    expect(wrapper.find("a.media").exists()).toBe(false);
    // 原文仍在（纯文本呈现）
    expect(wrapper.text()).toContain("![a](https://evil.example/x.png)");
  });

  it("外链 mp4（裸链接与 Markdown 链接）不渲染成 <video>", () => {
    const wrapper = mount(MessageText, {
      props: { text: "https://evil.example/a.mp4\n[play](https://evil.example/b.mp4)" },
    });

    expect(wrapper.find("video").exists()).toBe(false);
    expect(wrapper.text()).toContain("https://evil.example/a.mp4");
    expect(wrapper.text()).toContain("https://evil.example/b.mp4");
  });

  it("协议相对 //evil.example/media/x.png 不当作 /media 路径", () => {
    const wrapper = mount(MessageText, { props: { text: "//evil.example/media/x.png" } });
    expect(wrapper.find("img").exists()).toBe(false);
  });
});

describe("代码不被动：代码块与行内 code 里的路径保持文字", () => {
  it("``` 代码块里的 /media/...png 不渲染成 <img> 或 <video>", () => {
    const wrapper = mount(MessageText, {
      props: { text: `示例：\n\`\`\`\n${PNG}\n${MP4}\n\`\`\`\n完毕` },
    });

    expect(wrapper.find("img").exists()).toBe(false);
    expect(wrapper.find("video").exists()).toBe(false);
    expect(wrapper.find(".codeblock__code").text()).toContain(PNG);
    expect(wrapper.find(".codeblock__code").text()).toContain(MP4);
  });

  it("行内 code 里的路径不内嵌", () => {
    const wrapper = mount(MessageText, { props: { text: `路径是 \`${PNG}\` 别动` } });

    expect(wrapper.find("img").exists()).toBe(false);
    expect(wrapper.findAll(".inlinecode").map((node) => node.text())).toEqual([PNG]);
    expect(wrapper.text()).toContain("路径是");
  });
});

describe("回归：长消息（含媒体）默认全展开、复制照常工作", () => {
  it("含图片的长消息永不裁剪：没有折叠态、没有「展开全部」，每一行与图片都在", () => {
    const body = Array.from({ length: 18 }, (_, index) => `第 ${index + 1} 行`).join("\n");
    const wrapper = mount(MessageText, { props: { text: `${body}\n![图](${PNG})` } });

    // 折叠（含「展开全部」按钮与 data-folded 裁切容器）已删：用户两次反馈不想再点展开
    expect(wrapper.find(".msg__body").attributes("data-folded")).toBeUndefined();
    expect(wrapper.find(".msg__fold").exists()).toBe(false);
    // 默认全展开：首尾两行都在，图片也完整存在（不再被 max-height 切掉）
    expect(wrapper.text()).toContain("第 1 行");
    expect(wrapper.text()).toContain("第 18 行");
    expect(wrapper.find("img").exists()).toBe(true);
    expect(wrapper.find("img").attributes("src")).toBe(PNG);
  });

  it("含视频的长消息同样不被裁剪：video 留在正文里且没有折叠按钮", () => {
    const body = Array.from({ length: 30 }, (_, index) => `说明 ${index + 1}`).join("\n");
    const wrapper = mount(MessageText, { props: { text: `${body}\n${MP4}` } });

    expect(wrapper.find(".msg__fold").exists()).toBe(false);
    expect(wrapper.find(".msg__body").attributes("data-folded")).toBeUndefined();
    const video = wrapper.find("video");
    expect(video.exists()).toBe(true);
    expect(video.attributes("src")).toBe(MP4);
    expect(wrapper.text()).toContain("说明 30");
  });

  it("复制按钮仍把代码原文写进剪贴板", async () => {
    const writeText = vi.fn(async () => undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });

    const wrapper = mount(MessageText, { props: { text: `\`\`\`sh\nls -la\n\`\`\`\n![图](${PNG})` } });
    await wrapper.find(".codeblock__copy").trigger("click");
    await flushPromises();

    expect(writeText).toHaveBeenCalledWith("ls -la");
    expect(wrapper.find(".codeblock__copy").attributes("data-copied")).toBe("true");
  });
});
