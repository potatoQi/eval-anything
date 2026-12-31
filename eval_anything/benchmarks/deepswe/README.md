# DeepSWE v1.1

首次运行自动准备 113 道题。基础镜像和加装工具后的镜像由 Docker 管理。任务池保存在 `.cache/eval-anything/deepswe-v1.1/<revision>/pool-*/`，每题包含题面、测试、评分脚本、Mini 配置和镜像引用。

## 参数怎么填

默认 Harness 是 `MiniSweAgent`。

| 参数 | 填法 |
|---|---|
| `--harness-settings` | 传给 Agent 的 JSON 参数，字段见下表。 |
| `--benchmark-settings` | 必填。`gateway.url` 填宿主机可访问的上游模型 API 地址（通常以 `/v1` 结尾），`gateway.api_key` 填其密钥。两项均为非空字符串。`gateway.timeout` 可选，单位为秒，默认 `3700`，须为正数。它限制网关连接上游和两次读取之间的等待时间。 |
| `--setup-proxy` | 可选。下载原题或构建依赖需要代理时填 HTTP(S) 地址。Docker 拉取基础镜像使用 Docker 自身的代理配置。 |
| `--runtime-proxy` | 必须省略。做题容器使用隔离网络，模型请求走上述网关。 |

```bash
--benchmark-settings '{"gateway":{"url":"${DEEPSWE_API_BASE}","api_key":"${DEEPSWE_API_KEY}","timeout":3700}}'
```

MiniSweAgent 的请求超时单独配置，例如在 `extra_args` 里加 `"-c", "model.model_kwargs.timeout=3800"`。

| MiniSweAgent 字段 | 填什么 |
|---|---|
| `model` | 模型名，如 `openai/Qwen3.8-27B`。省略时由 Mini 的配置决定。 |
| `version` | 填要使用的 mini-swe-agent 2.x 版本，省略时使用镜像预装版本。 |
| `env` | 沙箱环境变量字典。把 `OPENAI_API_BASE` 和 `OPENAI_API_KEY` 分别设为 `${GATEWAY_URL}` 和 `${GATEWAY_TOKEN}`，由评测程序填入，无需 export。 |
| `extra_args` | 原生 Mini CLI 参数列表。用 `-c /opt/deepswe/mini.yaml` 加载随题配置，再用 `-c` 指定网关和 Qwen 采样参数。 |
| `cache` | 是否复用 Agent 安装缓存，默认 `true`。 |
