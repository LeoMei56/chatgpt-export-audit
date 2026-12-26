# ChatGPT Archive · 离线归档与检索

Turn an unpacked ChatGPT export into a searchable offline archive. Open a conversation in your browser, inspect alternate replies, or search your own messages from a terminal. You also get Markdown, CSV, SQLite FTS5 and a local integrity report.

将已解压的 ChatGPT 导出整理为可离线搜索的网页。保留当前分支与其他回复，支持按用户消息检索，并生成 Markdown、CSV、SQLite FTS5 数据库和完整性报告。

**Privacy** · Keep exports and results in a private local folder. All copies contain readable personal data. 工具不做匿名化或加密，请勿将真实导出、生成结果或终端记录提交到仓库。

## Try the demo · 无需私人数据即可体验

Use Python 3.10+ with SQLite FTS5, preferably CPython 3.12. Run these commands from the source directory. The default UTC workflow uses the standard library and works offline, with no account or export. Choose a new demo folder outside the project.

请在项目目录里运行，使用支持 SQLite FTS5 的 Python 3.10 及以上版本，建议 3.12。默认时区为 UTC，只使用标准库，无需联网。演示目录必须位于项目外且尚未创建。再次体验可直接打开已生成的网页。

**macOS**

```sh
python3 -B check.py --demo "../archive-demo"
```

**Windows PowerShell**

```powershell
py -3.12 -B check.py --demo "../archive-demo"
```

If the Windows launcher cannot find an existing 3.12 installation, enter the full path to its `python.exe` without quotes. Use `& $Python312` in place of `python3` in subsequent examples. Windows 启动器找不到已安装的 3.12 时，可直接指定解释器。输入完整路径时无需加引号。

```powershell
$Python312 = Read-Host "Full path to the installed Python 3.12 executable"
& $Python312 --version
& $Python312 -B check.py --demo "../archive-demo"
```

Open **`../archive-demo/html/index.html`** in your browser. The demo contains three fictional conversations and nine messages. Search for `star chart`, open **Learning the night sky**, and expand **Alternate branches** to see another reply. Clear the search and filter by **Technology** to find the Python log.

用浏览器打开演示目录下的 **`html/index.html`**。共 3 条模拟会话、9 条消息。搜索「月相」，打开「月相观察笔记」，再展开 **Alternate branches** 查看另一条回复。返回列表，清空搜索框，可按主题筛选或更改排序。

## Archive your export · 使用自己的导出

1. Unpack a trusted copy in a private directory outside this project. Keep the output separate and empty or choose a new path. On Windows use short paths. 请将输入和输出放在项目外的不同目录，彼此不得嵌套。Windows 建议使用较短的本地路径。
2. Use a single `conversations.json` or split `conversations-*.json` files at the top level of the input folder. Each must be a UTF-8 JSON array. 输入目录根层只保留一种会话导出格式，不混放单文件和分片。每条记录需要唯一的字符串 `id` 或 `conversation_id` 和 `mapping` 节点字典。
3. Replace the paths below and run in order. On Windows use `py -3.12` or `& $Python312` instead of `python3`. 替换以下路径，按顺序执行。可将示例关键词换成自己的词。查询结果会在终端显示对话内容。

```sh
python3 -B build_chatgpt_archive.py --source "../private-input/export" --output "../private-results/archive"
python3 -B search_history.py --archive "../private-results/archive" "star chart"
python3 -B query_kb_candidates.py --archive "../private-results/archive"
python3 -B make_archive_qa_notebook.py "../private-results/archive"
python3 -B final_validate_archive.py "../private-results/archive"
```

| Goal · 用途 | Where to look · 入口 |
| --- | --- |
| Search titles, topics and every message branch · 搜索标题、主题和全部分支 | `html/index.html` in a browser with JavaScript enabled |
| Find your own words on the current branch · 检索主分支中的用户消息 | `search_history.py` |
| Include alternate replies and other roles · 扩展到全部分支及角色 | Add `--all-branches --all-roles` |
| Check a conversation against a text copy · 查看逐条文本 | `markdown/conversations/` |
| Review uncertain attachments and missing timestamps · 核对附件与时间戳 | `DATA_QUALITY.md` and `BUILD_INFO.json` |
| Inspect the final checks · 查看跨格式校验 | `VALIDATION_REPORT.md` and `checksums.sha256` |

CLI search matches all supplied terms in the same message. A miss exits successfully with an empty stdout and a hint on stderr. Use `--limit` for a positive result count (default 40), or `--full` for complete message text. The current branch follows the parent chain from `current_node`. If that field is missing, try `--all-branches`. Topic and knowledge suggestions use simple rules and need human review.

命令行多个关键词须同时出现在同一条消息中。无命中时正常退出，标准输出为空，提示写入标准错误。默认最多列出 40 条，可用 `--limit` 设置正整数，用 `--full` 查看完整正文。主分支从 `current_node` 逆向追溯，缺少该字段时消息仍会保留。主题和知识候选由规则提取，需要人工核对。

## Checks and limitations · 自检与边界

Run both checks on synthetic inputs. Optionally add `--with-node` to the second command if Node.js 18+ is available. 这两项自检只使用临时合成资料，分别检查单文件、分片、跳过附件复制，以及长标题、中文路径、分支、检索、异常记录和修改保护。第二项可加 `--with-node` 模拟操作网页控件。日常使用无需 Node.js。

```sh
python3 -B check.py
python3 -B check_reuse.py
```

- **Import errors**. For malformed records, look for the shard and the one-based record number, for example `conversations-2.json, record 3`. Nonstandard file names are shown by sorted shard number. Check the original export and retry with a fresh output folder. Duplicate keys and duplicate conversation or message identifiers stop the import. A problem with the entire file, such as invalid UTF-8, may only identify the shard.
- **Attachments**. By default, all top-level `.dat` files are copied, including unlinked files. An optional `conversation_asset_file_names.json` object maps names such as `{"star.dat":"chart.txt"}`. Add `--skip-assets` to avoid copying binaries. Names, metadata and hashes remain. Open only trusted files.
- **Validation**. Generate the notebook before final validation. The generator runs its own fixed Python checks without Jupyter. Save personal edits separately. The report reconciles archive formats and verifies file checksums. It cannot detect conversations missing from the original export or prove authenticity.
- **Privacy and size**. Browser search loads full text into memory. Large exports may require substantial RAM. Terminal queries, notebooks, indexes and attachments can expose private details. Avoid shared or synced locations. CSV previews prefix potential formulas with a single quote. Use text import mode or read raw values from SQLite.

出现导入错误时，按提示定位分片和从 1 开始的记录号。非标准分片名按文件名排序后报告序号。整份文件编码损坏时可能只能定位到分片。重复 JSON 字段、重复会话或消息标识会终止导入。请保留原导出，另选新目录重建。

默认复制根层全部 `.dat` 文件，包括未关联附件。可加 `--skip-assets` 仅跳过二进制复制，文件名、附件元数据和哈希仍会保留。优先匹配标识，再结合名称与可用的大小信息核对。大小相同不足以认定匹配。请自行核对文件类型与来源。

先生成笔记本再执行最终核验。程序在本机执行内置检查代码，无需 Jupyter，已编辑的笔记本请另存到归档目录外。核验结果仅表示归档格式与校验清单相符，无法判断原始导出是否完整或来源是否真实。大导出和浏览器索引会占用较多内存。CSV 对潜在公式加前置单引号，优先按文本导入表格，原始字段可查询 SQLite。

## Time zones · 时区

UTC requires no additional package. For named zones, pass a build option such as `--timezone "Asia/Shanghai"`. If the Windows system lacks zone data, the following optional commands install pinned `tzdata` in an isolated environment. Use that environment's Python afterward.

默认 UTC 无需安装任何依赖。只有需要命名时区且 Windows 缺少时区数据时，才需要以下可选步骤。安装需要访问包源，之后使用该虚拟环境的解释器执行上述命令。固定版本清单的复验目标为 CPython 3.12、macOS arm64 与 Windows x64。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-verified.txt
.\.venv\Scripts\python.exe -B check.py
```

## License · 许可

[MIT](LICENSE) covers the original code, documentation and synthetic tests. Third-party dependencies and user-supplied content retain their own terms. 本项目的原创代码、说明和合成测试采用 MIT 许可。第三方依赖及用户资料的权利归原权利人。
