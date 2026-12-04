# 公开仓库榜数据发布

把新建高星项目和社区讨论过的项目发成两份 JSON。KitGit 的发现页可以从公开数据仓库读取它们；采集、缓存历史和排序都留在数据仓库。

## 首次运行

把整个 `scripts/discovery-feed/` 复制到专用数据仓库的同一路径，把其中的 `discovery-feed.workflow.yml` 复制为 `.github/workflows/discovery-feed.yml`，放上默认分支。到 Actions 手动运行 **Publish repository discovery feeds**。成功后，默认分支上会出现：

- `data/v1/new-stars.json`：最近 7×24 小时创建的公开、非 Fork、未归档仓库，按累计 Star 排序，最多 20 条。
- `data/v1/community.json`：过去 7×24 小时见于 HN、HelloGitHub 或 Linux.do 的公开项目。先按独立社区来源数，再优先看实测 7 天涨星；最多 20 条。
- `data/history/YYYY-MM-DD.json`：采集器用来计算星数变化的历史，不是客户端接口。

工作流每天 02:23 UTC（新加坡 10:23）运行；也可手动重跑。仓库须允许工作流向默认分支提交；如果分支规则不允许机器提交，先调整发布分支策略，别把 GitHub PAT 填到代码里。工作流用内置 `GITHUB_TOKEN`，无额外密钥。定时运行可能延迟，以 JSON 的 `generatedAt` 为准。

本机可先生成到临时目录，无需发布：

```sh
python3 -m unittest discover -s scripts/discovery-feed -v
python3 scripts/discovery-feed/collect.py --output /tmp/kitgit-discovery
```

## 读取 v1

榜单包含 `schemaVersion: 1`、`kind`（`new-stars` / `community`）、UTC `generatedAt`、`window.start/end`、按顺序排列的 `items` 和 `sources`。客户端保留生产者排序，按 GitHub 仓库数值 `id` 匹配项目。每条包括 `rank`、`fullName`、`url`、`description`、`language`、累计 `stars` 和 `createdAt`。

社区条目还提供：

- `mentions`：来源 ID、原帖链接和标题。重复文章链接只算一次，`communitySourceCount` 统计其独立来源。
- `starsGained7d`：可能为 `null`。自采历史有匹配基线时提供 `value`（允许负数）、`estimated: false`、`source: "github-snapshots"` 和实际 `baselineAt`。若只有 OSS Radar 数值，保留 `estimated` 与原始链接，显示时标注 [OSS Radar](https://ossradar.net/)；它不增加社区来源数。没基线且没外部数值时不显示涨星。
- `sources` 中的 `ok` 表示源可读（可能没有近 7 天条目），`partial` 表示候选超出补全预算或部分不可读，`unavailable` 表示源失败。每次最多补查 25 个仓库，优先跨来源命中的仓库。HelloGitHub 只在当期发布落入时间窗时贡献记录。当某个榜无法生成可靠结果时保留旧文件，另一个榜可以独立发布；消费者应根据各自时间戳标明过期。

OSS Radar 用公开接口补涨星；Trendshift 不入 Feed。AI 和登录后的个性化榜不在这个工作流内。
