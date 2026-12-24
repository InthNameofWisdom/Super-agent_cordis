# `comfy_workflows/` — 本仓库自带的 ComfyUI API 工作流（静态 graph）

四份纯 ComfyUI **API 格式**图（`node_id -> {class_type, inputs}`），由 `backend/mcp/comfy_server.py`
读入并按参数回填后 `POST /prompt`。**不含占位符/元数据键**（ComfyUI 会逐键校验，非节点键会报错），
所以每份图的来源与「替换了哪些权重」写在这份 README 里。

| 文件 | 用途 | 分辨率 / 步数 | 实测耗时（RTX 5880 Ada 50.9GB） |
|---|---|---|---|
| `zimage_t2i.json` | Z-image Turbo 文生图 | 1344×768 · 8 步（euler/simple、cfg 1） | ~112s |
| `h3_i2v_balanced.json` | MiniMax H3 i2v（首帧生成视频，带音频）· balanced | 1344×768 · 8 步 | ~177s |
| `h3_r2v_quality.json` | MiniMax H3 r2v（参考图生成视频）· quality | 1344×768 · 20 步 | ~397s~21min（驱动回退时） |
| `h3_r2v_fast.json` | MiniMax H3 r2v · fast（4 步 LoRA） | 832×480 · 4 步 | 4 步量级 |

## 来源

- `zimage_t2i.json`：抄自 `ComfyUI-使用与踩坑交接.md` §5.1「已验证可用的 Z-image Turbo 文生图」，
  权重全部按 `/object_info` 复核过（`z_image_turbo_bf16` / `qwen_3_4b` / `ae`）。
- `h3_i2v_balanced.json`：**改编自 dsh-short-video-studio `workflows/minimax-h3-i2v-balanced.json`**
  - 替换 VAE：`minimax_h3_video_vae_fp16.safetensors` → **`minimax_h3_video_vae_int8_convrot.safetensors`**（服务器没有 fp16 版）
  - 替换 LoRA：`minimax_h3_fl2v_turbo_8step_v1.0_768p_comfyui_bf16.safetensors` → **`minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors`**（服务器上没有带 `_768p_` 的那个）
  - `$assets.*` / `["$model", 0]` 哨兵 → 写死成真实的模型文件名与真实连线（LoRA 由 `LoraLoaderModelOnly` 节点 `1a` 承担，与插件的 `resolveModel` 同构）
  - 删掉 node `24`（`OpenH3SaveRefinedLatent`）：该节点包（Open-H3）服务器**没装**，`/object_info` 无此类
  - 首帧注入：`LoadImage(5b)` → `ImageScale(5a, lanczos, width/height)` → `MiniMaxH3ImageToVideo.first_frame`
- `h3_r2v_quality.json`：**改编自 `workflows/minimax-h3-ref2v-quality.json`**
  - 替换 VAE：`minimax_h3_video_vae_fp16.safetensors` → **`minimax_h3_video_vae_int8_convrot.safetensors`**
  - 参考图注入：`LoadImage(5a)` → `MiniMaxH3ReferenceToVideo` 的 **`ref_images.ref_image_0`**（COMFY_AUTOGROW_V3 逐项输入名，与插件的 `ref_images.ref_image_${i}` 一致）
  - 无 LoRA（quality = 20 步原生采样 `res_multistep` / `simple`）
- `h3_r2v_fast.json`：**改编自 `workflows/minimax-h3-ref2v-fast.json`**（同上两项替换，另加 `1a` LoRA `minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors`、832×480、4 步）

## 可注入字段（`comfy_server.py` 的 `INJECT` 表）

| 文件 | 节点.字段 | 来源参数 |
|---|---|---|
| `zimage_t2i.json` | `5.text` | `prompt` |
| | `6.text` | `negative` |
| | `7.width` / `7.height` | `width` / `height`（16 的倍数） |
| | `8.seed` / `8.steps` | `seed` / `steps` |
| | `10.filename_prefix` | 服务端生成（时间戳） |
| `h3_i2v_balanced.json` | `5.prompt` | `prompt`（**原文**，不做 H3 分段校验） |
| | `5.width` / `5.height` | 固定 1344×768（同时写进 `5a` 的 ImageScale，保证首帧缩放一致） |
| | `5.length` | `length`（lengthGrid `[17, 5]`） |
| | `5b.image` | `/upload/image` 返回的文件名 |
| | `6.noise_seed` | `seed` |
| | `13.filename_prefix` | 服务端生成 |
| `h3_r2v_{quality,fast}.json` | `5.prompt` / `5.length` / `5a.image` / `6.noise_seed` / `13.filename_prefix` | 同上（`ref_image_0` 就是 `5a`） |

## 复核权重是否还在服务器上（改文件名前必做）

```powershell
# 只会打印 4 个 Loader 的可选值，不会把 3.3MB 的 object_info 打到屏幕
python scripts/verify_comfy.py --check-models
```
