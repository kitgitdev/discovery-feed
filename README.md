# 公开仓库榜数据发布

把新建高星项目和社区讨论过的项目发布为「新库 榜」和「热榜」。KitGit 的发现页可以从公开数据仓库读取它们；采集、缓存历史和排序都留在数据仓库。

## 首次运行

在专用数据仓库根目录放置 `collect.py` 和 `test_collect.py`，将工作流放在 `.github/workflows/discovery-feed.yml`，放上默认分支。到 Actions 手动运行 **Publish repository discovery feeds**。工作流将生成：

- `data/v1/new-stars.json`：最近 7×24 小时创建的公开、非 Fork、未归档仓库，按累计 Star 排序，最多 20 条。
- `data/v1/community.json`：过去 7×24 小时见于 HN、HelloGitHub 或 Linux.do 的公开项目。先按独立社区来源数，再优先看实测 7 天涨星；最多 20 条。
- `data/history/YYYY-MM-DD.json`：采集器用来计算星数变化的历史，不是客户端接口。

- `data/v1/archive/YYYY-MM-DD/{board}.json`：同一天最后一次成功发布的完整日榜。日期是 UTC 发布日，内容依然统计过去 7 天。某榜当日始终失败或没有运行，不会生成该日榜单。
- `data/v1/index.json`：`schemaVersion: 1`，`boards` 按 `new-stars` 和 `community` 提供各自升序的 `days`。`months` 暂为空，等月榜启用。首次升级时已有 v1 榜单按自己的 `generatedAt` 归档。
- `data/monthly-inputs/`：每次采集的月内高星候选以及带原帖时间和来源覆盖的讨论。供之后生成自然月榜，不是客户端接口。

工作流每天 02:23 UTC（新加坡 10:23）运行；也可手动重跑。仓库须允许工作流向默认分支提交；如果分支规则不允许机器提交，先调整发布分支策略，别把 GitHub PAT 填到代码里。工作流用内置 `GITHUB_TOKEN`，无额外密钥。定时运行可能延迟，以 JSON 的 `generatedAt` 为准。

本机可先生成到临时目录，无需发布：

```sh
python3 -m unittest -v
python3 collect.py --output /tmp/kitgit-discovery
```

## 读取 v1

榜单包含 `schemaVersion: 1`、`kind`（`new-stars` / `community`）、UTC `generatedAt`、`window.start/end`、按顺序排列的 `items` 和 `sources`。客户端保留生产者排序，按 GitHub 仓库数值 `id` 匹配项目。每条包括 `rank`、`fullName`、`url`、`description`、`language`、累计 `stars` 和 `createdAt`。

社区条目还提供：

- `mentions`：来源 ID、原帖链接和标题。重复文章链接只算一次，`communitySourceCount` 统计其独立来源。
- `starsGained7d`：可能为 `null`。自采历史有匹配基线时提供 `value`（允许负数）、`estimated: false`、`source: "github-snapshots"` 和实际 `baselineAt`。若只有 OSS Radar 数值，保留 `estimated` 与原始链接，显示时标注 [OSS Radar](https://ossradar.net/)；它不增加社区来源数。没基线且没外部数值时不显示涨星。
- `sources` 中的 `ok` 表示源可读（可能没有近 7 天条目），`partial` 表示候选超出补全预算或部分不可读，`unavailable` 表示源失败。每次最多补查 25 个仓库，优先跨来源命中的仓库。HelloGitHub 只在当期发布落入时间窗时贡献记录。当某个榜无法生成可靠结果时保留旧文件，另一个榜可以独立发布；消费者应根据各自时间戳标明过期。

OSS Radar 用公开接口补涨星；Trendshift 不入 Feed。AI 和登录后的个性化榜不在这个工作流内。
