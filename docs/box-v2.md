# Box v2 运行与验收

## 当前入口和换版

仅在具备 X 连接器、可核验的 Mac 文件传输能力和可用的 Box 工作目录时安装。若只需要本地采集，参见 [xurl 手册](xurl-daily.md)。先按 [README](../README.md) 演练。示例使用隔离的 `shadow`。为自己的配置设置独立工作根、设备标识、名单、投递目标及依赖文件路径。正式版与演练版分开，禁止覆盖旧发布目录。

1. 有自己的本地配置后，运行两次 `python3 scripts/render_prompt.py --all` 比对产物，逐份执行 `python3 scripts/render_prompt.py --verify-preflight build/prod/manifest-<profile>.json`。隔离版改用 `build/shadow/`。保留前版清单摘要供比对。没有可信基线时，`--check-drift` 无法证明无变化。
2. 使用可信 Mac 新规则的 [B3](../templates/grok-core-runbook.md) 核对旧版与新清单。仅空根首装创建 0700 工作根及 control、0600 稳定锁。已有根仅打开 `control/profile.lock`，丢锁即停。持锁校验兄弟目录整版，`trusted.sha256` 用 Mac 清单原字节的 SHA-256，权限 0400。已经安装的旧版若无锚，须有可信旧发布物逐项核实。不要对现场未知内容自行签认。
3. 即使新旧均为 `releases/r1`，也要保留旧目录、完整换入、复核后解锁。失败恢复旧目录。别覆盖原文件或改动 `control/trusted.json`。后者由旧引导器维护，仅用于匹配的冻结版。换版后直跑，回退引导方式须恢复原整版。Mac 离线只可复用完整已验版。渲染不会改写远端任务，现场须核对任务入口与目录。
4. 从清单指定的安装目录运行 `python3 -I -B process_x_pages.py`。顺序为 `init-run → stage-page → preview → seal → verify`。锁忙、哈希不符、依赖缺失或多余时停止。正式运行包只需要入口、`xwire_run.py`、`xwire_bundle.py` 和 `check_links.py`。作者与引文在封存时一起核验。独立作者检查脚本仅供本地诊断。
5. 保留上期封存包，以 `--parent-bundle` 和可选的 `--parent-brief` 续采，`--prev-cutoff` 取上期有效截止。确知首次用 `first`，无法确认用 `unknown`。已移除 `--parent-state`。历史热点缺口只留证，不自动重试。只有同策略、同查询、同窗、有时间回显且穷尽无尾才可消除。历史未结时，本期计划可以达标，整体仍可为 partial。

- 旧版回滚文件仍按固定哈希独立核验。执行 `python3 scripts/render_prompt.py --profile-file profiles/legacy/<profile>.yaml --verify-preflight build/manifest-<profile>.json`。清单、原始页、截图、内部工具消息不入 Git。
- 按渲染的 B1–B3 命名。列表、空档、搜索、计数均用 UTC 起止秒作切片名。响应支持 data、includes.users 和 meta。首次 preview 固定主列表，若主列表须改就换运行 ID。不复用无来源旧页。声明热点、追加屏、按 ID 补读后再次 preview 冻结选择，再存对应响应，最后一次 preview 后按同参数 seal 并传最终稿。仅当该命令成功时使用其返回路径。产物在 `<environment>/<profile>/candidates/<run_id>/`，包含封存包、简报及最后原子发布的索引。同日重跑以最近封存包的 effective_cutoff 为 P，未知写 unknown，旧版本与原始页独立保留。预览层重新核对旧基线。倒退或退化的候选保留在运行目录。
- 独立复验用 `python3 box_tools/v2/process_x_pages.py verify PACK --profile NAME --date YYYY-MM-DD --brief REPORT`。不传稿件时两项为 null。原件哈希与当前引文核验分别报告。包体与回执的摘要只验证一致性，非数字签名。原页没有回显的参数归为声明值或未知。原件缺失时不得把事后网络补读记作历史复现。
- 启用条件按 B5 做真实样本、最大预计体积、复制回读、明确缺失与拒绝、同日退化、单写者、各配置及中断演练。保存成功字节数和耗时。演练前不得启用正式覆盖。清理是 Box 运维动作，按北京时间当日及前六日保留，只处理受管文件，到期前披露未同步项。同步不具备双文件原子性。

## 存储和恢复

在目标文件系统上验证锁、权限、临时文件和同目录替换。跨挂载点移动可能报 `EXDEV`。发现权限或锁语义不符时停止安装，避免混用不同版本。一次读回不能证明跨重启持久性。更新失败时恢复整套旧发布物和匹配的引导方式，再验证清单与依赖。
