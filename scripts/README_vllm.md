# 本地调用算力自由上的 vLLM

## 检查服务

安装项目依赖后，从仓库根目录运行共享检查命令。它用两个小请求检查正式抽取的 JSON 输出和验证标签接口。

```bash
python extraction/check_api.py --backend vllm
```

检查命令读取 `VLLM_BASE_URL`、`VLLM_MODEL` 和 `VLLM_API_KEY`，可通过 `--base-url`、`--model` 和 `--timeout` 覆盖单次请求配置。服务端启用 API key 时，在环境中填写对应密钥。

## 修复端口与监听地址

原命令监听 `127.0.0.1:8001`，平台公网地址对应 `8000`。如果已配置 `8000 → 127.0.0.1:8001` 的反向代理，可以保留原命令并检查代理日志；否则，建议停止原 vLLM 进程，然后让 vLLM 直接监听平台开放的端口：

```bash
vllm serve /root/gpufree-data/models/Qwen3-32B-AWQ \
  --served-model-name Qwen/Qwen3-32B-AWQ \
  --host 0.0.0.0 \
  --port 8000 \
  --max-model-len 32768 \
  --gpu-memory-utilization 0.90 \
  --max-num-seqs 1 \
  --default-chat-template-kwargs '{"enable_thinking": false}'
```

先在服务器检查监听情况，确认 8000 没有被其他服务占用：

```bash
ss -lntp | grep -E ':8000|:8001'
curl -sS http://127.0.0.1:8001/v1/models
```

上面的第二条命令用于检查原服务。改为 8000 并等待模型加载完成后，检查新服务：

```bash
curl -sS http://127.0.0.1:8000/v1/models
```

服务器本机检查成功后，再从本地运行测试脚本。`0.0.0.0` 是服务器监听地址，本地客户端仍使用公网 HTTPS 地址。

## 与已有程序集成

vLLM 提供 OpenAI 兼容接口。已有兼容客户端应配置上述 API 基址、模型名称，以及服务端实际启用的密钥。对话请求是 `POST /v1/chat/completions`；基址已含 `/v1` 时，不要重复拼接。

官方接口说明：[vLLM OpenAI 兼容服务](https://docs.vllm.ai/en/stable/serving/online_serving/openai_compatible_server/)。
