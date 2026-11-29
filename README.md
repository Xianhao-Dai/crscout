# CRScout — AI Code Review CLI

CRScout 审查 Git 分支里已提交的改动，聚焦需要结合调用方、测试或契约才能判断的跨文件行为回归。同一套输入可以交给单次模型调用，也可以交给能读取源码、查找引用的 Agent。

## 运行第一个样例

需要 Python 3.11+ 和 Git。在项目根目录运行：

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
crscout eval --fake --case full-read
```

这条命令离线跑两个模式。打开 JSON 里的 `cases[0].runs.agent.report`，可以看到确认的问题、带原文的代码证据和两条工具记录。用下面的命令把同一个样例生成到磁盘：

```bash
demo=$(mktemp -d)
crscout sample full-read --output "$demo/full-read"
git -C "$demo/full-read" diff main...HEAD
git -C "$demo/full-read" show HEAD:export_job.py
```

## 使用真实模型

把模型 ID 放在 `CRSCOUT_MODEL`（或 `OPENAI_MODEL`），把密钥放在 `CRSCOUT_API_KEY`（或 `OPENAI_API_KEY`）。可选的 `CRSCOUT_BASE_URL`（或 `OPENAI_BASE_URL`）用于 OpenAI 兼容端点。模型需要支持 Chat Completions 的函数调用和 JSON mode，可用 `--timeout` 调整每个模型请求的超时，默认 30 秒。diff 和工具返回的源码会发送到配置的模型端点。

```bash
cd "$demo/full-read"
crscout review --base main --head HEAD --mode agent --trace trace.json
crscout review --base main --head HEAD --mode diff-only
crscout review --base main --head HEAD --mode agent \
  --intent "The export must return a record from every page." --json
```

也可以在当前目录用 `--repo /path/to/repo` 指定目标仓库。审查差异来自合并基点到固定的 head SHA。定位使用 head 侧行号，整文件删除和二进制改动没有可核验的 head 源码行。确认的问题包括变更位置、触发条件、后果和代码证据。预期行为取决于作者意图时，结果会标成「待确认」，并附上具体问题。CLI 会展示简短的工具轨迹，`--json` 输出完整报告，`--trace` 可单独保存轨迹。审查完整时退出码为 0，部分审查为 1，参数或本地运行错误为 2。

## 手写循环

核心在 [src/crscout/agent.py](src/crscout/agent.py)。两个模式从相同的 system 消息、diff 和意图开始。基线调用一次模型。Agent 同时提供两个只读函数，由模型决定是否调用。

1. `search_symbol` 在 head 提交里查找符号的整词引用。它可以从被改函数找到调用方或测试。
2. `read_file` 从同一个提交读取闭区间行号。每次工具调用先校验参数，再把结果或错误作为 `tool` 消息写入上下文，消息用 `tool_call_id` 对应上一轮的请求。
3. 模型返回最终 JSON 后，程序核对变更锚点和它见过的代码行，再从 head 取回代码原文。引用核验确认位置和文本，触发条件、后果与契约之间的推断由模型完成。
4. 默认最多执行 8 次工具请求，参数错误也占预算。用完后只再请求一次无工具总结，报告标为部分审查。请求超时、最终 JSON 解析失败或引用被丢弃时也会标为部分审查。

下面是 `full-read` 一次离线评测中的实际轨迹：

```text
模型请求 1  search_symbol("fetch_pages")             → search-1，3 条命中
模型请求 2  read_file("export_job.py", 1, 5)          → read-1，5 行源码
模型请求 3  最终报告                                 → 确认 paginator.py:3 漏读第 1 页
```

工具循环和只读上下文检索的设计参考了 Alibaba Open Code Review。CRScout 独立实现 Python 循环和引用核验。 [上游工具循环](https://github.com/alibaba/open-code-review/blob/d4f568f71d3a9d5c5ec972791b1509e40cd31ad1/internal/llmloop/loop.go) · [行范围读取](https://github.com/alibaba/open-code-review/blob/d4f568f71d3a9d5c5ec972791b1509e40cd31ad1/internal/tool/file_read.go) · [代码搜索](https://github.com/alibaba/open-code-review/blob/d4f568f71d3a9d5c5ec972791b1509e40cd31ad1/internal/tool/code_search.go)

## 评测

```bash
python -m unittest discover -s tests -v
crscout eval --fake --output offline-eval.json
crscout eval --output model-eval.json
```

三个案例的 diff 逐字节相同，都只把 `start_page = 1` 改为 `start_page = 2`。每个案例的两次运行共享同一个模型、同一个提交快照和相同的 PR 意图，本组三例都将意图留空。

| 案例 | 预期行为 | 假模型 Agent 实测 |
| --- | --- | --- |
| `full-read` | 调用方要求全量读取，漏掉了第 1 页 | 确认漏页 |
| `resume` | 上游已处理第 1 页，分页器负责后续页 | 无问题 |
| `unknown-intent` | 分页器会跳过第 1 页，是否正确取决于前置步骤 | 询问上游是否已处理第 1 页 |

一次 Python 3.11 离线运行的汇总如下。耗时是三次审查的合计，包含工具读取。

| 模式 | 有效发现 | 漏报 | 误报 | 待确认命中 | 待确认漏报 | 耗时 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `diff-only` | 0 | 1 | 0 | 0 | 1 | 0 ms |
| `agent` | 1 | 0 | 0 | 1 | 0 | 50 ms |

两种模式都没有部分审查或多余的待确认项。假模型结果验证了调用协议、证据核验与计分路径，真实模型效果仍待评测。当前环境没有模型凭据。本机 HTTP 桩另用真实 OpenAI Python SDK 跑通了请求、工具结果回传和最终 JSON。也在生成的仓库里执行了样例测试，`full-read` 在 main 通过、在 head 因漏页失败，`resume` 在 main 因重复读第 1 页失败、在 head 通过。

要加题，在 [src/crscout/cases](src/crscout/cases) 增加 JSON 文件即可。每个文件定义 `before` 全部源码、`after` 改动、`intent` 和 `expected`。评分按预期类型、变更行、允许的证据范围和该案例的文本规则匹配。JSON 报告保留提交 SHA、耗时、评分、引用和轨迹，可以逐条检查规则是否给对了分。
