# xwire 开发约定

仓库维护 X 公开帖采集、费用核对、本地推文包和 Grok Box 规则构建。先读 [README](README.md) 选择入口。采集行为以 [xurl 手册](docs/xurl-daily.md) 为准，本地数据格式见[每日推文包](docs/tweet-packs.md)。文档和注释使用仓库相对路径或 `~/`，不写真实用户路径。

## 本地开发

无账号演练用 `profiles/example.yaml` 和 `rosters/example.*`。预演使用 `collect --dry-run`，复用已验证快照使用 `collect --offline-only --date YYYY-MM-DD`。没有有效快照时报告缺口。联网、收费采集或远端安装须获得对应授权。

修改 `scripts/`、`box_tools/` 或 `templates/` 后，运行并通过以下离线检查。

```sh
python3 scripts/xurl_daily.py --self-test
python3 scripts/test_xurl_fx_article.py
python3 scripts/test_xwire_arch.py -v
python3 scripts/test_tweet_packs.py -v
```

## 构建和数据

- 修改 `box_tools/`、`templates/`、本地 `profiles/*.yaml` 或 `rosters/` 后重新构建。有本地配置时运行 `python3 scripts/render_prompt.py --all`，逐份执行 `python3 scripts/render_prompt.py --verify-preflight build/prod/manifest-<profile>.json`，隔离配置用 `build/shadow/`。示例单独按 README 渲染和预检。
- `build/` 根目录的旧文件只供回滚，禁止用新构建覆盖。旧版按 [Box 手册](docs/box-v2.md) 单独核验。
- 名单须绑定配置和列表。实验性 `--list-backend fx-hybrid` 默认要求 `complete_snapshot`，只有显式传 `--allow-partial-roster` 才允许不完整名单，并标为 `partial`。
- 只公开虚构样例。提交前检查暂存内容与提交说明，排除真实配置和名单、凭据、原文、私人交接与运行证据。严禁提交 `build/`、`data/`、`.xwire-billing-roots.json`、`credit_runs/` 和 `cost_ledger.jsonl`。
