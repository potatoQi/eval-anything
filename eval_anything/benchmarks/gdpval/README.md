# GDPval-AA v2.1

## 准备资源

在仓库根目录执行。默认按固定版本下载题面和输入附件，校验 Git blob 或 LFS 摘要，复用或构建 `eval-anything/gdpval:2.1`，并行生成 220 道题的任务池。默认 4 个准备线程。重复执行会检查已归档附件的摘要，复用完整任务，继续准备缺少的任务。已有其他镜像可通过 `image` 和 `verifier_image` 指定，需提前放在本机。

```bash
uv run eval-anything prepare gdpval-aa-v2.1 --benchmark-settings '{"prepare_workers":4}'
uv run eval-anything prepare gdpval-aa-v2.1 --check-only
```

`--check-only` 只读检查本地镜像、数据集原件和任务池，不下载或启动容器。缓存默认位于 `.cache/eval-anything`，原件在 `gdpval-assets/<revision>`，归档任务在 `gdpval-aa-v2.1/<revision>/pool-office-v2-*`。如归档损坏，请将报错的题目目录移出任务池再准备，或换一个 `--cache`。评分基线由 `score` 按需准备。

```bash
uv run eval-anything prepare gdpval-aa-v2.1 --verify-setup \
  --task e14e32ba-d310-4d45-9b8a-6d73d0ece1ae
```

`--task` 可重复指定。省略时逐题试启动所有沙箱。验证 LibreOffice、Python 依赖、Stirrup 工具和附件可读性后销毁实例。无需模型或搜索凭据。可加 `--check-services "$MODEL_API_BASE"`，在第一道题的容器中检查模型入口，并由宿主机检查选定的搜索和 Serper 抓取入口。仅发 HTTP HEAD，401、404、405 等响应仍表示 HTTP 可达。不会验证实际推理、搜索、余额或认证。原生抓取没有固定服务入口。

## 生成交付文件

在宿主机设置 `MODEL_API_KEY`、`MODEL_API_BASE` 和所选供应商的密钥。默认使用 `BRAVE_API_KEY`。使用本地 SDK 时，在 `uv run` 后加 `--with-editable /path/to/EnvWeaver`。正式运行也会按需准备资源。

```bash
uv run eval-anything run gdpval-aa-v2.1 \
  --benchmark-settings '{"search_backend":"brave","fetch_backend":"stirrup"}' \
  --harness-settings '{
    "model":"openai/Qwen3.8-27B",
    "client_kwargs":{"api_base":"${MODEL_API_BASE}"},
    "context_window_tokens":262144,
    "env":{"OPENAI_API_KEY":"${MODEL_API_KEY}"}
  }' \
  --output outputs/qwen
```

用 `context_window_tokens` 指定服务实际启用的上下文窗口。单次输出上限 `max_tokens` 可选，省略时沿用 harness 默认值；若该值超过上下文窗口，请显式调低。模型地址须在容器内可访问。默认使用 Stirrup 0.2.2，最多 250 步，单条命令限时 600 秒，达到上下文窗口的 70% 后压缩。单题默认时限 10800 秒，可用 `--eval-settings` 覆盖。使用已有镜像时，给 `--benchmark-settings` 增加 `image`。

使用支持截断纠错的本地 EnvWeaver 时，在 `--harness-settings` 中可设 `"max_truncation_recoveries": 1`（默认值）。每道题每次尝试最多纠错一次，设为 0 可关闭。截断和纠错各占一轮，Thinking 设置和整题时限保持不变。比较不同模型时请固定纠错设置，切换策略时使用新的输出目录。

GDPval 只替换网页工具，提交记录由 EnvWeaver 统一保存。只有按时提交并由宿主机取回的文件才进入正式评分。

每道题的同一次尝试共用一个 `X-Session-Id`，不同题和重新做题时使用不同 ID。支持该请求头的模型网关可将连续请求路由到同一后端。ID 可在 Agent 结果的 `metadata.model_session_id` 中查看。

### 搜索与网页抓取

两个选项彼此独立。启用 Serper 抓取会将目标 URL 提交给第三方。不同供应商的结果和费用可能不同，比较模型时应固定组合。

| `search_backend` | `fetch_backend` | 宿主机环境变量 |
|---|---|---|
| `brave` | `stirrup`（默认组合） | `BRAVE_API_KEY` |
| `brave` | `serper` | `BRAVE_API_KEY`、`SERPER_API_KEY` |
| `serper` | `stirrup` | `SERPER_API_KEY` |
| `serper` | `serper` | `SERPER_API_KEY` |

可以直接在 `--benchmark-settings` 指定宿主机上的密钥文件。以下示例让搜索和抓取共用一个 Serper 文件，无需导出 `SERPER_API_KEY`。

```bash
--benchmark-settings '{
  "search_backend": "serper",
  "fetch_backend": "serper",
  "serper_api_key_file": ".env.serper.keys",
  "web_proxy": "${WEB_PROXY}",
  "prepare_workers": 4
}'
```

文件采用 UTF-8，每行一个 Key。可使用绝对路径、`~/` 或相对于命令工作目录的路径。仓库的 `.env.*` 默认被 Git 忽略，建议用 `chmod 600 .env.serper.keys` 限制读取。空行、首尾空白和以 `#` 开头的注释行会被忽略，重复 Key 只保留第一次出现的位置。Brave 使用 `brave_api_key_file`。同一供应商的文件与内联 Key 参数互斥，文件优先于环境变量。文件为空、不可读或格式错误时直接报错。

`run` 启动时一次性读取启用的供应商文件，按实际请求结果切换，不预查余额、不修改文件。保留部分额度的 Key 会继续使用。新输出目录从第一把开始，`--resume` 沿用上次位置，文件路径及去重后的 Key 和顺序须保持不变。所有 Key 都停用后，对应工具返回错误。`prepare` 不读取密钥文件。

密钥可按顺序用逗号或空白分隔，自动去重。也可以通过 `--benchmark-settings` 传入 `brave_api_key` 或 `serper_api_key` 的字符串或数组，例如 `{"search_backend":"serper","fetch_backend":"serper","serper_api_key":["${KEY_1}","${KEY_2}"]}`。优先级依次为 benchmark 设置、harness 的 `env`、宿主机环境。不要把供应商密钥放进 `task_runtime_config.env`。

所有搜索及 Serper 抓取都经本次运行的宿主机网关，容器只获得临时令牌。使用本地 Docker 的 bridge 或 host 网络。容器使用 `--runtime-proxy`。宿主机网关默认使用同一代理，也可在 `--benchmark-settings` 中传入 `web_proxy` 单独指定宿主机可访问的地址，空字符串表示网关直连。模型入口和网关直连。Stirrup 原生抓取保留其自身网络策略，忽略环境代理。下载资源使用 `--setup-proxy`，构建时需保证代理也对 Docker 构建环境可达。

宿主机和容器需要使用不同的代理地址时，将下面的选项加入 `run` 或 `prepare --verify-setup`。提前导出这三个环境变量，搜索或抓取后端也放入同一个 JSON 对象。

```bash
  --setup-proxy "$SETUP_PROXY" \
  --runtime-proxy "$RUNTIME_PROXY" \
  --benchmark-settings '{"web_proxy":"${WEB_PROXY}","search_backend":"brave","fetch_backend":"stirrup"}'
```

同一供应商在并发任务间共享一个 Key 池，Serper 搜索和抓取共用额度。明确额度耗尽或认证失败才停用当前 Key，切到下一把重发。普通 403 和参数错误直接返回。临时限流、连接异常、408、409 和服务端错误最多额外重试 2 次，遵守 Retry-After 或指数退避。搜索和抓取分别按 40 秒和 120 秒预算调度请求。不会跨供应商切换。已停用位置写入输出目录的 `.<供应商>-index`。

### 运行记录

- `run.json` 记录搜索和抓取后端。原命令加 `--resume` 可续跑，需保持配置、Key 及顺序不变。旧版记录或变更配置请用新输出目录。
- `web_metrics.json` 分开汇总搜索、抓取的请求数、成功、失败、尝试次数、重试、Key 切换、平均延迟及错误分类。`errors` 只计最终失败的工具请求，`upstream_failures` 按原因累计每次失败的上游尝试，包含重试或换 Key 后成功的请求中曾经失败的尝试。
- `web_requests.jsonl` 每次工具请求一条，可用 `session` 关联 `metadata.model_session_id`。统计不保存密钥、查询词、目标 URL 或正文。原生抓取仅尽力上报结果和耗时，不统计 Stirrup 内部重试。模型轨迹仍可能包含工具输入与返回内容。
- 宿主机网关对搜索和 Serper 抓取默认启用诊断。有失败尝试时，`web_requests.jsonl` 的 `upstream_failures` 按顺序记录各次上游 HTTP 状态和固定原因标签，例如 `[{"status":null,"reason":"read_timeout"},{"status":500,"reason":"captcha"}]`。`null` 表示没有收到 HTTP 响应。状态码来自供应商接口，不能据此断定目标站点返回了相同状态。标签来自连接异常类型或供应商错误提示，无法识别时记作 `unclassified`。原始错误文本不写入日志，也不传给模型。旧记录没有此字段，续跑时不回填。
- `submissions.json` 记录各题交付文件的相对路径，移动时保留整个输出目录。

## 比较两份提交

| GDPval 评分参数 | 用途与默认值 | 命令片段示例 |
|---|---|---|
| `--left`、`--right` | 两侧提交来源，均必填。可选来源见下表。 | `--left outputs/qwen --right gpt-5-low` |
| `--judges` | 必填，三位裁判的配置，接受 JSON 对象或 `.json` 文件路径。 | `--judges judges.json` |
| `--renderer-image` | 渲染交付文件与附件的 Docker 镜像，默认 `eval-anything/gdpval:2.1`。自定义镜像需包含 LibreOffice、Poppler、Pillow 和 openpyxl。 | `--renderer-image my-renderer:1` |
| `--seed` | 随机分配裁判和 A/B 顺序的种子，默认 0。 | `--seed 42` |

只比较两侧都有记录的题目。[通用评分参数](../../../README.md#score-参数)

| 来源 | 填写值 | 覆盖 |
|---|---|---|
| 自己的模型 | 运行目录或其中的 `submissions.json` | 该次运行 |
| 公开 GPT-5 low 交付文件 | `gpt-5-low` | 220 题 |
| OpenAI 公开的人类专家交付文件 | `human-expert` | 184 题 |

OpenAI 的 185 份人类提交中，任务 `0e386e32-df20-4d1f-b536-7159bc409ad5` 的 `PrivateCrypMixV2.zip` 已截断。任一侧选择 `human-expert` 时自动跳过该题；生成和模型对模型比较仍覆盖全部 220 道题（双方均有记录时）。

### 裁判配置

`--judges` 同时支持内联 JSON 和配置文件。保留 `gpt`、`claude`、`gemini` 三项，每项必填 `base_url` 和 `api_key`，可分别覆盖 `model`、`reasoning_effort` 和 `limits`。下表列出省略对应字段时的默认值。

| 裁判 | 接口 | 默认模型 | 默认推理强度 |
|---|---|---|---|
| `gpt` | Chat Completions | `gpt-5.6-sol` | `medium` |
| `claude` | Chat Completions | `claude-opus-5` | `high` |
| `gemini` | 原生 generateContent | `gemini-3.8-flash` | `high` |

`model` 填服务接受的非空模型名，包括需要的路由前缀。直接填写原始名称，如 `provider/model`，无需自行编码。Chat Completions 原样发送，Gemini 会将名称编码为单个 URL 路径段。更换模型不会改变该项的接口协议。音视频题仍由 `gemini` 处理，要求服务支持 Gemini Files 上传、状态查询和删除。

`reasoning_effort` 可填非空字符串。Chat Completions 直接发送这个值，Gemini 将其转成大写后写入 `generationConfig.thinkingConfig.thinkingLevel`。显式填写 JSON 的 `null` 会省略推理参数，由服务端决定具体行为。不要把 `null` 写成字符串。服务拒绝指定参数时，评分器不会自行切换模型或更改强度。

下面的 `judges.json` 示例中，GPT 使用环境变量指定模型，Claude 采用服务端推理设置，Gemini 沿用默认模型并显式指定强度。模型与凭据变量需在运行前导出。

```json
{
  "gpt": {
    "base_url": "${GPT_JUDGE_BASE_URL}",
    "api_key": "${GPT_JUDGE_API_KEY}",
    "model": "${GPT_JUDGE_MODEL}",
    "reasoning_effort": "medium"
  },
  "claude": {
    "base_url": "${CLAUDE_JUDGE_BASE_URL}",
    "api_key": "${CLAUDE_JUDGE_API_KEY}",
    "model": "${CLAUDE_JUDGE_MODEL}",
    "reasoning_effort": null
  },
  "gemini": {
    "base_url": "${GEMINI_JUDGE_BASE_URL}",
    "api_key": "${GEMINI_JUDGE_API_KEY}",
    "reasoning_effort": "high"
  }
}
```

```bash
uv run eval-anything score gdpval-aa-v2.1 \
  --left outputs/qwen --right gpt-5-low \
  --judges judges.json --output outputs/qwen-vs-gpt5
```

两个 Chat Completions 地址通常以 `/v1` 结尾，Gemini 地址通常以 `/v1beta` 结尾。使用 Shadow 凭据时填写本地 Shadow 服务地址。

### 材料和容量

每题随机匿名分配 A/B。裁判按顺序看到题面、参考文件、A 和 B 的提交说明及交付物，最后收到判决请求。要求裁判根据交付物提供简短证据，返回 A、B 或平局。双方都无文件时判平，只有一方无文件时该方负。这两种情况均不调用裁判。生成错误单独报告，不计为输。

评分使用已有镜像，在无网络、只读根文件系统的临时容器内以低权限用户渲染，工作目录为容器内的 `/tmp`。Office 转 PDF 后和 PDF 一样提取排版文本及逐页图片，并核对页数。XLSX 另提取单元格和公式。ZIP 逐项解析，每题最多展开 4 层、4096 个成员、累计 2 GiB。压缩包内的音视频同样会触发 Gemini 路由。缓存按文件内容、逻辑文件名、渲染脚本、镜像 ID 和分辨率隔离。

每位裁判的 `limits` 均可省略或仅覆盖部分字段。以下为项目默认值，实际网关可能有不同限制。

```json
{
  "base_url": "${GPT_JUDGE_BASE_URL}",
  "api_key": "${GPT_JUDGE_API_KEY}",
  "limits": {
    "max_request_bytes": 33554432,
    "max_images": 100,
    "max_input_tokens": 180000
  }
}
```

- `max_request_bytes` 限制最终判决请求的 JSON 字节数，含内嵌图片。Gemini 音视频通过 Files 单独上传。
- `max_images` 限制整题图片总数，文档每页计一张。
- `max_input_tokens` 用于预估材料容量。文本每 3 个 UTF-8 字节、图片每 750 像素各估算 1 token。未估算音视频、系统提示或服务内部开销。服务端实际用量以其返回为准。

整题图片长边上限从 2048 像素开始。超出字节或预估 token 限制、服务返回 HTTP 413 或可识别的上下文超限时，依次尝试 1536、1024。参考附件和双方提交使用同一档位。不会删页、裁切文字或只缩减一方。张数超限、无图片可缩减或最低档仍超限时，按 `capacity` 记录失败。

### 重试和结果

网络异常、HTTP 408/429/500/502/503/504、判决格式无效时，每个请求最多额外尝试两次。默认等待 1 秒、2 秒，服务指定 `Retry-After` 时按其等待，超过 60 秒则结束本次尝试。认证失败不重试。重发请求可能产生额外费用。原命令加 `--resume` 会跳过已有有效判决，只处理失败或未完成的题。变更评分协议、限制、提交、裁判地址、模型、推理强度或种子时使用新的评分目录。只轮换 API Key 不影响续跑。已生成的 `submissions.json` 和交付文件可以直接复用。

- `match.json` 记录评分协议、输入摘要和生效的裁判配置，不含裁判密钥。
- `votes/<task_id>.json` 保存判决和理由。调用裁判时，`judge` 记录生效的模型名和推理强度，`null` 表示未下发强度。`attempts` 保留每次续跑的渲染档位、文件页数、文本长度、降采样情况、请求状态、用量和时间。Gemini 文件清理请求的失败也在这里记录。
- `summary.json` 的 `coverage` 为有效比较数除以本次选中题数。另列两侧缺题数和跳过的题。`left_preference` 为左方胜数加一半平局数，再除以有效比较数。无有效比较时为 `null`。`left_preference_ci95` 用独立题目假设下的 Hoeffding 界给出保守区间，只描述本次有效对局，无法校正缺题或裁判偏差。
- `by_sector`、`by_occupation`、`by_judge` 分别按行业、职业、裁判模型名汇总胜负。同名模型即使推理强度不同，也会汇入同一组。`positions` 只统计实际获得裁判判决的 A/B 胜负、平局和左侧被分配到的位置。`error_kinds` 统计当前失败原因。
- `judge_calls` 汇总历次判决请求次数、同档重试次数、累计请求秒数和服务返回的 token 数，包含已保存的失败尝试，不含文件传输。未返回用量的字段为 `null`，`usage_reports` 是返回总 token 数的次数。

## 对齐范围

生成使用公开题面、附件、任务提示及软件包清单。缓存保留下载原件；做题和评分读取同一份输入附件，受影响的 DOCX/PPTX 仅在副本中修正 Office 包的关系或属性。做题使用本机 Docker，从 2026-05-29 的 Debian 快照安装官方列出的 762 个系统包，构建时逐项校验版本。评分按题匿名随机交换 A/B，普通题在三位裁判间分配，有音视频时交给 Gemini。裁判提示、文件渲染和空提交处理在本地实现。两组提交的偏好率只描述这两组之间的比较；官方 Elo 还依赖多模型对局、主动抽样和标定。

[AA 评测方法](https://artificialanalysis.ai/methodology/intelligence-benchmarking) · [OpenAI 原题与人类原件](https://huggingface.co/datasets/openai/gdpval/tree/11e7900cdcac61bc4daf59e65feb238acda98fbf) · [公开 GPT-5 low 原件](https://huggingface.co/datasets/jeqcho/2025-10-16T21-42-02plus00-00_gdpval/tree/87f1744868c7e6d5110f1b6899a9a15343a46e03)
