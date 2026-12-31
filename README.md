# eval-anything

用 EnvWeaver 运行完整的 Agent benchmark。

```bash
uv run eval-anything run terminal-bench-2.1 \
  --harness-settings '{
    "model": "openai/Qwen3.8-27B",
    "options": {
      "api_base": "http://your-gateway:8000/v1"
    },
    "env": {
      "OPENAI_API_KEY": "your-model-key"
    }
  }' \
  --output outputs/tb
```

默认执行 `uv run` 时，uv 会从 PyPI 检查并升级到最新兼容的 EnvWeaver 稳定版。要复现当前 `uv.lock` 的版本，用 `uv run --frozen`。DeepSWE、Claw Eval 和 Terminal-Bench 2.1 的镜像内 SDK 与宿主机一致，升级后会使用新的任务池。

使用本地源码时，把示例中的 `uv run` 换成 `uv run --with-editable /path/to/EnvWeaver`。

## 命令

| 命令 | 用途 |
|---|---|
| `uv run eval-anything run <benchmark> [选项]` | 运行评测，保存结果。 |
| `uv run eval-anything prepare terminal-bench-2.1 [选项]` | [准备 TB 资源和任务池](eval_anything/benchmarks/terminal/README.md)，可用 `--check-only` 只读检查或 `--verify-setup` 试启动并检查评分依赖。 |
| `uv run eval-anything prepare gdpval-aa-v2.1 [选项]` | [GDPval 资源准备、沙箱检查、搜索与抓取配置](eval_anything/benchmarks/gdpval/README.md) |
| `uv run eval-anything prepare featurebench-fast` | [FeatureBench Fast 准备、运行和黑盒评分](eval_anything/benchmarks/featurebench/README.md) |
| `uv run eval-anything score <benchmark> [选项]` | 对已有提交独立评分。[支持独立评分的 benchmark](docs/supplement.md#支持独立评分的-benchmark) |

## `run` 参数

| 参数 | 用途与默认值 | 命令片段示例 |
|---|---|---|
| `<benchmark>` | 必填，放在 `run` 后。可选值见[Benchmark 名称](docs/supplement.md#benchmark)。 | `run terminal-bench-2.1` |
| `--harness` | 填 EnvWeaver 的 Agent 类名，省略时使用该 benchmark 的默认 Agent。见 [Harness 说明](docs/supplement.md#harness)。 | `--harness MiniSweAgent` |
| `--harness-settings` | 传给所选 Agent 的构造参数，例如模型、服务地址和密钥。 | `--harness-settings '{"model":"openai/Qwen3.8-27B"}'` |
| `--eval-settings` | 传给 EnvWeaver `EvalConfig` 的参数。 | `--eval-settings '{"max_retries":2}'` |
| `--benchmark-settings` | Benchmark 专属参数。直接透传给各 Benchmark 适配器 | `--benchmark-settings '{"gateway":{"url":"http://your-gateway:8000/v1","api_key":"your-model-key"}}'` |
| `--concurrency` | 并发上限，默认 1。可填正整数，或分别设置准备、做题和评分三个阶段的上限。 | `--concurrency 16` 或 `--concurrency '{"setup":4,"agent":16,"verify":4}'` |
| `--cache` | 原始数据和任务池的缓存目录，中断后复用同一目录可续传题包，默认 `.cache/eval-anything`。 | `--cache /data/eval-cache` |
| `--output` | 本次运行的输出目录，默认 `outputs/run`。 | `--output outputs/tb` |
| `--setup-proxy` | 下载原题、附件和构建依赖时使用的 HTTP(S) 代理，可省略。Docker 拉取镜像使用 Docker 自身的代理配置。 | `--setup-proxy http://proxy:8080` |
| `--runtime-proxy` | 评测期间的 HTTP(S) 代理，可省略。有需要用到的 Benchmark 会使用该字段。 | `--runtime-proxy http://proxy:8080` |
| `--resume` | 在原命令末尾加此开关，沿用相同的 benchmark、Agent 实现、设置和输出目录。旧记录若将 Claw、GDPval 或 Last Exam 的适配器标为 SDK 原生类，请改用新输出目录。 | `--output outputs/tb --resume` |
| `-h`、`--help` | 显示命令帮助并退出。 | `uv run eval-anything run --help` |

## Docker 任务容器的 CA 证书

`run` 和 `prepare --verify-setup` 自动读取宿主进程的 `SSL_CERT_FILE`。已在登录环境里设置时，原命令即可使用。未设置或为空时，沿用容器自己的证书配置。代理地址仍由 `--setup-proxy` 和 `--runtime-proxy` 分别指定。

请使用包含所需公共根和自定义根的完整 PEM 合集。程序提取 CA 证书后，通过 EnvWeaver 的 `task.context` 在题目 setup 前复制到任务容器的 `/tmp/eval-anything-ca-bundle.pem`，并为 `SSL_CERT_FILE`、`REQUESTS_CA_BUNDLE`、`CURL_CA_BUNDLE`、`PIP_CERT`、`GIT_SSL_CAINFO` 提供默认值。任务容器能读取这些公开证书。文件不可读或无法解析出 CA 时，运行会报错。
APT 使用 `APT_CONFIG` 指向容器内的临时配置，其中 `Acquire::https::CaInfo` 指向同一份 CA 合集。对缺少 Python 3 且使用 APT 的 Docker 任务，eval-anything 通过 EnvWeaver 的 `Runtime.register` 在 Python 引导前先复制这两个文件，后续仍走 `task.context`。容器环境显式提供 `APT_CONFIG` 时沿用原值。升级 SDK 时需复测这条路径，启动适配器用到了 EnvWeaver Docker 后端的 `_docker` 方法。

- 在任务配置或 `--eval-settings` 的 `task_runtime_config.env` 里显式设置 `SSL_CERT_FILE` 会跳过自动传递，路径须在容器内有效。单独设置其他工具的变量只覆盖对应工具。
- 如需临时停用，可用 `env -u SSL_CERT_FILE uv run eval-anything run ...`。自动传递的证书内容参与 `--resume` 校验，更新证书后请使用新的输出目录。
- 传递范围为 Docker 任务容器。镜像拉取、构建和独立评分容器有各自的证书配置。仅执行 `prepare` 或 `--check-only` 时不会注入证书。

## `score` 参数

| 参数 | 用途与默认值 | 命令片段示例 |
|---|---|---|
| `<benchmark>` | 必填，选择支持独立评分的 benchmark。 | `score gdpval-aa-v2.1` |
| `--output` | 必填，评分结果的输出目录。 | `--output outputs/comparison` |
| `--task` | 只评指定的任务 ID，可重复传入。省略时评所有可评分的任务。 | `--task <id1> --task <id2>` |
| `--concurrency` | 同时评分的任务数，填正整数，默认 1。 | `--concurrency 4` |
| `--cache` | 评分资源的缓存目录，默认 `.cache/eval-anything`。 | `--cache /data/eval-cache` |
| `--setup-proxy` | 下载评分资源时使用的 HTTP(S) 代理，可省略。 | `--setup-proxy http://proxy:8080` |
| `--resume` | 从同一输出目录续跑，复用已完成的评分。 | `--output outputs/comparison --resume` |
| `-h`、`--help` | 显示评分命令帮助。 | `uv run eval-anything score --help` |
