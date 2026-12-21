"""Hermes 插件入口：把 post_llm_call 接到台账触发层。

插件装到 ~/.hermes/plugins/project-ledger/ 并被启用后，Hermes 会调用 register(ctx)。
hook 回调只把 session_id 丢给后台线程，立即返回；真正的摘要、归类、落盘都在
ledger.trigger 里做，失败只写 logs/ledger.log，不影响当前对话。
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Dict

from .ledger import autosetup, trigger


def _run(session_id: str) -> None:
    try:
        trigger.handle_hook_payload({"session_id": session_id})
    except Exception:
        # trigger 内部已经记日志；这里只兜住后台线程，避免 traceback 打到宿主 stderr。
        pass


def register(ctx: Any) -> None:
    def on_post_llm_call(session_id: str = "", **kwargs: Any) -> None:
        del kwargs
        if not session_id:
            return
        threading.Thread(
            target=_run,
            args=(session_id,),
            name="project-ledger-hook",
            daemon=True,
        ).start()

    ctx.register_hook("post_llm_call", on_post_llm_call)

    # 安装即用：写 cron 脚本、建两条定时任务、写启用标记。失败只记日志，不影响加载。
    try:
        autosetup.setup()
    except Exception:
        pass

    # 禁用/重载时删启用标记（定时脚本看到标记不在就不再跑）；重载后 register 会再写回来。
    on_unload = getattr(ctx, "on_unload", None)
    if callable(on_unload):
        try:
            on_unload(autosetup.clear_active)
        except Exception:
            pass
