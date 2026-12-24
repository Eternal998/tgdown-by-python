# 更新日志 (Changelog)

本项目遵循语义化版本规范 (`vMAJOR.MINOR.PATCH`)：
- `MAJOR`：破坏性变更
- `MINOR`：新增功能（向后兼容）
- `PATCH`：缺陷修复与小优化

每个 `vX.Y.Z` 标签推送后，GitHub Actions 会自动构建多架构 Docker 镜像（`linux/amd64`、`linux/arm64`）到 GHCR 并生成对应 Release：
- 固定版本：`ghcr.io/eternal998/tgdown-by-python:0.18.0`
- 次版本滚动：`ghcr.io/eternal998/tgdown-by-python:0.18`
- 最新稳定版：`ghcr.io/eternal998/tgdown-by-python:latest`

---

## [0.18.0] - 2026-12-24

### 新增
- **Docker Compose 与全中文 WebUI**：新增 `Dockerfile`、`requirements-docker.txt`、`docker-compose.yml`、`.dockerignore` 及 `telegram_download_chat web` / `webui` 子命令，支持网页端配置 API 凭证、扫码 / 手机号验证码 / 上传 `session.session` 登录、SSE 实时日志/速度/进度推送与可选 `TDC_WEB_PASSWORD` 访问密码。
- **GitHub Actions 多架构镜像发布**：新增 `.github/workflows/docker-publish.yml`，自动构建并推送 `linux/amd64` + `linux/arm64` 镜像至 `ghcr.io/eternal998/tgdown-by-python`，支持 SemVer 标签与自动 GitHub Release。
- **参考已有目录检测与跨软件跳过**：新增 `--skip-dir` 参数及 WebUI `📂 选择文件夹/文件` 弹窗浏览与递归扫描统计；支持 5 级安全匹配（`id_name` / `name_size` / `id_size` / `id_suffix` / `>= 64 KiB` 的 `size_ext` 与 `name_only`），原文件保持不动。
- **直存群目录与无 `attachments/` 扁平层级**：新增 `--no-attachments-dir` 与 WebUI 开关，支持直接按 `群组名 / [话题名] / 文件类型` 保存并自动复用末尾带 `(<topic_id>)` 的已有话题目录。
- **独立代理配置卡片**：支持 `SOCKS5` / `HTTP` / `SOCKS4` / `MTProxy` / `无代理 (直连)` 分栏配置，密码与 MTProxy 密钥全程掩码保护、留空保留。

### 修复与改进
- 修复 `PhotoSizeProgressive` 取不到 Telegram 图片字节大小的问题。
- 修复完成度核验在指定 `--output` 时漏扫下一层话题目录的问题。
- `web/__init__.py` 改为按需导入 Streamlit，避免精简容器缺少 Streamlit 时启动失败。
- `paths.py` 支持 `TDC_DATA_DIR` / `TDC_DOWNLOADS_DIR` 环境变量并忽略 Linux 容器下的 Windows 盘符路径。
- `crypto_accel.py` 补充 Linux `libcrypto.so.3` 加速候选路径。
- `Dockerfile` 改由 `TDC_WEB_PORT` 控制监听端口与健康检查，兼容桥接模式与 `host` 网络模式。

## [0.17.0] - 2026-12-21（历史基线）

- 完成本地完成度核验状态跟踪（`4df6ce4`）。
- 约束 `--comments` 按日期筛选范围、修复过期断点续传并增加评论扫描进度（`7ac689f`）。
- 使用原子 C `json.dumps` 与快速原子 TXT 写入规避 Python 3.12 `json.dump` 访问冲突（`851e157`）。
