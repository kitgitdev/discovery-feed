# KitGit 发现榜单发布

将 `collect.py`、`test_collect.py` 放在数据仓库根目录，将 `discovery-feed.workflow.yml` 安装为 `.github/workflows/discovery-feed.yml`。工作流每天 02:23 UTC 采集，也可手动运行 **Publish repository discovery feeds**。它使用内置 `GITHUB_TOKEN`，在一次提交中更新成功发布的榜单、索引与观测记录。

在本机验证规则，或用公开接口生成到临时目录：

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest -v
python3 collect.py --output /tmp/kitgit-discovery
```

## 日榜：按 UTC 发布日归档

| 路径 | 数据 |
| --- | --- |
| `data/v1/{board}.json` | 最新日榜（`new-stars` 或 `community`）；旧客户端入口不变 |
| `data/v1/archive/YYYY-MM-DD/{board}.json` | 同一榜当天最后一次成功发布的快照 |
| `data/v2/community.json`、`data/v2/archive/YYYY-MM-DD/community.json` | 新客户端使用的热榜，额外纳入已刊登的阮一峰周刊 |
| `data/v1/index.json` | 每榜可用 `days`、`months`；`enhancedDays` 另列 v2 热榜日期 |

日榜统计发布前 7×24 小时。新库榜取期间内创建的公开、非 Fork、未归档仓库，按累计 Star 排名。热榜先比较独立社区来源数，再比较 7 天涨星。HN、HelloGitHub 和 Linux.do 仍是 v1 热榜的讨论源；v2 另读阮一峰的正式期次目录，以首次发布期次文件的提交时间和内容为准，不读投稿 Issue。缺源时各榜独立判断是否发布，失败保留上一次成功内容。

每项使用 GitHub 数值 `id`。日榜 `rankChange` 只在较上次同榜上升、下降或新进前 20 时提供，值为有符号名次数或 `"new"`。上一期无法读取时省略该字段。`streakDays` 从本期起按 UTC 日历倒数，断档、不在前 20 或不可读即终止；同日重跑不增加天数。新版热榜使用已有的 v2 前期快照，升级前的日期使用同日 v1 快照。

日榜 `starsGained7d` 优先使用 `data/history/` 中真实历史基线（`estimated: false`、`source: "github-snapshots"`、`baselineAt`），其次才用带原链接和估计标记的 OSS Radar 数值。缺基线且无可信外部值时为 `null`。OSS Radar 不计为社区讨论来源。

## 月榜：按 UTC 自然月统计

`data/v1/monthly/YYYY-MM/{board}.json` 的 `window` 是完整 UTC 月区间，`monthly` 同时记录实际 `coveredFrom`、数据截至时间 `asOf`、实采天数 `observedDays`、各来源成功采集天数 `sourceDays`、`collecting` 或 `final` 状态。只有来自实际观测的月份才列入索引；定稿保留月末界线之前最后一次观测，不使用下月的 Star 回填。来源级 `partial` 或 `unavailable` 显示覆盖缺口。

- 月度新库榜使用月内单独采集的高星候选（不是日榜前 20），按各仓最后一次有效观测的累计 Star 排序。
- 月度热榜使用原帖发布时间，合并同仓改名并按规范化文章 URL 去重。先按独立来源数，再按去重讨论数排行；每仓最多附 20 条代表链接，完整去重讨论数为 `mentionCount`。不计算 7 天涨星。
- `data/monthly-inputs/` 保留原始观测与覆盖，不是客户端接口。部署前的旧输入可用于可靠的新库 Star 观测与原帖证据；旧输入未记录的热榜仓库指标不会回填为历史数据。

日榜 v1 维持旧来源与 schema；新版客户端校验正式周刊期次链接，并在 v2 日榜不存在时读同一期 v1。月份文件与日榜各自缓存。
