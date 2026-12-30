# 列表成员快照

[example.md](example.md) 和 [example.json](example.json) 是同一份虚构名单的两种表示。Markdown 适合人工维护，保留表头和每行首列的 `@handle`。复制为自己的本地文件后，修改列表、成员数、所有成员及配置中的 `paths.roster_file`。不要将真实名单写回示例文件。

需要结构化快照时，在仓库根目录查看 `python3 scripts/render_prompt.py --help` 中的 `--export-roster` 和 `--roster-out`。核对导出的 `profile`、字符串 `list_id`、`count` 和 `handles`。默认导出为部分名单。只有在表格确实包含全部成员且与列表身份一致时才用 `--complete-snapshot`。示例 JSON 用于演示结构，不提供完整性证明。

名单只描述关注对象，不能证明某个时间窗内的帖子已全部采集。
