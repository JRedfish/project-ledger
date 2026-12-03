"""模型调用：一个窄接口，后面可以换实现。

为什么要单独一层：

- 命令行和 shell hook 都是**独立进程**，拿不到 Hermes 传下来的 ``ctx``，
  所以必须自己从 ``config.yaml`` 解析 provider 和凭据；
- 插件装好以后，界面里发起的调用可以用 ``ctx.llm.complete()``（凭据由宿主管），
  那时只需要在本文件里加一个实现，**调用方一行都不用改**。

对外只有两个函数：``complete(prompt)`` 和 ``complete_json(prompt)``。
不引入第三方包，HTTP 用标准库 ``urllib``。

配置来源（顺序固定）：

1. ``$HERMES_HOME/config.yaml`` 的 ``model`` 段：``default`` / ``provider`` /
   ``base_url`` / ``api_mode`` / ``key_env``；
2. 密钥：先看进程环境变量 ``key_env``，再看 ``$HERMES_HOME/.env``。
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional, Union

from ledger import db

#: 从 config.yaml 的 model 段里读这五个键。
REQUIRED_KEYS = ("default", "provider", "base_url", "api_mode", "key_env")

#: 目前只实现 OpenAI 兼容的 chat completions。
SUPPORTED_API_MODES = ("chat_completions",)

DEFAULT_TIMEOUT = 60.0
DEFAULT_MAX_TOKENS = 800

_JSON_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


class LLMError(RuntimeError):
    """配置缺失、网络失败或返回格式不对。调用方负责记日志，不要打断对话。"""


@dataclass(frozen=True)
class ModelConfig:
    model: str
    provider: str
    base_url: str
    api_mode: str
    key_env: str
    api_key: str

    @property
    def endpoint(self) -> str:
        return self.base_url.rstrip("/") + "/chat/completions"


def _read_model_block(config_path: Path) -> Dict[str, str]:
    """只解析 ``config.yaml`` 里 ``model:`` 下的两层标量。

    不引入 PyYAML：系统自带的 python3 没有这个包，而这个模块要在任何
    Python 3.9+ 上都能跑。只认「两格缩进 + ``key: value``」，遇到别的写法
    会读不到值，然后由 ``load_model_config`` 明确报错——不会静默读错。
    """

    values: Dict[str, str] = {}
    in_model = False
    for raw in config_path.read_text(encoding="utf-8").splitlines():
        line = raw.split(" #")[0].rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not raw.startswith(" "):
            in_model = line.strip() == "model:"
            continue
        if not in_model or not raw.startswith("  ") or raw.startswith("    "):
            continue
        key, sep, value = line.strip().partition(":")
        if not sep:
            continue
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _read_env_file(path: Path) -> Dict[str, str]:
    values: Dict[str, str] = {}
    if not path.exists():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def load_model_config(
    home: Optional[Union[str, Path]] = None,
    environ: Optional[Dict[str, str]] = None,
) -> ModelConfig:
    """读出当前生效的模型配置。缺哪项就报哪项，不猜默认值。"""

    base = Path(home) if home else db.hermes_home()
    env = dict(os.environ if environ is None else environ)

    config_path = base / "config.yaml"
    if not config_path.is_file():
        raise LLMError("找不到配置文件：{}".format(config_path))

    values = _read_model_block(config_path)
    missing = [key for key in REQUIRED_KEYS if not values.get(key)]
    if missing:
        raise LLMError(
            "{} 的 model 段缺少：{}（该段可能用了本模块不支持的写法）".format(
                config_path, ", ".join(missing)
            )
        )

    key_env = values["key_env"]
    api_key = env.get(key_env) or _read_env_file(base / ".env").get(key_env)
    if not api_key:
        raise LLMError(
            "找不到密钥：环境变量 {} 和 {} 里都没有".format(key_env, base / ".env")
        )

    api_mode = values["api_mode"]
    if api_mode not in SUPPORTED_API_MODES:
        raise LLMError(
            "暂不支持 api_mode={}，目前只实现了 {}".format(api_mode, SUPPORTED_API_MODES)
        )

    return ModelConfig(
        model=values["default"],
        provider=values["provider"],
        base_url=values["base_url"],
        api_mode=api_mode,
        key_env=key_env,
        api_key=api_key,
    )


def _post_json(url: str, payload: Dict[str, Any], api_key: str, timeout: float) -> Dict[str, Any]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + api_key,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:400]
        raise LLMError("模型接口返回 HTTP {}：{}".format(exc.code, detail)) from exc
    except urllib.error.URLError as exc:
        raise LLMError("连不上模型接口 {}：{}".format(url, exc.reason)) from exc
    except TimeoutError as exc:
        raise LLMError("模型接口超时（{} 秒）：{}".format(timeout, url)) from exc

    try:
        return json.loads(body)
    except json.JSONDecodeError as exc:
        raise LLMError("模型接口返回的不是 JSON：{}".format(body[:200])) from exc


def complete(
    prompt: str,
    system: Optional[str] = None,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    temperature: float = 0.0,
    timeout: float = DEFAULT_TIMEOUT,
    config: Optional[ModelConfig] = None,
) -> str:
    """给一段话，返回模型的回答文本。所有模型调用都从这里走。"""

    if not prompt.strip():
        raise ValueError("prompt 不能为空")

    settings = config or load_model_config()
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})

    payload = {
        "model": settings.model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "stream": False,
    }
    data = _post_json(settings.endpoint, payload, settings.api_key, timeout)

    try:
        message = data["choices"][0]["message"]
    except (KeyError, IndexError, TypeError) as exc:
        raise LLMError("返回结构不认识：{}".format(json.dumps(data)[:300])) from exc

    content = (message.get("content") or "").strip()
    if not content:
        # deepseek-flash 这类推理模型先产生 reasoning_content，再产生 content。
        # 如果 max_tokens 被思考过程吃光，content 就是空的——必须报出来，
        # 否则调用方只会看到「空摘要」，查不到原因。
        reasoning = message.get("reasoning_content") or ""
        raise LLMError(
            "模型只输出了推理、没有正文（推理 {} 字，max_tokens={}）。"
            "预算可能被思考过程吃光，需要加大 max_tokens。".format(len(reasoning), max_tokens)
        )
    return content


def extract_json(text: str) -> Any:
    """从模型输出里取出 JSON。

    模型常见的三种答法都要能处理：裸 JSON、`````json`` 代码块、前后带一句废话。
    """

    cleaned = text.strip()
    cleaned = _JSON_FENCE.sub("", cleaned).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass

    start = min(
        (index for index in (cleaned.find("{"), cleaned.find("[")) if index >= 0),
        default=-1,
    )
    if start < 0:
        raise LLMError("输出里没有 JSON：{}".format(text[:200]))

    end = max(cleaned.rfind("}"), cleaned.rfind("]"))
    if end <= start:
        raise LLMError("JSON 看起来不完整：{}".format(text[:200]))

    try:
        return json.loads(cleaned[start : end + 1])
    except json.JSONDecodeError as exc:
        raise LLMError("JSON 解析失败（{}）：{}".format(exc, text[:200])) from exc


def complete_json(
    prompt: str,
    system: Optional[str] = None,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    timeout: float = DEFAULT_TIMEOUT,
    config: Optional[ModelConfig] = None,
) -> Any:
    """要模型返回 JSON，并解析。解析失败抛 LLMError，由调用方决定重试或跳过。"""

    text = complete(
        prompt,
        system=system,
        max_tokens=max_tokens,
        temperature=0.0,
        timeout=timeout,
        config=config,
    )
    return extract_json(text)
