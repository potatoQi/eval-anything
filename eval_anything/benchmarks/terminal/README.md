# Terminal-Bench 2.1

## 先检查或准备环境

直接使用 `run` 会自动准备资源。也可以单独运行以下命令，无需模型或密钥。

```bash
# 只检查本地资源，发现缺项时返回状态码 1
uv run eval-anything prepare terminal-bench-2.1 --check-only

# 下载固定题包和评分数据，拉取或构建所需镜像，生成任务池
uv run eval-anything prepare terminal-bench-2.1 \
  --benchmark-settings '{"prepare_workers":4}'

# 先挑一道题验证容器启动、任务 setup 和评分依赖，去掉 --task 可验证全部题
uv run eval-anything prepare terminal-bench-2.1 \
  --task openssl-selfsigned-cert --verify-setup
```

- `--task` 可重复使用，只限制本次准备范围。正式 `run` 仍按完整 89 题执行。
- `--check-only` 只读题包、任务池、评分材料和本地 Docker 镜像元数据。查看 JSON 中的 `problems` 了解缺项。缺少题包时无法枚举所有基础镜像。运行中由 Agent 或评分脚本动态选择的依赖仍可能需要联网。
- `--verify-setup` 在一次性容器里执行题目 setup、启动评分容器，随后在任务容器里检查评分依赖。它只提取官方脚本中支持的 APT、pip 和 uv 安装命令，用 `pytest --version` 验证能否启动。已预装依赖的题目沿用离线设置。检查需要时间和网络流量，建议先用 `--task` 抽查。
- 预检不安装 Agent、不调用模型、不运行官方测试，也不执行题目专有的构建或数据处理。结束后销毁容器。正式评测使用干净容器，届时网络仍可能变化。
- 在代理需要自定义 CA 时，`--verify-setup` 和 `run` 自动沿用[宿主机的 CA 合集](../../../README.md#docker-任务容器的-ca-证书)。TB21 的题目 setup、Agent 和官方测试脚本都在任务容器中执行。宿主机与容器的代理地址可以不同，分别通过 `--setup-proxy` 和 `--runtime-proxy` 指定。
- 两个命令使用相同的 `--cache`、网络设置和评分资源清单时可以复用任务池。试启动时也应传入正式运行所用的 `--eval-settings` 和 `--runtime-proxy`。评分脚本和数据清单参与任务池标识，升级前的输出目录请保留，新评测使用新目录。

固定评分资源见 [verifier-data.json](assets/verifier-data.json)。准备阶段按 SHA-256 校验 MNIST 和 C4 指定分片，缺失或损坏时通过 EnvWeaver 下载缓存补齐。设置 `ENVWEAVER_CACHE_DIR` 可指定下载缓存位置，Hugging Face 下载遵循 `HF_ENDPOINT`。文件随评分材料保存，仅在 Agent 结束后复制到任务容器。原始测试脚本保持不变，评分容器读取 reward、CTRF 和日志。

## 评分镜像

首次构建时，框架按 3.12、3.13、3.11 的优先级查找本机已有的官方 `python:<版本>-slim-bookworm` 镜像。都不存在时，Docker 尝试获取 `python:3.12-slim-bookworm`。评分镜像安装与宿主项目相同版本的 EnvWeaver，并断网检查评分入口能否导入。已构建的镜像可直接复用。

如果 Docker 镜像站返回 401，可以在 `--benchmark-settings` 中用 `verifier_base_image` 指定可访问的 Python 基础镜像。该设置参与任务池标识，正式运行时也要传入。基础镜像需要提供兼容的 Python、pip 和 sleep。

评分镜像安装依赖时沿用 `pypi_index`。已有完整的本地 wheel 包时，可以指定 `verifier_wheelhouse` 目录。构建过程只复制其中的 `.whl` 文件并断网安装，需要与基础镜像的 Python 版本和平台匹配。镜像构建成功后，可省略该目录配置。

```bash
uv run eval-anything prepare terminal-bench-2.1 \
  --benchmark-settings '{"verifier_base_image":"python:3.13-slim-bookworm","verifier_wheelhouse":"/path/to/wheels"}'
```

## 复用已校验的 Python 和评分依赖

在 `<cache>/terminal-bench-2.1/<revision>/artifacts/` 下可以预放以下文件。默认 `<cache>` 是 `.cache/eval-anything`，`revision` 见准备报告。

- `releases/<SHA-256>` 存放 Python 或 uv 原始压缩包。文件名为 [摘要清单](assets/uv-0.9.5.json) 中去掉 `sha256:` 前缀的值。缺失时使用正常下载缓存，摘要不一致会报错。
- `wheels/sha256.json` 是从可信包索引取得的文件名到 SHA-256 十六进制值的映射。同目录放完整的、适配目标平台和 Python 3.13 的 wheel 依赖。存在清单时，构建三道 PyTorch 题的派生镜像前逐个校验并复制列出的包，使用官方脚本指定的依赖版本断网运行 pytest 启动检查。缺少清单时沿用原有的在线构建流程。离线选项仅用于准备评分依赖和评分进程。

已打包任务固定引用镜像 ID。要更换已准备好的依赖，请使用新缓存目录，避免与原任务池混用。

## 资源和并发

默认每个任务容器使用 32 核 CPU、48 GiB 内存，Agent 时限为 10800 秒。显式设置优先，例如 `--eval-settings '{"agent_timeout":7200,"task_runtime_config":{"cpus":16,"memory":"24g"}}'`。这些默认值覆盖原题的对应限制，比较成绩时应记录所用配置。

`--benchmark-settings` 的 `prepare_workers` 控制任务池准备和可选试启动的并行题数，默认 4。正式评测仍由 EnvWeaver 调度，`--concurrency` 默认 1，也可按阶段设置，例如 `--concurrency '{"setup":4,"agent":16,"verify":4}'`。排队中的题目也可能持有容器，请结合机器容量设置上限。

运行时查看输出目录的 `stage-metrics.json`。每秒刷新，结束时再写一次。按 setup、agent、verify 分别记录实际开始次数 `started`、当前并发 `active`、峰值 `peak`、按时间加权的平均并发 `mean_concurrency`、累计占用槽位秒数 `execution_seconds` 和累计等待槽位秒数 `wait_seconds`。并行任务的累计秒数可能超过墙钟时间。指标包括重试，排队时间单列，运行超时后尚未退出的工作仍计入占用。续跑时上一次统计保留为 `stage-metrics-<时间戳>.json`。

## 参数怎么填

默认 Harness 是 `Terminus2Agent`。

| 参数 | 填法 |
|---|---|
| `--harness-settings` | 传给 Agent 的 JSON 参数，字段见下表。 |
| `--benchmark-settings` | 可选。配置 APT 镜像、Python 包索引、直连主机、下载重试和准备并发，见下文。 |
| `--setup-proxy` | 可选。下载原题或构建镜像时需要代理才填 HTTP(S) 地址。Docker 拉取基础镜像使用 Docker 自身的代理配置。 |
| `--runtime-proxy` | 可选。做题容器需要代理访问外网时填写容器可达的 HTTP(S) 地址。 |

| Terminus2Agent 字段 | 填什么 |
|---|---|
| `model` | 必填。带提供方前缀的模型名，如 `openai/Qwen3.8-27B`。 |
| `options` | 可选。Terminus 2 原生参数。自建服务在 `api_base` 填沙箱可达的模型 API 地址；需要覆盖采样温度时填 `temperature`。 |
| `env` | 可选。传给沙箱内 Agent 的环境变量字典。使用需要鉴权的 OpenAI 兼容服务时填 `OPENAI_API_KEY`。 |
| `cache` | 是否复用 Agent 安装缓存，默认 `true`。 |

## 在国内服务器运行

以下示例让 APT 和 PyPI 都通过容器代理访问同一镜像站。请先把 `SETUP_PROXY` 设为宿主机可用的代理地址，把 `RUNTIME_PROXY` 设为容器可用的地址，并设置 `SSL_CERT_FILE`。把示例中的参数附加到 `run` 或 `prepare`，其余评测参数不变。

```bash
--setup-proxy "$SETUP_PROXY" \
--runtime-proxy "$RUNTIME_PROXY" \
--benchmark-settings '{
  "apt_mirror": "https://mirrors.ustc.edu.cn",
  "pypi_index": "https://mirrors.ustc.edu.cn/pypi/simple",
  "retries": 3,
  "timeout": 60
}'
```

`apt_mirror` 填同时提供 Debian、Ubuntu 仓库的镜像根地址，未设置时沿用题目自带的常规源。对已知归档的 Debian 仓库，框架按仓库路径和发行版代号使用 `https://archive.debian.org`。例如 `bullseye-security` 使用归档源，`bullseye` 和 `bullseye-updates` 仍使用指定镜像或原始地址。支持传统 `.list` 和 deb822 `.sources`，保留组件、签名校验及第三方源。归档规则见 [apt-sources.awk](assets/apt-sources.awk)，新增归档需核实相应 Release 信息后更新规则。

已传入 CA 合集时，APT 引导 Python、安装 tmux 和执行官方测试均使用同一份证书。没有可用 CA 时才使用原有的临时 HTTP 引导流程，并保留 APT 签名校验。
`pypi_index` 填不带凭据的 Simple API 地址，默认沿用原索引。中科大 PyPI 地址为 `https://mirrors.ustc.edu.cn/pypi/simple`。
如果宿主机上的 SDK 下载也需要代理，启动前设置 `export HTTP_PROXY="$SETUP_PROXY" HTTPS_PROXY="$SETUP_PROXY"`。检查 `NO_PROXY` 和 `no_proxy`，保留本地与模型地址，移除需要走代理的镜像域名。`direct_hosts` 默认为空，只有确认需要直连时才添加。修改镜像或直连列表会使用新的任务池，请为新运行选择新的 `--output`。
`retries` 是 APT、pip 和 uv 遇到下载故障时的额外重试次数，默认 3。单次网络超时 `timeout` 默认 60 秒。

首次运行会先从官方任务镜像准备两道 QEMU 题的 Python，以及三道 PyTorch 题的官方评分依赖。PyTorch 依赖可能有数 GB，构建时会断网检查评分命令能否启动。准备成功后才进入 Eval，同配置重跑复用本地镜像。其他题仍可按需联网安装依赖。
