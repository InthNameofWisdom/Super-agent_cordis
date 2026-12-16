"""语音能力插件（TTS provider + 外呼演练编排）。

默认不启用：本包不做任何 eager import，核心启动不会碰到它。
使用者显式导入子模块：

    from plugins.voice.engine.tts import get_tts_provider
    from plugins.voice.engine.voice import CallScript, run_rehearsal
"""
