# 暂停/搁置清单（Parking lot）

> 记录「先放着、以后再做」的功能，避免上下文压缩后丢失。每条写清：为什么停、停在哪、重启时第一步做什么。

## P-001 语音外呼 / SIP 线路（2026-12-03 用户要求先放一下）

- **状态**：已实现的部分保留，不再推进；`VOICE_ENABLED=0` 默认关闭的开关不变。
- **已有什么**：`backend/plugins/voice/` 6 个 MCP 工具、通话编排（`calls.py` 43KB）、演练运行器（`rehearsal.py`）、
  TTS（GPT-SoVITS 音色、分句、缓存、管线）、HMAC 授权闸门、号码白名单、并发上限 3、事件桥
  （`call_start/call_turn/call_end`）、音频证据落盘、前端通话面板 `CallPanel.vue`。
- **缺什么（未做）**：
  1. **传输层**：`engine/voice/channel.py` 只有 `CallChannel` 协议契约 + 模拟通道，**没有 SIP/RTP 实现**
     （全仓 `sip/rtp/pjsua/asterisk/freeswitch/ari/esl` 仅出现在注释里）。
  2. **ASR 实时回流**：qwen-audio-agent 能否吃外部 PCM 流尚未验证（最大未知）。
  3. **真实打断**（VAD/能量检测 → 停播）、DTMF/静音收据、完整双声道录音合规。
  4. **线路与号码**：运营商 SIP 中继/云呼叫中心（需企业资质与号码报备）。
- **已评估的路线**（详见对话记录）：
  - Android 手机当 SIP 网关：**控制面可行、媒体面不可行**（蜂窝音频走基带，App 无法注入/采集）；
  - USB 4G 模块 + FreeSWITCH `chan_quectel`：可行（媒体走模块 PCM）；
  - 商用 SIM 网关（GoIP/多卡宝）：**合规风险高**（《反电信网络诈骗法》点名设备），不推荐；
  - 运营商 SIP 中继 / 云呼叫中心：**推荐做产品**（需资质、号码报备、用户同意）。
- **重启时第一步**：在 FreeSWITCH 里跑通「AI TTS → SIP 音频 → 软电话能听到」+ 反向（软电话说话 → 文本），
  同时打掉上面那个"qwen-audio-agent 能不能收外部音频流"的未知。这一步不动号码、不花钱、不碰合规。
