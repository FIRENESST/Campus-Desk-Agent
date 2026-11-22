# 校园日报接入

`server/CampusDigest` 是独立日报服务的接入层（索引、HTTP 查询、公众号正文与轮询管理）。新仓库没有日报运行包、采集数据、来源名录、登录会话或历史文件。

1. 将 Windows 日报采集包放入 `server/CampusDigest/.runtime/delivery`，或设置 `CAMPUS_DIGEST_DIR` 指向包含 `server/winctl.py` 和 `runtime/python/python.exe` 的目录。
2. 在外部运行包配置已授权的公开来源。微信公众号入口如需登录，在自己的管理台完成授权。凭据保存在独立运行包的本地私有状态。
3. 主管理器中运行 `start campus-digest`，默认本机端口 8184。可统一设置 `CAMPUS_DIGEST_PORT`。查询索引 `DataBase/CampusDigest/digest.sqlite3` 由服务运行时创建。

本机查询包含 `GET /healthz`、`GET /api/campus-desk/search`、`/api/campus-desk/revision`、`/api/campus-desk/wechat`、`/api/campus-desk/wechat/accounts` 和 `/api/campus-desk/wechat/events`。公众号正文、关注与采集管理走内部鉴权接口。普通用户经统一接口进入，不直接连接采集服务。

`/api/campus-desk/search` 对空格分隔的 `q` 关键词执行逐词匹配。可以用 `新生 报到` 这样的关键词组合。先按来源、日期等条件筛选，取最新的 64 条匹配记录，再优先展示标题命中的结果，同分时按发布时间倒序。公众号总成的列表仍按关注和发布时间排序。服务启动时为现有库补建来源与发布时间复合索引和公众号名录索引，正文、文章 ID 和内容版本可继续使用。

缺少 Windows 采集包时，主管理器可使用 MainAgent 的 Python 启动内置采集模式。它沿用日报 SQLite 索引。可按需在本地创建 `server/CampusDigest/config/sources.json`，在 `web_sources` 数组中配置自己有权采集的公开页面，每项包含 `name` 和 `url`。内置采集器从同一站点提取文章链接。公众号采集需要管理员使用 Edge 扫码授权，会话保存在主管理器当前用户的私有状态目录。仅需查询时，可使用 `--cache-only` 打开现有索引。
