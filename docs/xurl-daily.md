# 用 xurl 采集公开帖子与核对费用

只想先看计划时，运行 [README 的离线预演](../README.md)。本页以自建的 `news` 为例。在仓库根目录运行命令，先激活虚拟环境。正文中的 `YYYY-MM-DD` 指北京时间报告日，账单按 UTC 核对。

## 准备自己的配置

1. 将 [example.yaml](../profiles/example.yaml) 复制为 `profiles/news.yaml`。文件名和 `profile: news` 一致。使用 `--profile news`，也可用 `--profile-file 路径` 指定文件。未指定名称时程序默认找 `crypto`，公开仓库没有这个配置。
2. 在 `source_identity` 填入自己的字符串列表 ID、名称、标签前缀和过滤条件。在 `xurl` 设置模式、查询组、翻页上限、日预算和预留。按需清空 `default_fold_authors`。给每个配置独立的 `work_subdir`（如 `news-daily-xurl`），不要复用示例工作目录。
3. `paths.reports_subdir` 相对 `wiki_root` 解析，用于寻找上期截止。这里可以是普通目录。显式设置 `wiki_root` 可避免使用默认的 Obsidian 路径。`roster_file` 相对仓库根目录，见[名单说明](../rosters/README.md)。`grok_pack_subdir` 相对数据根目录，按配置隔离。可选的 `legacy_grok_pack_subdir` 仅供旧数据回读。
4. 配置校验是共享的。即使只采集，也保留 `grok_box`、`editorial`、`collection_policy.allow_paid_x_api: false` 及示例中的 v2 发布字段和运行依赖。换用自己的 Box 时再按 [Box 手册](box-v2.md) 核对所有目标路径。不要把密码或令牌放进 YAML。

### 选择查询范围

| 模式 | 会请求什么 |
| --- | --- |
| `list-only` | 列表及适用的补缺，`bot-only` 是兼容别名 |
| `search-only` | 只运行搜索组 |
| `full` | 列表和搜索组。搜索可能只取首屏，抽样达标仍可能有后页 |

列表后端默认 `xurl`。按需指定 `--mode`，检查列表过滤条件是否排除回复和转帖。需要固定窗口时传 `--cutoff 'YYYY-MM-DD HH:MM:SS'` 和 `--prev-cutoff 'YYYY-MM-DD HH:MM:SS'`。默认截止为当前北京时间减 20 秒，主窗为此前 24 小时。程序从配置的报告目录推断上期截止，格式或路径不同可能漏识别，重要任务应显式指定。较早的上期截止可能触发额外补缺，`--skip-gap` 可跳过。超出可查范围的缺口见 `unrecoverable_gap`。

## 先预演，再决定是否联网

```sh
python3 scripts/xurl_daily.py --profile news collect --dry-run
```

核对计划中的每个列表、关键词、分页上限、预算及预留。预演不检查真实账号是否有访问权。在线采集需要已安装并认证的 [xurl](https://github.com/xdevplatform/xurl)，网络补读及代理检查还需要 curl。可用 `XURL_BIN` 指定可执行文件。设置 `XURL_APP` 为已配置的应用名称，不填写凭据。

### 首次登记计费目录

以下命令只在本机登记已有应用。示例使用默认的 `data/`。同一付费应用要固定使用一个规范数据根，避免预算和费用记录分散。

```sh
python3 scripts/xurl_daily.py register-billing-root --app "${XURL_APP:?}" --data-root "$PWD/data"
```

自定义 `--data-root` 时使用同一绝对路径贯穿登记、采集和对账。发现登记冲突先核对旧目录，不要删注册表或切换应用来重试。旧的作者缓存可用 `python3 scripts/xurl_daily.py migrate-author-cache --dry-run` 先检查合并计划。

### 在线采集（可能扣费）

确认时间窗、应用、费用与预算后再运行。命令会采集、校验并生成阅读稿。只要原始数据时用 `fetch`，或给 `collect` 加 `--skip-digest`。

```sh
python3 scripts/xurl_daily.py --profile news collect --app "${XURL_APP:?}"
```

### 已有快照，严格离线复读

```sh
python3 scripts/xurl_daily.py --profile news collect --offline-only --date YYYY-MM-DD --no-fold-authors
```

此命令不请求 X。没有有效快照、摘要校验失败或显式参数与原件冲突时停止。不要用 `--reuse-existing` 代替严格离线模式，前者在没有快照时会进入采集。用 `--reuse-existing --dry-run` 可以只检查可复用性。

## 找到结果并判断是否完整

在 `data/<work_subdir>/YYYY-MM-DD/` 查找以下文件。

| 文件 | 用途 |
| --- | --- |
| `manifest.json`、`tweets_merged.json` | 核对配置、窗口、去重帖子、覆盖范围、运行 ID 和内容摘要 |
| `digest.md` | 按主窗、补缺、截止后和窗外证据分组阅读，对照终端和清单中的 Run ID 与 Snapshot SHA256 |
| `pages/`、`pages/queries/`、`runs/` | 保留分页、补查、每次采集和合并的历史版本 |
| `articles/`、`fx_runs/` | 看长文、补读结果和缺失原因 |
| `budget_policy.json`、`cost_ledger.jsonl`、`credit_runs/` | 当日预算、估算和余额对账，只留本机 |

检查 `run_status`、`coverage.incomplete_groups`、`omitted_sources`、历史缺口及每组的 `stop_reason` 和 `has_more_token`。成功退出仍可能是 `partial`。列表翻完不代表所有来源都完整。标准目录的受支持配置可另行[合并每日推文包](tweet-packs.md)。

### 可选参数与异常

- `--cutoff 'YYYY-MM-DD HH:MM:SS'` / `--prev-cutoff 'YYYY-MM-DD HH:MM:SS'`：显式固定北京时间截止与上期截止。
- `--mode {full,list-only,bot-only,search-only}`：覆盖默认模式。
- `--budget-usd <美元>` / `--list-budget-usd <美元>` / `--list-max-pages <N>` / `--max-search-results <N>`：按需调整预算与翻页/组容量。
- `--resolve-authors {auto,all,none}`（默认 `auto`）、`--author-min-engagement <N>`（默认 `0`）、`--search-author-min-engagement <N>`：控制未命中缓存的作者补查策略与列表优先阈值。
- `--extra-query '<查询式>'`：在本次 `fetch` 内追加一次性关键词查询（可重复）。
- `--auth {app,oauth2,oauth1}`、`--username <用户名>`（仅 `oauth2` 有效）、`--no-fx`：覆盖认证方式或关闭第三方公开补读。
- `--list-backend {xurl,fx-hybrid}`（默认 `xurl`）、`--roster-file <path>`、`--allow-partial-roster`、`--fx-max-fallback-handles <N>`：实验性免费 FxTwitter 时间线主扫 + 有界付费回退；关闭 Fx（`--no-fx` / `XURL_NO_FX=1` / `--auth oauth1|oauth2`）时禁止 `fx-hybrid`，非 `complete_snapshot` 名单默认拒绝（传 `--allow-partial-roster` 时永久标 `partial` 且复用历史非完整快照会在摘要与 `digest.md` 头部披露受限），超出 `--fx-max-fallback-handles` 时熔断全部后续付费路径（含 `search`、`gap` 与作者查询，严格 0 预留/0 付费）。

- 同目录已有有效快照时，相同或更早截止会在正式采集前被拒绝。补证用 `query` → `merge`，推进截止才重跑 `fetch`，新基线不会自动继承旧补查。
- 退出非零时对照本次 stderr 与截止。整窗过期或计划任务全未成功时查 `last_failed_run.json`，出现 `Fetch PROTECTED` 时查 `manifest.partial.json` 和 `tweets_merged.partial.json`。这些文件可能来自之前的失败。不要把仍可读取的旧快照当成本轮成功，也不要用残稿覆盖旧日报。先查 `cost` 和未决预留，再决定是否补采。

## 查证和阅读

`query` 需要一个标签和查询条件。下面是两种**可能收费**的用法，按需单独选用。先将 `DAY` 设为实际报告日，`POST_IDS` 设为英文逗号分隔的帖子 ID。保持同一应用、配置、报告日期和采集基线。

```sh
python3 scripts/xurl_daily.py --profile news query --app "${XURL_APP:?}" --date "${DAY:?}" --tag by_ids --tweet-ids "${POST_IDS:?}"
python3 scripts/xurl_daily.py --profile news query --app "${XURL_APP:?}" --date "${DAY:?}" --tag releases --query '"release notes" -is:retweet' --max-pages 1
```

核对 `pages/queries/` 中的缺失记录，用 `merge` 合并同一次采集的补查结果，再离线更新阅读稿。以下操作不请求 X。

```sh
python3 scripts/xurl_daily.py --profile news merge --date "${DAY:?}"
python3 scripts/xurl_daily.py --profile news collect --offline-only --date "${DAY:?}"
python3 scripts/xurl_daily.py --profile news summary --date "${DAY:?}" --digest --sort time
```

`summary` 默认只显示前 100 条、每条 320 字。使用 `--digest` 取消这两项截断，长输出可加 `--out` 写入 Markdown 文件。按需使用 `--source`、`--fold-authors` 或 `--fold-short`。查看指定历史文件可用 `--snapshot`，缺少配套清单时不能据此证明已验证。作者缓存可用 `python3 scripts/xurl_daily.py --profile news seed-authors` 预填。需要官方核验时才用 `lookup-users --user-ids`，可能产生费用。

## 公开帖子与长文补读

列表和关键词搜索继续用 X 官方 API。公开日报的 `fetch` 和 `query` 默认向 [FxTwitter v2](https://docs.fxembed.com/api/introduction/) 查询所需的数字 ID，不发送 X 令牌。**仅用于公开帖子和用户**。涉及非公开资料或不希望把 ID 发给第三方时，加 `--no-fx` 或设置 `XURL_NO_FX=1`。显式 `--auth oauth1`、`--auth oauth2` 或指定用户名也会关闭第三方请求。未指定认证方式时，脚本无法识别 xurl 最终选用的凭据。

- **作者**：`fetch` 先查本地缓存，再按原有名单和互动阈值用 FxTwitter 补用户名，失败项才进入官方用户查询。来源优先级为 `users_api > entity_url > fxtwitter > grok_pack`。如果要用官方数据核验 Fx 映射，用 `lookup-users --user-ids <用户ID>`，可能产生费用。禁用 Fx 时不会用 Fx 映射跳过官方补查。
- **单帖**：`query --tag by_ids --tweet-ids <帖子ID列表>` 先复用本期已校验的官方 `note_tweet` 全文，再向 FxTwitter 补读，仅缺失 ID 进入官方预算检查。多个 ID 用英文逗号分隔。实战中 FxTwitter 命中时可免费取得引用帖正文及作者（有效的 `fx_author` 映射写入 `author_cache.json`，来源为 `fxtwitter`），缺失 ID 仍可能触发付费回退。部分成功且预算不足或预检受阻时保留成功页，命令以非零码退出。查看 `pages/queries/` 中的 `missing_ids`，再运行 `merge`。同一帖有官方记录时保留官方字段和所有来源标签。Fx 页中可用的引用原文单列在 `fx_quote`，不计入抓取帖数。
- **作者串**：`query --tag thread_check --query 'from:账号 conversation_id:首帖ID -is:retweet'` 可以省略末尾排除条件，前两项可交换。仅这种未指定排序的查询先试 FxTwitter。严格核对根帖、作者、回复链和时间窗。坏链、仅有首帖、窗内为空或超出查询容量时回退原搜索。成功也无法证明包含全部分支，`merge` 后整份报告显示 `partial`，查看 `incomplete_groups` 区分作者串和列表缺页。需要官方检索时在本次查询加 `--no-fx`。已合并的补证记录会保留。
- **X Article**：自动按承载帖补正文，核对帖子、作者和文章 ID。独立文件 `articles/<帖子ID>.json` 保存抓取时间、标题、正文和原始文章结构。摘要显示标题和路径；若文章为 `partial`（含 `[MEDIA]`、`[TWEET]` 或 `[UNAVAILABLE]` 占位），`fetch`/`fetch-articles` 的 `[Fx] article` 汇总会标出 `(partial=N)`（`fetch-articles` 成功提示同步注明 `N partial`、退出码仍为 0），`summary` 的 `Article:` 行只读显示 `[partial: <issues>]`。无匹配正文时标出缺口，文章链接或预览不当作全文。重用缓存不代表作者此后没有改稿。

文章中的代码块可能只存在于 `content.entityMap`。解析器按正文块顺序，用 `entityRanges[].key` 匹配实体的 `key`，原样保留 Markdown 代码围栏、语言和缩进。遇到 `[MEDIA]`、`[TWEET]` 或 `[UNAVAILABLE]` 时，文件中会标记 `partial` 并列出 `issues`，需要对应内容时回原页核实。文章缺项与日报的列表覆盖状态分开记录。

`summary --date YYYY-MM-DD --article 帖子ID` 读取已有文章。只有缺文时才执行联网的 `fetch-articles --date YYYY-MM-DD`。它写入本地旁档，无需重跑采集。

## 费用与余额

下面两条命令都只读本地数据。第一条查报告日，第二条按 UTC 计费日跨配置汇总。

```sh
python3 scripts/xurl_daily.py --profile news cost --date YYYY-MM-DD
python3 scripts/xurl_daily.py --profile news cost --all-profiles --utc-day YYYY-MM-DD
```

`fetch`、`query` 和 `lookup-users` 自带对账。首次付费请求前和命令退出时分别读取一次 [X Credits API](https://docs.x.com/x-api/usage/get-usage-credits)。多页和自动作者补查共用同一对余额。每条命令结束后看 stderr 的 `[X credits]` 行，按运行 ID 在 `cost` 的 `credits.runs` 中查详情。余额探测不计入本地帖子和用户读取次数。

- `balance_drop_usd` 是本次前余额减后余额。负数表示净增加。`estimated_increment_usd` 是该目录按应用、UTC 日和资源 ID 去重后的新增估算。
- `matched` 表示差额与估算吻合。`cent_precision` 表示余额只显示到分，正差额与半美分尾数的估算相差半美分，单列为精度差异。`review` 要看 `reason`。例如读到了帖子但余额没有变化，不能直接认定免费。
- `observed_net_decrease_usd` 合计各命令窗口的账户净减少，排除命令间隔。`matched_subtotal_usd` 仅汇总精确匹配的命令。只有报告目录的所有有效命令都匹配，`reconciled_usd` 才给出完整合计。旧账、缺测、未决或损坏时不要把空值当零。原有 `est_cost_dedup_usd` 始终是估算。
- **低余额预警**：`XURL_LOW_BALANCE_USD` 控制余额预警阈值（默认 `10.0` 美元，设 `0` 关闭），`cost` 可用 `--low-balance-usd` 临时覆盖。`fetch`/`query`/`lookup-users` 拿到有效余额且低于阈值时向 stderr 打印预警；`cost` 在 `credits.balance_alert`（及 `--all-profiles` 顶层 `balance_alert`，按 `app` 分组且不累加跨应用余额）汇报最新已保存的校验余额与观测状态（预检阻断时没有新增余额回执），低于阈值时同样在 stderr 输出单行提醒（保持 stdout 纯 JSON）。`balance_alert` 与 stderr 预警均含付款账户总余额，勿公开分享。

### 看免费命中和回退

读 `cost` 输出的 `fxtwitter`。每次有补读活动时，`fx_runs/` 独立记录成功、缓存和缺口。免费请求不写 X 付费账本，也不触发余额探测。

- `counts` 的 `hits`、`cached`、`misses` 分别为取回、复用和未命中数。Thread 命中按窗内帖数，失败按串数。缺口不一定产生付费，`fallback_ledger_calls` 统计关联的官方回退调用记录，含失败。用 `credit_run_id` 对照本目录账本和余额窗口。
- `estimated_avoided_read_upper_bound_usd` 为按[公开费率](https://docs.x.com/x-api/getting-started/pricing)估算的读取价值上限。按应用、UTC 日、类型及 ID 去重，扣掉已在可见 X 账本读取的资源。文章和本地复用不计金额。此值没有考虑原预算能否买下全部结果，也无法证明官方搜索会返回相同的帖子。无法归属、记录损坏、有相关未决预留或没有补读记录时留空。

北京时间 08:00 对应 UTC 零点。跨目录资源重叠可能导致单目录估算与实扣不同。在 `cross_directory_utc_dedup` 检查证据是否完整。出现 `review` 时不要把差异视为已核销。跨配置估算请用 `--all-profiles`，不要直接累加各目录。需要同一应用的跨配置日预算时，使用标准目录、显式应用名和一致的 `XURL_APP_UTC_BUDGET_USD` 设置。

## 代理与付费前连通预检

先检查当前代理环境、认证方式与计费根。传输失败可能留下未决预留，查清 `pending_reserved_usd` 和对应回执再重试。网络不可用时可单独离线复读已有快照。

- **统一代理继承与对齐**：脚本按 Go 1.24.13 `httpproxy` 语义解析单次代理计划（支持 `*.domain` / `.domain` / `host:port` / IP / CIDR，未显式设置时在 macOS 自动只读继承系统代理），并同步双写大小写变量传给 `xurl`，同时对 `curl` 显式传 `--noproxy` 与 `socks5h://`（统一代理端 DNS，不把凭据放命令行参数）。大小写冲突、仅设 `ALL_PROXY` 未设 `HTTPS_PROXY` 或非法代理 URL（含多 `@` 与无效百分号编码）会直接报错，不静默降级直连。FxTwitter 仅在实际发起外部请求时懒解析代理，代理配置错误会阻断付费回退而非静默吞成未命中。受限沙箱读取不到系统代理时，仍需显式传入 `HTTPS_PROXY` / `HTTP_PROXY`。
- **付费前预检与止损**：首次写入付费预留前，先以同客户端 `xurl --auth app /2/usage/credits` 验证连通与 TLS：余额返回成功直接放行；明确 X 结构化业务错误（`400/401/403/404/422/429/500`）降级为 `balance_unavailable` 继续；超时或无 JSON 的 `Service Unavailable`/`Bad Gateway` 仅同客户端有界重试一次，未知 JSON、重试后仍失败或命中 `x509:`/`proxyconnect` 等确定性传输故障则直接阻断（零预留、零回执）。仅当本地缺少 app-only 凭据（`TokenNotFound`/`NoAuthMethod`）时，才补做一次总时限 8 秒的无认证 `curl` 连通检查（需要同客户端 Go TLS 探活时请为 `--app` 配置 app-only bearer）。付费阶段一旦中途遇到 `UncertainXurlOutcomeError`，异常与账本会保留先清 ANSI/控制字符再脱敏、压缩 URL 查询串并屏蔽响应正文的真实根因摘要（如 `EOF`、`dial tcp`、`503`），`fetch` 立即中止后续付费分组（标 `skipped_uncertain_outcome`）并以非零码退出（按上文「找到结果并判断是否完整」与「可选参数与异常」区分全失败与部分结果）；后置余额采样失败永不破坏已付费命令的 `finished`/`sha256` 回执。

## 并发与异常

FxTwitter 每批最多 3 个并发，瞬时错误最多重试一次，收到 429 后该批停止派发新请求。作者和帖子补查每批限时 20 秒，文章补抓在释放付费锁后进行，每批限时 45 秒。补文失败可用 `fetch-articles` 重试。

使用明确的 `--app`。同一报告内的补查可继承已登记的应用。余额查询使用该应用的 `--auth app`。未能确认应用、查询失败、分量增加或余额触底时，保留估算与可用证据，不能确认归属。前查通过但没有真正预留的窗口标为 `no_request`，排除出合计。

同一台机器、同一规范 `DATA_ROOT` 内，即使应用名、输出目录或作者缓存不同，也通过 `<DATA_ROOT>/xurl-daily/.credits.lock` 依次执行可能扣费的阶段。等待上限默认为 600 秒，可用 `XURL_CREDIT_LOCK_TIMEOUT` 设置秒数。超时不会发起付费请求。搜索窗口排队后超出七天范围时重新选取有效时间。预演、缓存全命中、预算预检拒绝、合并、摘要、成本查询和自检不会请求线上余额。

`credit_runs/<运行 ID>.json` 在报告数据目录内保存余额，勿公开分享。中断后遗留的 `in_progress` 或无配对账本需要核查。可以在 [开发者控制台](https://console.x.com/) 对照 UTC 日期、资源数和金额。X 返回付款账户的净余额，延迟入账、外部调用、自动充值、赠额到期和跨日报资源去重均可能影响差额。即使吻合，也不能证明每笔费用只来自这条命令。此前未记录余额的运行无法倒推。

### 混合列表的禁付与复用

混合主扫遇到接口契约异常或兜底人数超限时，本轮即停止全部后续付费，包括可兜底账号、搜索、额外组、补漏与作者查询。详见 fx_hybrid 的 paid_blocked、paid_block_reason 和 skipped_fallback_handles。没有成功新页写 last_failed_run.json。已有正式快照时保护旧版。首跑仅在部分契约错误、有免费帖、未超限、没有付费候选任务且显式关闭作者查询时允许生成可合并的 partial，其余禁付首跑只留诊断并非零退出。独立的 query 按自己的预算执行。

自动预热只读取规范日期命名的普通 JSON 文件，排除候选和软链。同名损坏包不会回退到旧目录。v2 证据包需通过完整性检查，只从主窗提取作者。显式 --from-file 仍可传自备的非日期文件。

## v2 本地计划和离线复查

新 fetch 把当次模式、目标窗、实际窗、查询、排序和页数上限记录在 `collection_plan`。单页搜索和 extra 属于抽样，列表、补漏和兜底的页数均为上限。有后页的合规抽样可为 `plan_status=met` 且 `run_status=partial`。免费名单未能证明官方列表完整，另列限制。无计划的历史快照显示 legacy_unknown。补查、领入的历史查询和跨基线证据单列。补读无权填平初次采集缺口。

保留 `runs/` 下原 fetch 与每次 merge 的成对清单、推文以及 `pages/` 中对应原始页。摘要、合并和复用均会校验绑定，缺件或不匹配时停止，换目录保留现场。旧快照按旧规则读取。空快照不会再显示为 partial 警告。collect 的 --offline-only 继续零请求。

### 名单影子实验

第三方时间线接口可能失败或截断。全部账号返回 404 时按接口契约异常处理，不放大请求范围。只有经过验证的完整名单和有效对照样本才能用于估算节省。

`scripts/xwire_shadow.py` 为独立的实验工具。以下步骤仅供未来小样本重新验收后使用，不参与 collect。每次运行先指定 `--profile NAME --experiment ID`，实验文件仅写入 DATA_ROOT/fx-shadow/NAME/ID。它不会收集官方页、查作者、写共享缓存、记付费账、发布或切换后端。

1. 确认名单使用完整 JSON 快照。须有 profile、list_id、source、带时区的 exported_at、pagination_exhausted 为真、roster_completeness 为 complete_snapshot、count 及 members 数组。每人须有字符串 id 和 handle。名单变动另开实验。小样本真实核验通过后，人工验收记录须列出 profile、证据位置 evidence，逐项填写 endpoint、identity、replies、retweets、long_text、pinned、pagination。未验证不能填写 true。
2. 用 `init --probe-review FILE --critical HANDLE ... --high-volume N` 事前固定名单、重点账号、高活跃日标准及项目估价参数。后续复用本来就采集的、相同名单版本的官方穷尽列表。用 `pair --date YYYY-MM-DD --baseline DIR` 指向该日输出目录。仅调用免费时间线，最长预算 90 秒。记录中断、未知基线、429、截断、身份和每账号差集。空数组和最老帖子均不能证明穷尽。成员变化、删帖、查询时差除非有独立证据一律原因未知。
3. `summary` 汇总全部实验日。门槛为至少 7 个有效日、500 帖、覆盖高活跃日、总召回至少 99%、单日至少 98%、重点账号无漏帖、无身份或契约错误、无超时熔断、预计列表成本降幅至少 30%。按每批 10 人、2 页、每页 100 帖计算兜底毛成本上界。实际净节省始终未核算。达到门槛只允许提出受控对照建议。官方增采、付费导出、真实兜底及后端切换均需另行授权。
