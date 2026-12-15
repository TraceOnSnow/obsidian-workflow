# 加作品：add-work

`markdown-library add-work` 把“加一部或几部作品”做成一条固定命令：查重 → 入表 → 回读，按需再补资料、选版公开、限定同步和 API 核对。请求是一份 JSON，和 [publish-article](article-publishing.md) 一样默认只预览，`--apply` 才写库。程序不调用模型，不抓网站页面，不等待前台构建。

## 调用

```sh
markdown-library --vault /absolute/path/to/vault add-work --schema

# 只读预览：不访问网络，不改库
markdown-library --vault /absolute/path/to/vault add-work --request request.json

# 只读预览，同时查网站上的同名作品和资料候选（需要凭据）
markdown-library --vault /absolute/path/to/vault add-work --request request.json \
  --lookup --client-env-file /absolute/private/client.env

# 只入表（私密）
markdown-library --vault /absolute/path/to/vault add-work --request request.json --apply

# 本人明确要公开时：入表、补资料、选版、限定同步、API 核对，一次完成
markdown-library --vault /absolute/path/to/vault add-work --request request.json \
  --apply --publish --sync --client-env-file /absolute/private/client.env
```

`--request -` 从 stdin 读取。`--client-env-file` 与 `publish-article` 相同：只认本人可读写的普通文件，按 dotenv 数据解析，需要 `HOMEPAGE_URL` 与 `HOMEPAGE_API_KEY`；也可用 `--url`、`--api-key-env` 指定。凭据不进请求、库或回执。

## 请求

```json
{
  "works": [
    {"title": "示例小说", "type": "book", "ended_on": "2026-03-01"},
    {"title": "示例游戏", "type": "game", "status": "in-progress", "rating": 80, "note": "第二章",
     "metadata": {"from": "catalog"}},
    {"title": "示例电影", "type": "movie", "aliases": ["Example Film"],
     "metadata": {"from": "manual",
                  "facts": {"creators": ["导演甲"], "coverUrl": "https://publisher.example/cover.jpg"},
                  "sources": [{"provider": "web", "externalId": "https://publisher.example/film/1",
                               "url": "https://publisher.example/film/1", "fetchedAt": "2026-12-14T00:00:00Z"}]}}
  ]
}
```

- 每项必填 `title`、`type`（game、anime、book、movie、tv、manga、comic、boardgame），一次 1–50 部。
- `status` 缺省为完成（库里配置的默认值）；电影和桌游按规约不填状态，缺省为空。`rating` 省略或 `null` 就是“先不评分”，0 是有效分数。`note` 是表里的短评，`cloud` 是“云”标记。
- `ended_on`／`started_on` 接受 `YYYY`、`YYYY-MM`、`YYYY-MM-DD`。没给结束日期时用库配置时区（默认 America/Chicago）的当天。
- `aliases` 写进作品资料，查重时一起比对。
- `distinct_from`：查重命中、核对后确认是不同作品时，列出对方的库 ID 或网站 ID，才能继续。

## 查重

标题和别名忽略全半角、大小写、空格、标点和符号后比较。相同算 `same-title`，一方包含另一方且长度不少于一半算 `similar`，都会让整批停下（`status: blocked`，退出码 2），不写任何东西。比对范围：

- 库内全部作品，包括可恢复删除的（删过的作品不会被悄悄加回来，要恢复用 `recover`）；
- 同一请求里排在前面的作品；
- 带凭据运行时，网站上没有对应库内作品的记录（含回收站）。离线预览会写明 `website_checked: false`。

同一请求再跑一次时，靠请求里的标题和类型认出上次新建的作品（`outcome: existing`），不会重复新建，也不覆盖本人之后在表里的修改；与请求不同的字段只在 `readback.differs_from_request` 里列出。

## 补资料

`metadata` 只在请求里写了才做，只填空字段，保存在作品的隐藏资料里（与网站补资料用的同一组字段：coverUrl、creators、description、releaseDate、aliases、platforms，外加 sources）。选版时这些资料随卡片一起送到网站，不再需要“网站 enrich → 收回 → 解决冲突”。

- `{"from": "catalog"}`：用网站自己的资料接口（`/api/metadata/search`、`/details`，只读）按作品名查。按类型的来源顺序（书：weread、google-books、open-library；游戏：igdb、rawg；动画、漫画：bangumi；电影、剧集：tmdb；桌游：bgg），取第一个**恰好有一条标题或别名完全相同**的来源。没有完全相同的、或同一来源有多条，就不选，返回 `no-reliable-match` 和候选清单；作品照常入表，资料留空。看过候选后可用 `"provider"`、`"external_id"` 指定一条再跑。`query` 可换检索词，`fields` 可限定要哪些字段。
- `{"from": "manual", "facts": {...}, "sources": [...]}`：调用方自己核实过的资料，至少一条来源，地址必须是 https。
- 有封面地址时，`--apply` 和 `--lookup` 会不带 referer 读取前 1KB，不是 200/206 加图片类型就丢掉封面并在回执写明原因；`--no-cover-check` 可跳过。程序名一类的别名（`launcher.exe`）不收。

## 公开、同步与核对

- `--publish`：用当前稿选版，卡片公开。只有本人明确说公开时才传；不传时新作品保持私密，网站上什么也不会出现。
- `--sync`：只对本次作品跑一次限定同步（等同 `sync --apply --accept-remote --works-drafts-and-versions --only ID…`），然后用标准 API 分别读最新稿和正式版，核对字段、`_status: published` 和 `visibility: public`。没选版的私密作品跳过。不传 `--sync` 时，已选版的卡片由定时同步送出。
- 写入结果不确定（超时等）时，回执 `stopped_at: sync` 并说明。先用 `sync-review` 看网站草稿，再用同一请求加 `--sync --resume-pending` 续上；它只继续那条草稿，不会再新建。

前台由网站发布器在数据静默后重建，命令不等它；核对以 API 回读为准。

## 回执

```json
{"status": "done", "applied": true, "remote_writes": true, "frontend": "asynchronous",
 "options": {"publish": true, "sync": true, "lookup": false, "resume_pending": false},
 "works": [{"title": "示例小说", "id": "库ID", "outcome": "created", "steps": {
   "check": {"status": "ok", "website_checked": true},
   "metadata": {"status": "filled", "how": "unique-exact-title", "fields": ["coverUrl", "creators"], "cover_check": "ok"},
   "create": {"status": "done", "id": "库ID"},
   "readback": {"status": "verified", "differs": []},
   "publish": {"status": "selected"},
   "sync": {"status": "observed"},
   "verify": {"status": "verified", "remote_id": 12}}}]}
```

`status` 为 `preview`、`done`、`blocked`（查重停下，未写）或 `needs_review`（某步失败或待核对，`stopped_at` 写停在哪一步，`resume` 写怎么续）。`blocked` 与 `needs_review` 时 CLI 退出码为 2。各步可重复执行：入表复用已建作品，补资料只填空字段，选版不变时为 `unchanged`，同步不重复新建。
