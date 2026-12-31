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
  - 停止后保留本软件下载的 `.part` 与 `.part.meta`。下次核对媒体 ID 和大小后，从有效分片继续。

## 使用方法

### 方式一：Windows 桌面版
1. 双击根目录下的 `启动Telegram下载器.vbs`（或 `telegram-download-chat-gui.vbs`）启动程序。
2. 首次使用可在「账号与设置」页配置代理（默认自动读取系统代理）、Telegram API 凭证并扫码或验证码登录。
3. 账号会话默认保存在 `%APPDATA%\telegram-download-chat\`，不会存放在本软件目录内。

### 在其他软件的群组目录中补下载（Windows 和 fnOS WebUI）

1. 在「下载」页选择单个频道或群组，点「接续已有群目录」。
2. 点「选择群目录」，选到群组这一层。Windows 也可以拖入文件夹。已有 `D:\下载\摄影群\街拍 (101)\videos` 时，选 `D:\下载\摄影群`。飞牛上将各群组的上级目录挂载到 `/downloads`，网页中选择其中的 `摄影群`。首次接续请核对群组和目录是否对应，后续会按群记住路径。
3. 查看本地文件数量和体积，确认消息范围。点「开始补下载」后，程序会重新读取所选范围的消息，核对文件并跳过匹配项。下方显示跳过、新下载和失败的数量。

话题群沿用「群组 / 话题 / 类型」，按话题 ID 或名称匹配。普通群使用「群组 / 类型」。已有的 `videos`、`视频`、`photos`、`图片` 等目录会继续使用。消息记录另存为 `tgdown_messages.*`，指定子话题时附带话题编号。

同一话题有 `Topic (101)` 和 `街拍 (101)` 两个目录时，两边已有的文件都会参与查重，新增文件只写入 `街拍 (101)`。请保留两个目录，以便导出记录继续引用原文件。如果同一编号有多个具名目录且无法确定当前标题，程序会在写入前提示核对。

部分下载器会把话题文件直接放在群根目录的 `images`、`videos`、`documents` 等分类下。对这些文件，程序识别 `原名_消息编号_32位十六进制标记.扩展名` 格式，消息编号、大小和扩展名都匹配才跳过。

查重依赖文件名、消息或媒体 ID 和可用的字节大小，不做内容哈希。完全改名且没有可识别编号的文件可能会重新下载。同名冲突会另存，其他软件的临时文件不会被拼接。切回「常规下载」可恢复原有的保存和拆分选项。

接续时拆分方式自动锁定为「按话题拆分」。普通群会自动合并保存。需要按年月拆分时，请切回「常规下载」。

### 方式二：飞牛 fnOS / NAS 上使用 Docker WebUI

在 [Releases](https://github.com/Eternal998/tgdown-by-python/releases) 下载 `docker-compose.fnos.yml`。可在飞牛 Docker 的 Compose 项目中导入，或在文件所在目录运行以下命令。先设置 `TDC_WEB_PASSWORD`，并将 `TDC_DATA_PATH` 和 `TDC_DOWNLOADS_PATH` 指向 NAS 上的配置目录和下载目录。默认端口为 `8080`，可用 `TDC_WEB_PORT` 调整宿主机端口。仅对可信网络开放。

```bash
docker compose -f docker-compose.fnos.yml pull
docker compose -f docker-compose.fnos.yml up -d --no-build
```

**已有部署**请先停止下载并备份配置，保留原项目的端口、代理、密码及 `/data` 和 `/downloads` 对应的宿主机路径。使用预构建镜像时，将原服务的 `image` 改为 `ghcr.io/eternal998/tgdown-by-python:0.20.0`，移除该服务的 `build` 配置，在原项目中拉取并重建。使用相对路径时请保持项目目录不变。使用源码构建的用户也可以在原仓库执行 `git pull --ff-only` 后运行 `docker compose up -d --build`。

**离线部署**请从同一 Release 下载对应架构的镜像。Intel / AMD 64 位使用 `amd64`，64 位 ARM 使用 `arm64`。先执行 `docker load -i tgdown-fnos-linux-amd64-v0.20.0.tar.gz`（ARM 请换成对应文件名），跳过拉取步骤，再执行上面的启动命令。启动后打开 `http://你的NAS_IP:8080`，访问 `/api/health` 可核对版本。

#### 从源码首次构建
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
  - 指定版本：`ghcr.io/eternal998/tgdown-by-python:0.20.0`
  - 次版本滚动：`ghcr.io/eternal998/tgdown-by-python:0.20`
- 历史变更详见 [CHANGELOG.md](./CHANGELOG.md)。
