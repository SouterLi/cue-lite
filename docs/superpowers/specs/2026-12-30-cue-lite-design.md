# Cue Lite 设计文档

日期：2026-12-30　版本：0.1.0

## 目标

Cue（`SouterLi/Cue`）的极简替代品：只保留一条主链路——读豆瓣「想看」→ PanSou 搜夸克资源 → 转存到夸克网盘——以及一个列表页面。单容器、SQLite、原生页面，部署到极空间 Docker（compose 内附带 pansou 容器）。

## 非目标

- 磁力/多网盘、极影视刮削、海报墙、复杂订阅规则
- 多用户/鉴权（个人自用，局域网访问）
- 登录豆瓣（只用公开主页）

## 核心语义

| 概念 | 规则 |
|---|---|
| 豆瓣想看同步 | 后台每 10 分钟拉一次公开主页（可手动点「同步豆瓣」）；触发豆瓣限流时退避 30 分钟 |
| 加入同步列表 | 状态置为 `queued`，后台自动：查夸克是否已有 → PanSou 搜索 → 选资源 → 提交转存 → 轮询 → 校验文件 → `completed` |
| 从同步列表删除 | 只停止自动追更（`in_sync=0`），不删豆瓣想看，不删夸克文件 |
| 重试 | 仅 `failed` / `no_resource` 可手动重试，重新排队 |
| 查询夸克网盘 | 列出存放根目录下的文件夹/文件名，按片名匹配；命中标 `exists` |
| 完成判定 | 转存任务结束后列出目标目录，存在视频文件才算 `completed` |

状态机：`idle → queued → searching → no_resource / transferring → completed / exists / failed`

自动重试：无资源 6 小时后、搜索异常 30 分钟后、夸克未绑定 30 秒后重新排队；转存轮询最多 20 次后置 `failed`。

## 资源选择规则

`choose_candidate` 对 PanSou 结果按 `(分辨率, 体积是否可用, -体积, 年份是否精确, 是否有中字)` 取最大：
4K 优先；同清晰度选体积较小的；小于 200MB 或未知体积降权；片名/年份不符、单集结果过滤。

存放目录：`{root_dir}/{片名} [{sha1("cue-lite\n"+share_url)[:8]}]`，默认根目录 `/Cue影音`。

## 模块

```
cue_lite/
  netutil.py  网络/路径工具（Fake-IP 探测、代理发现、路径规范化）
  release.py  资源名解析与候选排序、片名匹配
  douban.py   豆瓣公开想看页抓取
  pansou.py   PanSou /api/search 客户端
  quark.py    夸克网盘（扫码登录、列目录、转存、任务查询）
  db.py       SQLite 存储与状态流转
  worker.py   后台线程：豆瓣定时同步、队列处理、转存轮询
  app.py      FastAPI 路由 + 静态页面
  static/     index.html / style.css / app.js / qrcode.min.js
```

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/healthz` | 健康检查 |
| GET | `/api/state` | 全部影片 + 设置 + 豆瓣同步信息 |
| POST | `/api/settings` | 保存豆瓣 ID/主页、PanSou 地址与 token、存放目录 |
| POST | `/api/douban/sync` | 立即同步豆瓣想看 |
| POST | `/api/movies/{id}/sync` | 加入同步列表 |
| DELETE | `/api/movies/{id}/sync` | 从同步列表删除 |
| POST | `/api/movies/{id}/retry` | 重试 |
| POST | `/api/movies/{id}/check-quark` | 查询夸克网盘中是否已有 |
| POST | `/api/quark/qr/start` `/qr/poll` | 夸克扫码登录 |
| POST | `/api/quark/cookie` `/quark/logout` | 手动 Cookie / 退出 |

## 部署

- `Dockerfile`：python:3.13-slim，`/data` 为 SQLite 数据卷，端口 8766
- `docker-compose.yml`：`cue-lite`（ghcr.io/souterli/cue-lite:latest）+ `pansou`（ghcr.io/fish2018/pansou:latest）
- GitHub Actions：`ci.yml` 跑测试/ruff/JS 检查；`docker-publish.yml` 在 main/tag 推送时构建 amd64+arm64 镜像到 ghcr
- 环境变量：`CUE_LITE_DATA`（默认 `./data`）

## 从旧 Cue 移植并精简的部分

夸克客户端（扫码登录、转存、任务状态、空间不足错误识别）、豆瓣公开页解析与 ID 提取、PanSou 结果解析、资源候选匹配与排序。去掉日志系统、多驱动、海报、极影视、复杂订阅状态。
