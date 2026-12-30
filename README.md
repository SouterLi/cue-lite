# Cue Lite · 夸克网盘精简版

豆瓣「想看」→ PanSou 搜夸克资源 → 自动转存到夸克网盘 → 一个页面看列表、做操作。

只保留一条主线，没有海报舞台、极影视、多网盘、磁力模式等花哨功能。

## 功能

- **豆瓣想看**：填豆瓣主页链接或豆瓣 ID，每 10 分钟自动同步公开的「想看」列表，也可手动点「同步豆瓣」。
- **同步列表**：在页面上把影片「加入同步列表」后，后台自动用 PanSou 搜索夸克资源并转存到夸克网盘。
  - 选片规则：清晰度优先（4K > 1080p > 720p），同等清晰度选体积较小的；过滤片名/年份不符、单集、预告等。
  - 转存完成后会检查存放目录里确实有视频文件才标「已入库」。
- **自动查夸克**：夸克绑定后，后台自动列出存放目录并按片名匹配新增影片（匹配到的文件夹里必须确实有视频文件才算已有，只有空文件夹不算），网盘已有的标「夸克已有」（样式同「已入库」、无操作按钮）。工具栏的「重新检查夸克」会清空检查结果立刻重查一遍。全部影片都确认过网盘中有没有之后，页面出现「一键加入同步列表」，把还没入库的一次性加入同步列表。
- **每行操作**：加入同步列表 / 从同步列表删除（只停止自动追更，不删豆瓣想看，也不删夸克里的文件）/ 重试 / 查夸克（手动重新确认夸克存放目录是否有该资源）。
- **手动搜索**：点右上角「手动搜索」，输入资源名，用 PanSou 搜夸克资源（4K 优先、同清晰度体积大的在前，带提取码的会自动带上）；在结果里点「转存」即直接存入夸克存放目录下的独立文件夹，后台轮询并验证视频文件，弹窗下方可看手动转存记录。
- **设置**：豆瓣主页、夸克扫码绑定或粘贴 Cookie、夸克存放目录（默认 `/Cue影音`）、PanSou 地址和 token。

## 极空间 Docker 部署

在极空间「Docker → Compose → 新增项目」，粘贴仓库里的 [`docker-compose.yml`](./docker-compose.yml) 并启动。
它会起两个容器：`cue-lite`（镜像 `ghcr.io/souterli/cue-lite:latest`）和 `pansou`（`ghcr.io/fish2018/pansou:latest`），数据存在 `cue-lite-data` 卷里。

更新：push 到 `main` 后等 GitHub Actions 构建完成，再在极空间 Compose 项目里拉取镜像并重新部署。

打开 `http://<极空间IP>:8766`，在右上角「设置」里填：

1. 豆瓣主页链接或豆瓣 ID
2. 夸克网盘：点「扫码绑定」用夸克 App 扫码，或直接粘贴 Cookie
3. 存放目录，例如 `/Cue影音`
4. PanSou 地址（compose 里默认 `http://pansou:8888`）

## 本地运行

```bash
pip install -e '.[dev]'
cue-lite serve --host 127.0.0.1 --port 8766
```

数据默认存在 `./data/cue.db`，可用环境变量 `CUE_LITE_DATA` 指定目录。`CUE_LITE_PANSOU_URL` 可设置默认 PanSou 地址。

## 开发

```bash
pytest -q
ruff check cue_lite tests
node --check cue_lite/static/app.js
```

## 接口

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/state` | 页面全部状态（设置摘要、影片列表、豆瓣同步状态、手动转存记录） |
| POST | `/api/settings` | 保存豆瓣主页、PanSou 地址/token、存放目录 |
| POST | `/api/douban/sync` | 立即同步豆瓣想看 |
| POST | `/api/quark/recheck` | 清空所有影片的夸克检查结果并立即重新检查（工具栏「重新检查夸克」） |
| POST | `/api/movies/sync-all` | 一键把所有未入库且不在夸克网盘里的影片加入同步列表 |
| POST | `/api/search` | 手动搜索夸克资源（请求 `{query}`，返回按清晰度/体积排序的结果） |
| POST | `/api/search/transfer` | 把选中的资源转存到夸克（请求 `{share_url, name, title, passcode}`） |
| POST | `/api/movies/{id}/sync` | 加入同步列表 |
| DELETE | `/api/movies/{id}/sync` | 从同步列表删除 |
| POST | `/api/movies/{id}/retry` | 重试（重新搜索并转存） |
| POST | `/api/movies/{id}/check-quark` | 查询夸克存放目录是否已有该资源 |
| POST | `/api/quark/qr/start` | 获取夸克登录二维码 |
| POST | `/api/quark/qr/poll` | 轮询扫码状态，确认后保存登录态 |
| POST | `/api/quark/cookie` | 直接保存夸克 Cookie |
| POST | `/api/quark/logout` | 解绑夸克 |
| GET | `/healthz` | 健康检查，返回版本号 |
