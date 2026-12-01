"""「归源」：推理骨架 + okmem 证据单一实现，且不阻塞事件循环。"""

import asyncio
import threading
from pathlib import Path
from unittest.mock import patch

from openkitsune.agent import reasoning_evidence
from openkitsune.api.routes import chat
from openkitsune.core import _agent_runtime


def test_async_builder_offloads_to_worker_thread():
    main_thread = threading.current_thread().name

    def _fake(msg: str) -> str:
        return f"{msg}|{threading.current_thread().name}"

    async def _run() -> str:
        with patch.object(
            reasoning_evidence, "build_reasoning_injection_with_evidence", _fake
        ):
            return await reasoning_evidence.build_reasoning_injection_async("你好")

    msg, thread_name = asyncio.run(_run()).split("|", 1)

    assert msg == "你好"
    assert thread_name != main_thread


def test_async_builder_returns_sync_result_verbatim():
    def _fake(msg: str) -> str:
        return f"PLAN::{msg}"

    async def _run() -> str:
        with patch.object(
            reasoning_evidence, "build_reasoning_injection_with_evidence", _fake
        ):
            return await reasoning_evidence.build_reasoning_injection_async(
                "权衡一下成本与稳定性"
            )

    assert asyncio.run(_run()) == "PLAN::权衡一下成本与稳定性"


def test_api_path_awaits_shared_async_builder():
    """API SSE 主链必须 await 共享异步实现；本地副本已删除（单一源头）。"""
    source = Path(chat.__file__).read_text(encoding="utf-8")

    assert "await build_reasoning_injection_async(" in source
    assert "_build_reasoning_injection" not in source


def test_agent_path_awaits_shared_async_builder():
    """主对话路径与 CLI 单任务路径都走同一实现（两个调用点）。"""
    source = Path(_agent_runtime.__file__).read_text(encoding="utf-8")

    assert source.count("await build_reasoning_injection_async(") == 2
    assert "_maybe_build_reasoning_injection" not in source


def test_okmem_evidence_has_single_owner():
    """十法证据的 okmem 查询只允许存在于 reasoning_evidence 一处。"""
    src_root = Path(reasoning_evidence.__file__).resolve().parents[1]
    owners = [
        path.resolve()
        for path in src_root.rglob("*.py")
        if "abductive_explanations" in path.read_text(encoding="utf-8", errors="ignore")
    ]

    assert owners == [Path(reasoning_evidence.__file__).resolve()]


def test_reasoning_coop_only_reached_through_the_facade():
    """生产代码不得绕过门面直接依赖内部纯规则引擎。"""
    src_root = Path(reasoning_evidence.__file__).resolve().parents[1]
    internal = {"reasoning_coop.py", "reasoning_evidence.py"}
    offenders = [
        path.name
        for path in src_root.rglob("*.py")
        if path.name not in internal
        and "reasoning_coop import" in path.read_text(encoding="utf-8", errors="ignore")
    ]

    assert offenders == []
