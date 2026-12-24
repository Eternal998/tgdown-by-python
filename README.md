# Telegram 评论与聊天下载器（中文定制免安装版）

基于开源项目 [popstas/telegram-download-chat](https://github.com/popstas/telegram-download-chat) 二次定制优化，包含完整 Python 3.12 运行环境与依赖，下载后可直接双击运行。

## 主要优化特性

- **开箱即用**：已修复 Windows 下 `pythonw.exe` 无控制台启动闪退/无窗口问题，内置 `python-socks[asyncio]`。
- **普通代理支持**：无需开启 TUN 模式，支持自动检测并使用 Windows 系统代理或手动配置 HTTP / SOCKS5 代理。
- **界面优化与汉化**：完整中文化界面、历史频道快速选择、默认保存目录自定义与一键打开目录、精简多余按钮。
- **实时速度与双进度条**：右上角实时显示下载速度（`MB/s`），底部提供「总大小 / 已下载大小」与「文件/消息数量」双进度条。
- **速度与断点续传优化**：
  - 支持下载中实时热切换「并发文件数」「单文件连接数」「多线程阈值」「下载先后顺序（如先图片后视频）」。
  - 修复文件凭证（`file_reference`）过期后退回单线程的问题，刷新凭证后继续多线程并行下载。
  - 修复偶发超时降级后无法恢复的问题（保底 2 线程重试 + 稳定后自动恢复线程数）。
  - 媒体写入采用 `.part` 临时文件原子操作，点击「停止」立即结束并自动清理未完成的 `.part` 文件，完整文件保留且支持无缝续传。

## 使用方法

### 方式一：Windows 桌面版
1. 双击根目录下的 `启动Telegram下载器.vbs`（或 `telegram-download-chat-gui.vbs`）启动程序。
2. 首次使用可在「账号与设置」页配置代理（默认自动读取系统代理）、Telegram API 凭证并扫码或验证码登录。
3. 账号会话默认保存在 `%APPDATA%\telegram-download-chat\`，不会存放在本软件目录内。

### 方式二：NAS Docker Compose + WebUI 部署
1. 在 NAS 上拉取代码（或下载源码压缩包解压到 NAS 目录）：
   ```bash
   git clone https://github.com/Eternal998/tgdown-by-python.git
   cd tgdown-by-python
   ```
2. 按需修改 `docker-compose.yml` 中的下载目录映射（如 `- /volume1/downloads/tg:/downloads`）和可选的网页访问密码 `TDC_WEB_PASSWORD`。
3. 启动容器：
   ```bash
   docker compose up -d --build
   ```
4. 浏览器打开 `http://你的NAS_IP:8080`，在「API 与账号登录」页填写代理、Telegram `api_id` / `api_hash`，随后直接使用网页扫码、手机号验证码或上传 `session.session` 登录即可开始抓取下载。
5. 配置 `config.yml` 和会话 `session.session` 保存在 `/data` 挂载目录中，重建容器不掉登录。

## 版本管理与镜像回滚

- 本仓库遵循语义化版本（`vMAJOR.MINOR.PATCH`），每次发布同步更新 `app/version.txt`、`app/telegram_download_chat/_version.py`、`app/telegram_download_chat/__init__.py`、`CHANGELOG.md` 与 Git 标签 `vX.Y.Z`。
- 推送 `vX.Y.Z` 标签后，GitHub Actions 会自动构建多架构镜像并发布对应 GitHub Release，可在 Docker Compose 中固定版本便于回滚：
  - 最新版：`ghcr.io/eternal998/tgdown-by-python:latest`
  - 指定版本：`ghcr.io/eternal998/tgdown-by-python:0.18.0`
  - 次版本滚动：`ghcr.io/eternal998/tgdown-by-python:0.18`
- 历史变更详见 [CHANGELOG.md](./CHANGELOG.md)。
