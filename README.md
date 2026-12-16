# 始祖鸟德国站监控（正价站 + 奥莱）

定时抓取始祖鸟德国正价站和奥莱的商品与库存数据，发现上新、降价、补货后通过 Bark 推送到 iPhone。用 GitHub Actions 免费运行。

## 能做什么

| 功能 | 说明 |
|---|---|
| 两个站点 | 正价站 `arcteryx.com/de`、奥莱 `outlet.arcteryx.com/de`，全站扫描（男、女、配件、背包、鞋） |
| 全站动态 | 上新 / 老款新配色 / 降价 / 售罄后重新上架，每个站点合并成一条推送；上新会列出价格、几折、所有颜色，以及你的尺码哪些颜色有货 |
| 折上折 | 奥莱全场在折扣价上再打折（如黑五再打 85 折）时，识别为「活动开始」单独提醒：再打几折、多少款参与、你的尺码有货且折扣最大的几款；活动结束也会提醒 |
| 首页横幅 | 奥莱首页大横幅、顶部通知条文字变了就推一条（活动预告常先出现在这里） |
| 关注清单 | 按关键词或商品链接关注，精确到**尺码和颜色**。补货、新上架商品符合条件、降价时单独推送，级别为 timeSensitive，**在专注模式下也能收到** |
| 每晚日报 | 汇总当天各站变化、折扣最大的几款，以及你关注的商品现在有没有货 |
| 不刷屏 | 首次运行只记录当前状态（基线），之后有变化才推送；抓取失败要**连续 3 次**才提醒一次，恢复后再提醒一次 |
| 防误报 | 商品连续两次不在列表才算下架；颜色只有从没出现过才算新配色；降价只推近 60 天新低，或者原价卖了一天以上之后再次打折（会注明 60 天内最低价）；商品数量突然剧变先忽略两次（如果只是一下子多了很多、老商品都还在，比如奥莱进一大批货，确认后照常推上新，最多分 4 条推送）；详情页偶发 404 保持原状态 |
| 多人 | 自己和朋友各用各的 Bark，各设各的关注清单 |

推送样例：

```
🔥 奥莱折上折开始了：约再打 8.5折
152/173 款降价，约在原折扣价上再打 8.5折。
男款折扣最大（M码有货）：
• Delta Hoody Men's €112.20（5.1折，原价€220）
    M码有货：Mantis / Tatsu
• Gamma MX Jacket Men's €208.25（5.9折，原价€350）
    M码有货：Dk Stratus、Spotlight
…男款共 91 款参与
```

```
奥莱：上新 2 · 降价 1
🆕 Squamish Hoody Men's €120（6折，原价€200）
    颜色：Black Sapphire、Fluidity、Habitat｜M码有货：Black Sapphire、Habitat
📉 Beta Jacket Men's €280→€238（6折，原价€400）
```

点推送会直接打开商品页面。

## 部署步骤

1. **装 Bark**：在 App Store 装 [Bark](https://apps.apple.com/app/bark-customed-notifications/id1403753865)，打开后复制首页的推送链接（形如 `https://api.day.app/xxxxxxxx/...`）。
2. **建 GitHub 仓库**：建议设为 **Public**。公开仓库的 Actions 免费且不限分钟数。私有仓库每月只有 2000 免费分钟，每 10 分钟跑一次约需 4300 分钟/月，会超额。如果要用私有仓库，把 `.github/workflows/monitor.yml` 里的 cron 改成 `3-59/30 * * * *`（每 30 分钟）。
3. **上传文件**：把本项目全部文件传到仓库，包括 `.github/workflows/monitor.yml`。
4. **添加 Bark 密钥**：仓库 Settings → Secrets and variables → Actions → New repository secret，名称填 `BARK_ME`，值填第 1 步复制的链接（只填 key 也行）。朋友的用 `BARK_FRIEND_A`、`BARK_FRIEND_B`、`BARK_FRIEND_C`，与 `config.yaml` 里的 `bark:` 一一对应（这几个名字已经写进 workflow，超过 3 个朋友要在 `monitor.yml` 的 env 里照样加一行）。
5. **允许写回状态**：Settings → Actions → General → Workflow permissions，选 **Read and write permissions** 并保存。
6. **连接测试**：打开 Actions 页 → 左侧选「始祖鸟监控」→ Run workflow，mode 选 `test`。手机收到「🧪 连接测试」并且两个站都显示 ✅，说明能正常抓取。
7. **建立基线**：再手动运行一次，mode 选 `run`。手机会收到「始祖鸟监控已启动」和「📋 关注清单已生效」。
8. 之后会自动运行：**每 10 分钟**检查一次，**每晚 20:07**（柏林冬令时，夏令时为 21:07）发日报。

> 不想公开关注清单：把整个 `config.yaml` 的内容放进名为 `MONITOR_CONFIG` 的 Secret，程序会优先读取它，仓库里的 `config.yaml` 可以删掉。注意 `state/watch.json` 里仍会出现订阅人名字和规则名，公开仓库里用昵称即可。Bark key 只在 Secrets 里，不会公开。

## 改配置

所有设置都在 `config.yaml` 里，改完提交即可，下次运行生效。

**feed（全站动态，不指定款式）**

| 字段 | 含义 |
|---|---|
| `new_products` | 推送哪些站的上新，如 `[outlet, main]` |
| `new_colours` | 老款新配色 |
| `price_drops` | 降价（正价站开始打折 / 奥莱继续降价） |
| `back_in_catalog` | 售罄下架后重新上架 |
| `promo` | 全场折上折开始/结束，如 `[outlet, main]`。判定方法：3 小时内三成以上商品同时降价 |
| `banner` | 首页活动横幅变化，目前只支持 `[outlet]` |
| `gender` | `mens` / `womens`，不分性别的配件、背包照常推送 |
| `sizes` | 如 `[M]`：推送里标出 M 码哪些颜色有货，有货的排前面；鞋、帽子、背包没有 M 码，不受影响 |
| `max_price` / `min_discount` | 只推价格不高于 X 欧 / 折扣至少 X% 的商品 |
| `skip` | 不推的类型，可选 `短袖`（含背心）、`裤子`（含短裤、背带裤）、`鞋`，按商品名识别 |
| `series` | 只推这些系列：商品名里有其中任一个词才推，比如 `[Beta, Atom, Toque]`；不写就不限。没推的会在推送末尾提一句数量 |

**watch（关注清单，精确到尺码）**

| 字段 | 含义 |
|---|---|
| `name` | 规则名，会显示在推送里 |
| `site` | `outlet` / `main`，不写表示两个站都看 |
| `url` | 直接贴商品链接，只看这一款 |
| `keywords` | 名称里必须**同时**包含的词，如 `[beta, jacket]` |
| `exclude` | 名称里不能出现的词，如 `[pant]` |
| `gender` | `mens` / `womens` |
| `sizes` | 尺码，写法与官网一致：`M`、鞋码 `42 2/3`、裤子 `32` 或 `32-R` |
| `colours` | 颜色，写官网显示的颜色名；双色款写其中一个也行：`Black` 匹配 `Black`、`Black / Mongoose`，不匹配 `Black Sapphire` |
| `max_price` | 折后价上限（欧元） |
| `min_discount` | 最低折扣，`30` 表示至少便宜 30% |
| `price_only` | `true`：已经买了的东西，只在降价时推送，补货不推 |

规则改动后会被当作新规则：重新发一次「关注清单已生效」，不会把已有商品当成补货推送。

**加朋友**：`config.yaml` 末尾有一段注释掉的「朋友A」模板，去掉每行开头的 `# ` 并改 `name`、尺码等，再到 GitHub 添加同名 Secret（`BARK_FRIEND_A` / `B` / `C` 已预留）。超过 3 个朋友时，除了复制一段配置，还要在 `.github/workflows/monitor.yml` 的 env 里加一行 `BARK_XXX: ${{ secrets.BARK_XXX }}`。`daily_digest: false` 可以关掉日报，`admin: true` 的人会收到抓取失败等系统消息。

## 关于"实时"

这是**准实时**，不是秒级：

- GitHub 定时任务最短间隔 5 分钟，整点前后经常延迟十几分钟。
- 有关注清单时监控是持续运行的（清单为空时每次只完整检查一次）：一个任务连续跑 50 分钟，每 10 分钟完整检查一次（上新、降价、活动），关注清单每 `quick_watch_minutes`（现在是 1）分钟查一次；下一个任务排队接班，中间只空出一分钟左右。补货最晚约 2 分钟推送，点开推送直接是补货的颜色。
- 网站本身也有缓存：列表接口缓存 15 分钟（max-age 900），详情页的 CDN 缓存最长约 1 小时。
- 列表接口的价格会滞后：只有部分颜色打折时，列表里经常还是全部原价（2026-11 的 Gamma MX Hoody 就是这样）。
  所以正价站这类「有人关心降价」的商品，价格改用 `catalog.getProductPrices` 校正：每次运行查 `price_checks_per_run` 个（默认 80），
  轮流覆盖，男款大约 30 分钟查完一圈。第一次校正出来的折扣只推降价，不算「全场打折开始」。

适合关注奥莱上新、等打折、等自己的尺码补货。热门款几秒钟就卖空的抢购场景，这个工具不够快。

## 被拦截怎么办

始祖鸟网站用了 Fastly、Signal Sciences WAF 和 Kasada 反爬。已在浏览器里验证过：不带 cookie 的普通请求可以拿到数据（程序还会用 curl_cffi 模拟 Chrome 的网络特征），但 GitHub 的机房 IP 仍有可能被拦。

**症状**：收到「⚠️ 正价站已连续 3 次抓取失败：HTTP 403……」，或者连接测试显示 ❌。

**对策**（按顺序尝试）：

1. 降低频率：cron 改成每 20～30 分钟。
2. 把 `max_detail_pages` 调小（比如 15）、`price_checks_per_run` 调小（比如 40），减少每次的请求数。
3. 改到自己电脑或 VPS 上运行（家庭宽带 IP 一般不会被拦）：

```bash
cd arc-monitor
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
BARK_ME="https://api.day.app/你的key" .venv/bin/python -m arcmon test
BARK_ME="https://api.day.app/你的key" .venv/bin/python -m arcmon run
```

macOS / Linux 用 crontab 每 10 分钟运行（`crontab -e` 加一行，路径换成你的）：

```
*/10 * * * * cd /Users/你/arc-monitor && BARK_ME="https://api.day.app/你的key" .venv/bin/python -m arcmon run >> monitor.log 2>&1
7 20 * * * cd /Users/你/arc-monitor && BARK_ME="https://api.day.app/你的key" .venv/bin/python -m arcmon digest >> monitor.log 2>&1
```

注意：电脑合盖睡眠时 cron 不会运行。需要 24 小时在线就用 VPS。

## 本地测试

```bash
python -m arcmon test --dry-run     # 测试能否抓到数据，只打印不推送
python -m arcmon run --dry-run      # 完整跑一次，打印推送内容（会写 state/）
python tests/test_monitor.py        # 离线模拟：用真实抓到的接口数据模拟上新、降价、补货、被拦截
```

## 注意事项

- **60 天无活动**：公开仓库 60 天没有任何活动时，GitHub 会停用定时任务。本项目在状态变化时会自动提交，通常不会触发；如果被停用，到 Actions 页点 Enable workflow 重新启用即可。
- **网站改版**：接口结构变了程序就会失效，这时会收到抓取失败提醒，需要更新代码。
- **克制使用**：每次运行约 14 个列表请求，再加最多 `max_detail_pages` 个详情页请求和 `price_checks_per_run` 个价格请求，请求之间有随机停顿。请勿把频率调得很高。仅供个人使用，请遵守网站条款。

## 文件结构

| 路径 | 作用 |
|---|---|
| `config.yaml` | 站点、订阅人、全站动态、关注清单 |
| `arcmon/fetch.py` | 抓取：列表接口 `/api/catalog.getProductListingPage`、实时价格 `/api/catalog.getProductPrices`、详情 `/_next/data/.../shop/<slug>.json` |
| `arcmon/monitor.py` | 对比快照、处理关注规则、日报、连接测试 |
| `arcmon/notify.py` | 推送文案、Bark 发送 |
| `arcmon/config.py` | 读取配置、匹配规则 |
| `arcmon/state.py` | 读写 `state/` 快照与事件日志 |
| `state/` | 运行时自动生成：商品快照、关注状态、近 8 天事件（供日报使用） |
| `.github/workflows/monitor.yml` | 定时任务：每 10 分钟运行 + 每晚日报 + 手动 test/run/digest |
| `tests/` | 离线测试与真实数据样本 |
