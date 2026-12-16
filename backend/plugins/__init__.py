"""独立能力插件包。

插件不参与后端核心启动（`backend/app/main.py` 不 import 它们），
只能被显式 `import`，因此不会被任何核心路径意外依赖。
"""
