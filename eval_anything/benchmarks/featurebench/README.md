# FeatureBench Fast

[官方 fast 题集](https://huggingface.co/datasets/LiberCoders/FeatureBench/tree/76b4a4566e04f4bcc13c35125d4f301791efa736) 共 100 道 Level 1 题，使用 18 个 Docker 镜像。默认使用 `MiniSweAgent`，每题限时 2 小时。

## 先检查或准备环境

直接 `run` 会自动准备并复用本地资源。也可以在项目根目录单独运行以下命令，无需模型或密钥。

```bash
# 只检查本地资源，缺项见输出中的 problems
uv run eval-anything prepare featurebench-fast --check-only

# 补齐题包、评分材料和镜像，生成任务池
uv run eval-anything prepare featurebench-fast

# 抽查一道题的 setup、权限、网络隔离和评分容器启动
uv run eval-anything prepare featurebench-fast --verify-setup \
  --task pypa__packaging.013f3b03.test_metadata.e00b5801.lv1
```

`--task` 仅限 `prepare`。最后一条命令去掉 `--task` 及题目 ID 后会检查全部 100 题。预检使用临时容器，不安装 Agent、不调用模型，也不跑评分测试。

## 运行

把模型名和 API 地址换成你的服务配置。模型地址须从宿主机可达。可沿用 Docker 默认网桥的网关地址，代理会连接宿主机同端口的回环地址。服务需要鉴权时，将 `EMPTY` 换成密钥。

```bash
export OPENAI_API_KEY="EMPTY"

uv run eval-anything run featurebench-fast \
  --concurrency '{"setup":4,"agent":16,"verify":4}' \
  --harness-settings '{
    "model": "openai/Qwen3.8-27B",
    "env": {
      "OPENAI_API_BASE": "http://your-gateway:9000/v1",
      "OPENAI_API_KEY": "${OPENAI_API_KEY}"
    }
  }' \
  --output outputs/featurebench-fast
```

| 参数 | 填法 |
|---|---|
| `--benchmark-settings` | `'{"prepare_workers":4}'` 控制任务池准备和试启动并发，默认 4。 |
| `--concurrency` | 正式评测并发，默认 1。示例中准备、做题、评分的并发上限分别为 4、16、4。 |
| `--setup-proxy` | 可选。下载题包和评分材料时使用的代理。Docker 拉取镜像使用自身的代理配置。 |
| `--runtime-proxy` | 可选。仅供容器准备环境和安装 Agent 使用，填写容器可达的地址。 |
| `--resume` | 中断后沿用原配置和输出目录，在原命令末尾加此开关。 |

## 做题时的隔离

安装 Agent 后，框架断开做题容器的 Docker 网络。每题使用一个临时转发容器，只允许访问配置的模型服务（协议、主机和端口）。评分容器始终断网。请使用本机 Docker 和独立的模型服务地址，勿将通用代理填为模型地址。

默认 `MiniSweAgent` 使用官方 `fbagent` 普通用户执行命令，可修改 `/testbed`，不能读取控制程序私有目录。模型密钥和代理变量会从命令环境中移除。其他受支持的 CLI Agent 同样受网络限制，执行身份由各自的适配器决定。隔离启用前的评测请保留原结果，新评测使用新输出目录。

## 看结果

正式评测跑全部 100 题。Agent 看不到隐藏测试。评分时在独立的干净容器里重放补丁，隐藏测试和回归测试全部通过才算解出。

- 在 `summary.json` 中先看 `resolved_rate`（解出题数 ÷ 100）和 `invalid`（无有效评分的题数）。`pass_rate` 是有评分报告的题目中隐藏测试通过率的均值。
- `round-1/patches/<instance_id>.diff` 保存每题提交的补丁。
