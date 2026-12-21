"""安装即用：写两个 cron 脚本、建两条定时任务、维护「插件已启用」标记。

插件启用（``register(ctx)``）时调 ``setup()``：
1. 在 ``<HERMES_HOME>/scripts/`` 写 ``ledger-tick.sh`` / ``ledger-daily.sh``；
2. 在 Hermes 的 cron 里补建同名任务（已存在就跳过，不重复建、不改用户改过的）；
3. 写插件根目录的 ``.active`` 标记；插件卸载/禁用时由 ``on_unload`` 删掉，
   脚本看到标记不在就直接退出，所以禁用插件后定时任务不会再调模型。

任何一步失败都只记日志、不抛异常：自动配置是便利，不能挡住插件加载。
"""

from __future__ import annotations

import logging
import os
import shlex
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

LOGGER = logging.getLogger(__name__)

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
ACTIVE_MARKER = ".active"

# 与 README 里手动建的两条任务同名：老用户手动建过也不会出现两份。
JOB_SPECS = (
    {
        "name": "project-ledger tick",
        "schedule": "*/5 * * * *",
        "script": "ledger-tick.sh",
        "args": "tick --idle-minutes 10 --quiet",
    },
    {
        "name": "project-ledger daily",
        "schedule": "0 3 * * *",
        "script": "ledger-daily.sh",
        "args": "daily --quiet",
    },
)


def hermes_home() -> Path:
    """当前 Hermes home：优先 ``HERMES_HOME`` 环境变量，其次 Hermes 自己的解析，最后 ``~/.hermes``。"""

    env = os.environ.get("HERMES_HOME")
    if env:
        return Path(env).expanduser()
    try:
        from hermes_constants import get_hermes_home  # type: ignore

        return Path(get_hermes_home()).expanduser()
    except Exception:
        return Path.home() / ".hermes"


def marker_path(plugin_root: Optional[Path] = None) -> Path:
    return (Path(plugin_root) if plugin_root is not None else PLUGIN_ROOT) / ACTIVE_MARKER


def mark_active(plugin_root: Optional[Path] = None) -> Path:
    """写启用标记；cron 脚本靠它判断插件是否还在启用状态。"""

    path = marker_path(plugin_root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("active\n", encoding="utf-8")
    except OSError:
        LOGGER.warning("project-ledger: 写启用标记失败 %s", path, exc_info=True)
    return path


def clear_active(plugin_root: Optional[Path] = None) -> None:
    """删启用标记（``on_unload`` 回调）。删不掉只记日志，不抛。"""

    path = marker_path(plugin_root)
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        LOGGER.warning("project-ledger: 删启用标记失败 %s", path, exc_info=True)


def script_text(plugin_root: Path, spec: Dict[str, str]) -> str:
    """cron 脚本内容：先看启用标记，再 cd 到插件目录跑 ``ledger.cli``。"""

    plugin = shlex.quote(str(plugin_root))
    marker = shlex.quote(str(plugin_root / ACTIVE_MARKER))
    return (
        "#!/bin/bash\n"
        "# project-ledger 自动生成的定时脚本（插件启用/重装时会覆盖，不用手改）。\n"
        "set -euo pipefail\n"
        "PLUGIN={plugin}\n"
        "# 插件被禁用时 on_unload 会删掉这个标记；标记不在就直接退出，不花任何模型调用。\n"
        "[ -f {marker} ] || exit 0\n"
        "cd \"$PLUGIN\"\n"
        "exec \"${{PROJECT_LEDGER_PYTHON:-python3}}\" -m ledger.cli {args}\n"
    ).format(plugin=plugin, marker=marker, args=spec["args"])


def ensure_scripts(
    home: Optional[Path] = None,
    plugin_root: Optional[Path] = None,
    specs: Optional[tuple] = None,
) -> List[str]:
    """把两个 cron 脚本写进 ``<home>/scripts/``；内容没变就不动。返回写入/更新的文件名。"""

    home_path = Path(home) if home is not None else hermes_home()
    root = Path(plugin_root) if plugin_root is not None else PLUGIN_ROOT
    scripts_dir = home_path / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    written: List[str] = []
    for spec in specs or JOB_SPECS:
        target = scripts_dir / spec["script"]
        text = script_text(root, spec)
        try:
            if target.exists() and target.read_text(encoding="utf-8") == text:
                continue
        except OSError:
            pass
        target.write_text(text, encoding="utf-8")
        try:
            target.chmod(0o755)
        except OSError:
            pass
        written.append(spec["script"])
    return written


def ensure_cron_jobs(
    specs: Optional[tuple] = None,
    load_jobs: Optional[Callable[[], List[Dict[str, Any]]]] = None,
    create_job: Optional[Callable[..., Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """缺哪条建哪条（``--no-agent`` 脚本任务，不调模型）。返回 ``{created, skipped, errors}``。"""

    result: Dict[str, Any] = {"created": [], "skipped": [], "errors": []}
    try:
        if load_jobs is None or create_job is None:
            from cron.jobs import load_jobs as _load_jobs  # type: ignore
            from cron.scheduler import (  # type: ignore
                create_job_with_scheduler_registration as _create,
            )

            load_jobs = load_jobs or _load_jobs
            create_job = create_job or _create
        existing = {
            str(job.get("name") or "")
            for job in load_jobs()
            if isinstance(job, dict)
        }
    except Exception as exc:
        result["errors"].append("读取 cron 任务失败：{}".format(exc))
        LOGGER.warning("project-ledger: 读取 cron 任务失败", exc_info=True)
        return result

    for spec in specs or JOB_SPECS:
        if spec["name"] in existing:
            result["skipped"].append(spec["name"])
            continue
        try:
            create_job(
                name=spec["name"],
                schedule=spec["schedule"],
                prompt="",
                script=spec["script"],
                no_agent=True,
                deliver="local",
            )
            result["created"].append(spec["name"])
        except Exception as exc:  # 任务已存盘但登记调度失败也会走到这里，下次启动会重试登记
            result["errors"].append("{}：{}".format(spec["name"], exc))
            LOGGER.warning("project-ledger: 建 cron 任务失败 %s", spec["name"], exc_info=True)
    return result


def setup(
    home: Optional[Path] = None,
    plugin_root: Optional[Path] = None,
    load_jobs: Optional[Callable[[], List[Dict[str, Any]]]] = None,
    create_job: Optional[Callable[..., Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """插件启用时调一次：标记 + 脚本 + cron 任务。绝不抛异常。"""

    root = Path(plugin_root) if plugin_root is not None else PLUGIN_ROOT
    report: Dict[str, Any] = {"scripts": [], "created": [], "skipped": [], "errors": []}
    try:
        mark_active(root)
    except Exception as exc:  # mark_active 已经吞了 OSError，这里兜底
        report["errors"].append("启用标记失败：{}".format(exc))
    try:
        report["scripts"] = ensure_scripts(home=home, plugin_root=root)
    except Exception as exc:
        report["errors"].append("写脚本失败：{}".format(exc))
        LOGGER.warning("project-ledger: 写 cron 脚本失败", exc_info=True)
    try:
        jobs = ensure_cron_jobs(load_jobs=load_jobs, create_job=create_job)
        report["created"] = jobs.get("created", [])
        report["skipped"] = jobs.get("skipped", [])
        report["errors"].extend(jobs.get("errors", []))
    except Exception as exc:
        report["errors"].append("建 cron 任务失败：{}".format(exc))
        LOGGER.warning("project-ledger: 建 cron 任务失败", exc_info=True)
    return report
