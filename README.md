# xwire

把 X（Twitter）的公开帖子整理成可追溯的简报素材。按列表或关键词采集后，你会得到原始分页、去重后的 JSON 快照和一份 Markdown 阅读稿。可以自己阅读，也可以交给写作助手选题成稿。

例如，搜索还有下一页时，你可以从 `digest.md` 看出哪里没读完。下面是虚构节选，省略了部分元数据。

```text
# Example AI Daily Brief Digest (2027-01-02)
Coverage: incomplete_groups=['g1_core'] | malformed_records=0 | unrecoverable_gap=False
Total unique tweets: 1 | Sources: example_list_main=1, g1_core=1

=== 当期主窗 (main) (1) ===
001 | 01-02 08:30 | @example_lab | L:12 RT:2 Imp:300 | example_list_main,g1_core | https://x.com/example_lab/status/123
    发布了本地推理基准和复现实验脚本。
```

## 选择入口

| 你手里有什么 | 从哪里开始 | 得到什么 |
| --- | --- | --- |
| X 列表或搜索条件 | [xurl 采集](docs/xurl-daily.md)。在线采集需认证，可能收费 | 原始页、`tweets_merged.json`、`manifest.json` 和 `digest.md` |
| 支持 X 连接器的 Grok Box | [构建与安装规则](docs/box-v2.md)。需要相应的执行和文件传输环境 | 单文件规则、校验清单，可由助手生成简报和配套证据包 |
| 侧边栏导出的记录、Grok 包或 xurl 快照 | [合并本地数据](docs/tweet-packs.md)。不请求 X | 按帖子 ID 去重的每日 JSON，保留来源和缺口 |

这些入口可以分开使用。xurl 允许自定义配置名。每日合并工具目前只接受 `ai` 和 `crypto`，日期从 2026-12-31 开始。侧边栏导入需要自行提供记录。

## 先预览一次查询

准备 Git、Python 3.10+（含 venv、pip）和 Bash 或 zsh。使用 macOS 或 Linux，脚本依赖 POSIX 文件锁。克隆和安装依赖需要联网，下面的预演使用[虚构配置](profiles/example.yaml)，无需登录 X、安装 xurl、Obsidian 或 Grok Box。

```sh
git clone https://github.com/deanplus/xwire.git
cd xwire
python3 -m venv tmp/venv
. tmp/venv/bin/activate
python3 -m pip install -r requirements.txt
python3 scripts/xurl_daily.py --profile-file profiles/example.yaml collect --dry-run
```

检查 `[DRY RUN] Planned queries` 下的 `example_list_main` 和 `g1_core`，以及时间窗和预算。未安装 xurl 时可以忽略预演中的 `WARNING: xurl unavailable`。预演不会下载帖子或生成阅读稿。

### 换成自己的列表

在仓库根目录复制 `profiles/example.yaml` 为 `profiles/news.yaml`，把 `profile` 改成 `news`。替换列表 ID、搜索条件、预算和输出路径，按[名单说明](rosters/README.md)准备名单。即使只用 xurl，也要保留示例的 `grok_box` 配置，两个入口共用同一套配置校验。用 `--profile news` 代替示例中的 `--profile-file profiles/example.yaml` 再次预演。

准备在线采集时，按[采集手册](docs/xurl-daily.md)认证 xurl、注册计费目录、核对预算。请勿用示例 ID 实采。采集数据和账本默认留在 `data/`。真实配置、名单、原文、构建产物和凭据均应留在本机。

### 可选的 Box 演练

在已激活的同一环境运行以下命令，只在本机构建并核对清单。

```sh
python3 scripts/render_prompt.py --profile-file profiles/example.yaml
python3 scripts/render_prompt.py --profile-file profiles/example.yaml \
  --verify-preflight build/shadow/manifest-example_ai.json
```

打开 `build/shadow/grok-bot-example_ai.md` 查看规则。预检返回 `"ok": true` 和 `"mode": "local_build_artifacts"` 表示本地文件一致。文件名使用配置内的 `example_ai`。批量渲染跳过 `example.yaml`。远端安装、验证与回退见 [Box 手册](docs/box-v2.md)。

## 离线自检

```sh
python3 scripts/xurl_daily.py --self-test
python3 scripts/test_xurl_fx_article.py
python3 scripts/test_xwire_arch.py -v
python3 scripts/test_tweet_packs.py -v
```
