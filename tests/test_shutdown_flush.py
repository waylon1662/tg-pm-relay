#!/usr/bin/env python3
"""停机落盘与防抖落盘各状态测试(2026-12-05):纯逻辑/假客户端,不连 Telegram。

覆盖 用户 问的「各种状态下」:
- 突发合并:0.5 秒内多次映射更新只落盘一次(test_perf 已有,这里补直调版)
- 关键映射立即落盘,且顺带刷掉待落盘的防抖映射
- 停机落盘:SIGTERM 信号路径 / 主任务取消 / gather 异常,退出时 state 已落盘
- 断开清理抛错不盖掉落盘
- 崩溃窗口:防抖未触发进程没了,磁盘上关键映射是新的、sync 映射是旧的
- 无事件循环时同步保存(离线脚本兜底)
- 热重载:旧模块挂着的防抖任务在重载后照常触发
- flush_pending_save 单元:无任务/有任务/保存抛错/ctx 为 None

跑法: python -m unittest test_shutdown_flush -v   (需要 telethon 环境)
"""

import asyncio
import copy
import importlib.util
import json
import os
import signal
import sys
import tempfile
import types
import unittest

BASE = os.path.dirname(os.path.abspath(__file__))
if not os.path.exists(os.path.join(BASE, "relay_logic.py")):
    BASE = os.path.dirname(BASE)  # 仓库布局:测试在 tests/ 下,源码在上一级
sys.path.insert(0, os.path.join(BASE, "hot"))
sys.path.insert(0, BASE)

import relay_logic as logic
import relay_state


def _fake_acct(sub):
    """账号上下文假件:字段直接引用 state 子字典(与 relay3._make_account 一致)。"""
    return types.SimpleNamespace(
        tag="main", label="", group_id=-1001,
        topics=sub["topics"], titles=sub["titles"],
        fwd_map=sub["fwd_map"], sent_map=sub["sent_map"],
        sync_map=sub["sync_map"], sync_rev=sub["sync_rev"], sync_index={},
        mirror_topics=sub["mirror_topics"], mirror_titles=sub["mirror_titles"],
        mirror_fwd_map=sub["mirror_fwd_map"], mirror_sent_map=sub["mirror_sent_map"],
        mirror_sync_map=sub["mirror_sync_map"], mirror_sync_rev=sub["mirror_sync_rev"],
        mirror_sync_index={}, verified_topics=set(), mirror_verified_topics=set(),
    )


def _new_sub():
    return {k: relay_state._fill_default(k) for k in relay_state.ACCOUNT_STATE_KEYS}


class _LogicCtxMixin:
    """给 logic 注入假 ctx(save_json 记录深拷贝快照),并管理防抖间隔。"""

    def setUp(self):
        self.saves = []
        self.sub = _new_sub()
        self.acct = _fake_acct(self.sub)
        self.state = {"accounts": {"main": self.sub}}
        self.ctx = types.SimpleNamespace(
            accounts={"main": self.acct}, main_acct=self.acct,
            state=self.state, STATE_PATH="/tmp/x.json",
            save_json=lambda p, d: self.saves.append(copy.deepcopy(d)),
            log=lambda *a: None, GROUP_ID=-1001,
        )
        self._old_C = logic.C
        logic.C = self.ctx
        self._old_delay = logic._SAVE_DEBOUNCE_SEC
        logic._SAVE_DEBOUNCE_SEC = 0.05

    def tearDown(self):
        logic.C = self._old_C
        logic._SAVE_DEBOUNCE_SEC = self._old_delay

    def _cancel_pending(self):
        t = getattr(self.ctx, "_save_flush_task", None)
        if t is not None and not t.done():
            t.cancel()


class TestDebounceDirect(_LogicCtxMixin, unittest.TestCase):
    def test_burst_coalesces_to_one_save(self):
        async def run():
            for i in range(5):
                logic._save_state_soon()
            self.assertEqual(self.saves, [])
            await asyncio.sleep(0.15)
            self.assertEqual(len(self.saves), 1)
        asyncio.run(run())


class TestKeySaveFlushesPending(_LogicCtxMixin, unittest.TestCase):
    def test_block_cleanup_immediate_save_includes_pending_sync(self):
        async def run():
            logic._SAVE_DEBOUNCE_SEC = 30  # 防抖不自己触发,只能靠关键保存顺带刷
            self.sub["topics"]["999"] = 42
            self.sub["titles"]["999"] = "某人"
            logic._remember_sync_pair(100, 555, 200, "in", self.acct)
            self.assertEqual(self.saves, [])  # 还在防抖窗口里,没落盘
            old_del = logic._delete_topic

            async def fake_del(*a, **k):
                return True

            logic._delete_topic = fake_del
            try:
                await logic._block_cleanup(999, self.acct)
            finally:
                logic._delete_topic = old_del
                self._cancel_pending()
            self.assertEqual(len(self.saves), 1)  # 关键保存立即落盘一次
            snap = self.saves[0]["accounts"]["main"]
            self.assertNotIn("999", snap["topics"])          # 关键映射已更新
            self.assertIn("100", snap["sync_map"])           # 待落盘映射被顺带刷掉
        asyncio.run(run())


class TestCrashWindow(unittest.TestCase):
    def test_crash_loses_only_debounced_sync(self):
        fd, path = tempfile.mkstemp(suffix=".json")
        os.close(fd)

        def real_save(p, d):
            tmp = p + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False, separators=(",", ":"))
            os.replace(tmp, p)

        sub = _new_sub()
        acct = _fake_acct(sub)
        state = {"accounts": {"main": sub}}
        ctx = types.SimpleNamespace(
            accounts={"main": acct}, main_acct=acct, state=state,
            STATE_PATH=path, save_json=real_save, log=lambda *a: None,
            GROUP_ID=-1001,
        )
        old_C, old_delay = logic.C, logic._SAVE_DEBOUNCE_SEC
        logic.C = ctx
        logic._SAVE_DEBOUNCE_SEC = 30  # 防抖永远等不到触发 = 崩溃窗口
        try:
            real_save(path, state)  # 初始落盘

            async def run_then_crash():
                # 生产里映射更新总在事件循环内发生,这里也放循环内模拟
                sub["topics"]["1"] = 10
                ctx.save_json(path, state)  # 关键映射走立即落盘
                logic._remember_sync_pair(100, 555, 200, "in", acct)  # sync 只进防抖
                # 模拟进程崩溃:防抖任务被杀,没有任何 flush
                t = getattr(ctx, "_save_flush_task", None)
                if t is not None:
                    t.cancel()
                    await asyncio.sleep(0)

            asyncio.run(run_then_crash())
            with open(path, encoding="utf-8") as f:
                disk = json.load(f)["accounts"]["main"]
            self.assertEqual(disk["topics"], {"1": 10})   # 关键映射在磁盘上是新的
            self.assertEqual(disk["sync_map"], {})        # sync 映射还是旧的(丢 <=0.5 秒)
            self.assertIn("100", sub["sync_map"])         # 内存里本来有,只是没落盘
        finally:
            logic.C = old_C
            logic._SAVE_DEBOUNCE_SEC = old_delay
            os.unlink(path)


class TestNoLoopSyncSave(_LogicCtxMixin, unittest.TestCase):
    def test_save_soon_without_running_loop_saves_sync(self):
        # 本测试不在 asyncio.run 里:无运行中的事件循环,create_task 抛
        # RuntimeError,应走同步保存兜底(离线脚本场景)。
        logic._save_state_soon()
        self.assertEqual(len(self.saves), 1)


class TestReloadKeepsFlush(unittest.TestCase):
    def test_old_module_flush_task_survives_reload(self):
        def load(name):
            spec = importlib.util.spec_from_file_location(
                name, os.path.join(BASE, "relay_logic.py"))
            m = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(m)
            return m

        async def run():
            saves = []
            state = {"accounts": {"main": {"sync_map": {}}}}
            ctx = types.SimpleNamespace(
                state=state, STATE_PATH="/tmp/x.json",
                save_json=lambda p, d: saves.append(
                    copy.deepcopy(d["accounts"]["main"]["sync_map"])),
                log=lambda *a: None,
            )
            old = load("relay_logic_old_for_test")
            old.C = ctx
            old._SAVE_DEBOUNCE_SEC = 0.05
            state["accounts"]["main"]["sync_map"]["1"] = ["in", 555, 200]
            old._save_state_soon()  # 旧模块挂上防抖任务

            # 热重载:全新模块对象,register 的关键步只是 C 赋值
            # (已读源码确认 register 不取消 _save_flush_task)
            new = load("relay_logic_new_for_test")
            new.C = ctx
            new._SAVE_DEBOUNCE_SEC = 0.05
            state["accounts"]["main"]["sync_map"]["2"] = ["in", 555, 201]
            new._save_state_soon()  # 看到旧任务还在,直接返回
            self.assertEqual(saves, [])
            await asyncio.sleep(0.2)
            self.assertEqual(len(saves), 1)  # 旧任务照常触发,只落盘一次
            self.assertEqual(
                saves[0], {"1": ["in", 555, 200], "2": ["in", 555, 201]})
            self.assertIsNone(ctx._save_flush_task)

        asyncio.run(run())


class FakeClient:
    """serve 测试用假客户端:run_until_disconnected 等 disconnect 信号。"""

    def __init__(self, fail_run=False, fail_disconnect_on=()):
        self._gone = asyncio.Event()
        self.disconnect_calls = 0
        self.fail_run = fail_run
        self.fail_disconnect_on = set(fail_disconnect_on)

    async def run_until_disconnected(self):
        if self.fail_run:
            raise RuntimeError("run boom")
        await self._gone.wait()

    async def disconnect(self):
        self.disconnect_calls += 1
        if self.disconnect_calls in self.fail_disconnect_on:
            raise RuntimeError("disconnect boom")
        self._gone.set()


class TestFlushPendingSaveUnit(unittest.TestCase):
    def test_no_pending_task_still_saves(self):
        calls = []
        ctx = types.SimpleNamespace()
        ok = relay_state.flush_pending_save(
            ctx, lambda p, d: calls.append(p), "/tmp/x", {}, lambda *a: None)
        self.assertTrue(ok)
        self.assertEqual(calls, ["/tmp/x"])

    def test_pending_task_cancelled_and_saved(self):
        async def run():
            calls = []
            ctx = types.SimpleNamespace()

            async def never():
                await asyncio.sleep(60)

            ctx._save_flush_task = asyncio.create_task(never())
            ok = relay_state.flush_pending_save(
                ctx, lambda p, d: calls.append(p), "/tmp/x", {}, lambda *a: None)
            self.assertTrue(ok)
            self.assertEqual(calls, ["/tmp/x"])
            self.assertIsNone(ctx._save_flush_task)
            await asyncio.sleep(0)  # 让取消落地
            self.assertTrue(ctx._save_flush_task is None)

        asyncio.run(run())

    def test_save_failure_returns_false_and_logs(self):
        logs = []

        def boom(p, d):
            raise OSError("disk full")

        ok = relay_state.flush_pending_save(
            types.SimpleNamespace(), boom, "/tmp/x", {},
            lambda *a: logs.append(a))
        self.assertFalse(ok)
        self.assertTrue(logs)

    def test_ctx_none_still_saves(self):
        calls = []
        ok = relay_state.flush_pending_save(
            None, lambda p, d: calls.append(p), "/tmp/x", {}, lambda *a: None)
        self.assertTrue(ok)
        self.assertEqual(calls, ["/tmp/x"])


class TestServeShutdown(_LogicCtxMixin, unittest.TestCase):
    def _flush_fn(self):
        return lambda: relay_state.flush_pending_save(
            self.ctx, self.ctx.save_json, self.ctx.STATE_PATH,
            self.ctx.state, self.ctx.log)

    def _schedule_pending(self):
        logic._SAVE_DEBOUNCE_SEC = 30  # 不自己触发,只能靠停机落盘刷
        logic._remember_sync_pair(100, 555, 200, "in", self.acct)

    def test_sigterm_flushes_and_returns(self):
        async def run():
            self._schedule_pending()
            self.assertEqual(self.saves, [])
            c1, c2 = FakeClient(), FakeClient()
            task = asyncio.create_task(
                relay_state.serve_until_disconnected(
                    [c1, c2], self._flush_fn(), lambda *a: None))
            await asyncio.sleep(0.05)  # 等信号处理装好
            signal.raise_signal(signal.SIGTERM)
            await asyncio.wait_for(task, timeout=5)
            self.assertEqual(len(self.saves), 1)
            self.assertIn("100", self.saves[0]["accounts"]["main"]["sync_map"])
            self.assertIsNone(self.ctx._save_flush_task)
            self.assertGreaterEqual(c1.disconnect_calls, 1)
            self.assertGreaterEqual(c2.disconnect_calls, 1)

        asyncio.run(run())

    def test_cancel_flushes(self):
        async def run():
            self._schedule_pending()
            c1 = FakeClient()
            task = asyncio.create_task(
                relay_state.serve_until_disconnected(
                    [c1], self._flush_fn(), lambda *a: None))
            await asyncio.sleep(0.05)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(len(self.saves), 1)
            self.assertIn("100", self.saves[0]["accounts"]["main"]["sync_map"])

        asyncio.run(run())

    def test_gather_exception_flushes(self):
        async def run():
            self._schedule_pending()
            bad, good = FakeClient(fail_run=True), FakeClient()
            with self.assertRaises(RuntimeError):
                await relay_state.serve_until_disconnected(
                    [bad, good], self._flush_fn(), lambda *a: None)
            self.assertEqual(len(self.saves), 1)
            self.assertIn("100", self.saves[0]["accounts"]["main"]["sync_map"])
            self.assertGreaterEqual(good.disconnect_calls, 1)

        asyncio.run(run())

    def test_disconnect_error_in_finally_does_not_mask_flush(self):
        async def run():
            self._schedule_pending()
            # 第 1 次 disconnect(信号路径)成功,第 2 次(finally 清理)抛错
            c1 = FakeClient(fail_disconnect_on={2})
            task = asyncio.create_task(
                relay_state.serve_until_disconnected(
                    [c1], self._flush_fn(), lambda *a: None))
            await asyncio.sleep(0.05)
            signal.raise_signal(signal.SIGTERM)
            await asyncio.wait_for(task, timeout=5)  # 不应抛错
            self.assertEqual(len(self.saves), 1)
            self.assertIn("100", self.saves[0]["accounts"]["main"]["sync_map"])
            self.assertEqual(c1.disconnect_calls, 2)

        asyncio.run(run())

    def test_normal_completion_flushes(self):
        async def run():
            self._schedule_pending()
            c1 = FakeClient()
            task = asyncio.create_task(
                relay_state.serve_until_disconnected(
                    [c1], self._flush_fn(), lambda *a: None))
            await asyncio.sleep(0.05)
            await c1.disconnect()  # 客户端自己断开,gather 正常返回
            await asyncio.wait_for(task, timeout=5)
            self.assertEqual(len(self.saves), 1)
            self.assertIn("100", self.saves[0]["accounts"]["main"]["sync_map"])

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
