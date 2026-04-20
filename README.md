# format_bib

一个基于 DBLP 的 BibTeX 清洗脚本。

功能：

- 读取 `ref.bib` 之类的 BibTeX 文件
- 尽量把能在 DBLP 检索到的条目替换成 DBLP 的 condensed BibTeX
- 如果同一篇文章同时搜到会议/期刊版本和 CoRR 版本，*优先选择会议/期刊版本*
- 支持额外读取一个 JSON 文件，里面给出论文标题列表，把原 BibTeX 中没有的论文追加到输出文件
- 会对 BibTeX 和 JSON 之间的重复标题做去重，避免重复请求 DBLP
- 处理过程中实时输出进度，方便观察当前处理到了哪一条

## 环境要求

- Python 3.9+
- 无第三方依赖

## 文件

- [format_bib.py](/Users/lianshuquan/Downloads/tmp/format_bib/format_bib.py): 主脚本
- [ref.bib](/Users/lianshuquan/Downloads/tmp/format_bib/ref.bib): 输入 BibTeX 示例

## 基本用法

默认读取当前目录下的 `ref.bib`，输出到 `ref.dblp.bib`：

```bash
python3 format_bib.py
```

指定输入和输出：

```bash
python3 format_bib.py input.bib -o output.bib
```

直接覆盖原文件：

```bash
python3 format_bib.py ref.bib --in-place
```

## 配合 JSON 标题列表使用

JSON 文件格式：

```json
{
  "titles": [
    "SeeClick: Harnessing GUI Grounding for Advanced Visual GUI Agents",
    "Alternation"
  ]
}
```

运行方式：

```bash
python3 format_bib.py ref.bib --titles-json titles.json -o out.bib
```

行为说明：

- 原 `bib` 里已有、且标题重复的，不会重复查询
- JSON 里新增且命中的，会追加到输出文件末尾
- JSON 里写了但 DBLP 没找到的，会单独输出提示
- JSON 里成功的会输出简洁状态，区分 `add` 和 `reuse`


## 常用参数

- `-o, --output`: 指定输出文件
- `--in-place`: 直接覆盖输入文件
- `--titles-json`: 读取 `{"titles": [...]}` 格式的 JSON 文件
- `--hits`: 每条记录最多检查多少个 DBLP 搜索结果，默认 `5`
- `--timeout`: 单次 HTTP 请求超时秒数，默认 `10`
- `--min-interval`: 任意两次 DBLP 请求之间的最小间隔秒数，默认 `1.0`
- `--sleep`: 每处理完一条后额外等待的秒数，默认 `0`

## 限流建议

DBLP 可能返回 `429 Too Many Requests`，也可能偶发超时或断开连接。脚本已经内置：

- 429 / 5xx / 超时 / 连接断开重试
- 基于 `--min-interval` 的请求节流

如果条目很多，建议这样跑：

```bash
python3 format_bib.py ref.bib --titles-json titles.json --min-interval 1.5 --timeout 20
```

如果仍然遇到 429，可以把 `--min-interval` 调大到 `2.0` 或更高。


## 注意

- 标题匹配是启发式的，不是严格人工校验
- 书籍、期刊、会议、CoRR 都会尝试匹配，但优先非 CoRR 结果
- 如果输入里已经有非 CoRR 的 `DBLP:*` key，脚本会优先直接抓对应的 condensed BibTeX
