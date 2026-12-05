#!/usr/bin/env python3
"""性能优化的等价/行为测试(2026-12-05):纯逻辑,不连 Telegram。

覆盖:
- ad_score>=3 与 is_spam 判定等价(on_user_incoming 去掉重复 is_spam 调用的依据)
- _tier_score 9 分提前退出与旧 min(score,9) 等价
- _cap 逐个 pop 最老与旧 list 切片语义一致
- state 防抖保存:多次映射更新合并成一次落盘;关键保存仍立即执行
- check_missed.load_done 增量读:追加行能读到、未变时走缓存、截断后重读

跑法: python -m unittest test_perf -v   (需要 telethon 环境)
"""

import asyncio
import os
import sys
import tempfile
import types
import unittest

BASE = os.path.dirname(os.path.abspath(__file__))
if not os.path.exists(os.path.join(BASE, "relay_logic.py")):
    BASE = os.path.dirname(BASE)  # 仓库布局:测试在 tests/ 下,源码在上一级
sys.path.insert(0, os.path.join(BASE, "hot"))
sys.path.insert(0, BASE)

import spam_filter
import relay_logic as logic
import check_missed


CORPUS = [
    "", " ", "你好", "好的明天见", "Thanks, that works for me.",
    "not get", "separate thing", "eth", "ETH", "tg", "TG", "my tg is @abcde",
    "ethereum is great", "btc", "trx", "转u", "转 U",
    "加微信", "加 v 信", "vx: abc123", "色情", "约炮", "赌博",
    "六合彩开奖", "casino", "兼职刷单", "体验金可提现", "日入过万",
    "裸贷套现", "买号卖号", "自动私信号无法回复", "拦截触发",
    "投资理财", "带单跟单", "币圈合约", "返佣", "进群", "出售批发",
    "免费领", "提现返水", "停用封号", "自助处理", "德州邀请函",
    "资源++", "有资源 需要+", "飞机号", "群发器", "红包", "关注",
    "promotion", "promotional", "earn money", "airdrop", "buy now",
    "t.me/abc", "t.me/+abc123", "t.me/+a1 t.me/+b2", "@someuser123",
    "联系客服", "click here", "dd", "滴滴", "加v",
    "出售USDT大量现货批发", "服务器高防cdn咨询", "红\u2060包", "赌 博",
    "正常消息里提到投资两个字", "这个群不错", "免费领取的样品到了吗",
    "新人体验金可提现!加微信领取,日入过万不是梦",
    "币圈合约带单,稳赚不赔,进群跟单,返佣高",
    "你好,请问这个还在吗?", "哈哈哈哈这个视频笑死我了,你看了吗",
    "0.01TRX转U", "资源++ 有需要吗?", "买号到行家,出海账号交易",
    # 高分文本:触发 9 分提前退出
    "赌博博彩赌场赌球六合彩开奖下注投注兼职刷单体验金彩金",
    "色情裸聊约炮援交包养赌博博彩兼职刷单日入躺赚裸贷套现",
]


class TestSpamEquivalence(unittest.TestCase):
    def test_ad_score_ge3_iff_is_spam(self):
        for t in CORPUS:
            score, _ = spam_filter.ad_score(t)
            self.assertEqual(
                score >= 3, spam_filter.is_spam(t),
                f"判定不一致: {t!r} ad_score={score} is_spam={spam_filter.is_spam(t)}")

    def test_tier_score_capped_at_9(self):
        # 旧实现 min(score, 9);提前退出后仍须返回 9 且不多不少
        for t in CORPUS:
            s = spam_filter._tier_score(spam_filter.normalize(t))
            self.assertLessEqual(s, 9, t)
        heavy = spam_filter.normalize("赌博博彩赌场赌球六合彩开奖下注投注兼职刷单体验金彩金色情裸聊")
        self.assertEqual(spam_filter._tier_score(heavy), 9)

    def test_known_scores(self):
        # 与优化前快照一致的几个定点值
        self.assertEqual(spam_filter.ad_score("你好")[0], 0)
        self.assertTrue(spam_filter.is_spam("加微信"))
        self.assertFalse(spam_filter.is_spam("not get"))
        self.assertFalse(spam_filter.is_spam("separate thing"))
        # 整条消息只有一个 t.me/+ 链接 -> 单关键词规则命中(2026-11-19 Juaco)
        self.assertTrue(spam_filter.is_spam("t.me/+a1"))
        # 既有怪癖:normalize 去空格后两个链接拼成一条,只数到 1 个,不命中;
        # 三个链接能数到 2 个,命中。优化前后快照一致,不改口径。
        self.assertFalse(spam_filter.is_spam("t.me/+a1 t.me/+b2"))
        self.assertTrue(spam_filter.is_spam("t.me/+a1 t.me/+b2 t.me/+c3"))


class TestCap(unittest.TestCase):
    def test_evicts_oldest(self):
        d = {str(i): i for i in range(5)}
        logic._cap(d, limit=3)
        self.assertEqual(list(d), ["2", "3", "4"])

    def test_under_limit_untouched(self):
        d = {"1": 1, "2": 2}
        logic._cap(d, limit=3)
        self.assertEqual(d, {"1": 1, "2": 2})


def _fake_acct():
    return types.SimpleNamespace(
        tag="main", label="", sync_map={}, sync_rev={}, sync_index={},
        mirror_sync_map={}, mirror_sync_rev={}, mirror_sync_index={},
        topics={}, titles={}, fwd_map={}, sent_map={},
        mirror_topics={}, mirror_titles={}, mirror_fwd_map={},
        mirror_sent_map={}, verified_topics=set(), mirror_verified_topics=set(),
    )


class TestDebouncedSave(unittest.TestCase):
    def setUp(self):
        self.saves = []
        self.acct = _fake_acct()
        self.ctx = types.SimpleNamespace(
            accounts={"main": self.acct}, main_acct=self.acct,
            state={"accounts": {"main": {}}}, STATE_PATH="/tmp/x.json",
            save_json=lambda p, d: self.saves.append(p),
            log=lambda *a: None, GROUP_ID=-1001,
        )
        logic.C = self.ctx
        self._old_delay = logic._SAVE_DEBOUNCE_SEC
        logic._SAVE_DEBOUNCE_SEC = 0.05

    def tearDown(self):
        logic._SAVE_DEBOUNCE_SEC = self._old_delay

    def test_remember_coalesces_saves(self):
        async def run():
            for i in range(5):
                logic._remember_sync_pair(100 + i, 555, 200 + i, "in", self.acct)
            # 防抖窗口内不应已落盘
            self.assertEqual(self.saves, [])
            await asyncio.sleep(0.15)
            # 5 次更新合并成 1 次落盘
            self.assertEqual(len(self.saves), 1)
            self.assertEqual(len(self.acct.sync_map), 5)
        asyncio.run(run())

    def test_forget_schedules_save(self):
        async def run():
            logic._remember_sync_pair(100, 555, 200, "in", self.acct)
            await asyncio.sleep(0.15)
            self.assertEqual(len(self.saves), 1)
            logic._forget_sync_pair(topic_msg_id=100, acct=self.acct)
            await asyncio.sleep(0.15)
            self.assertEqual(len(self.saves), 2)
            self.assertEqual(self.acct.sync_map, {})
        asyncio.run(run())


class TestLoadDoneIncremental(unittest.TestCase):
    def setUp(self):
        check_missed._done_cache.clear()
        fd, self.path = tempfile.mkstemp(suffix=".log")
        os.close(fd)

    def tearDown(self):
        os.unlink(self.path)

    def _append(self, text):
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(text)

    def test_incremental_reads(self):
        self._append("[2026-12-05 10:00:00] 转发私聊 user=111 -> topic=5 msg=1001\n")
        done = check_missed.load_done(self.path)
        self.assertEqual(done, {("main", 111, 1001)})
        # 未变时走缓存,返回同一集合内容
        self.assertEqual(check_missed.load_done(self.path), done)
        # 追加后只读尾巴,新条目出现,非主账号后缀带上
        self._append("[2026-12-05 10:01:00] 垃圾私聊 user=222 -> spam topic=9 msg=2002 acct=alt\n")
        done2 = check_missed.load_done(self.path)
        self.assertEqual(done2, {("main", 111, 1001), ("alt", 222, 2002)})

    def test_partial_line_not_consumed(self):
        self._append("[2026-12-05 10:00:00] 转发私聊 user=111 -> topic=5 msg=1001")  # 无换行
        self.assertEqual(check_missed.load_done(self.path), set())
        self._append("\n")
        self.assertEqual(check_missed.load_done(self.path), {("main", 111, 1001)})

    def test_truncated_file_rereads(self):
        self._append("[2026-12-05 10:00:00] 转发私聊 user=111 -> topic=5 msg=1001\n"
                     "[2026-12-05 10:00:01] 转发私聊 user=112 -> topic=5 msg=1002\n")
        self.assertEqual(len(check_missed.load_done(self.path)), 2)
        # 文件被清空重建(变小)后从头重读,不吃旧缓存
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("[2026-12-05 11:00:00] 补转发漏掉的私聊 user=333 -> topic=7 msg=3003\n")
        self.assertEqual(check_missed.load_done(self.path), {("main", 333, 3003)})


if __name__ == "__main__":
    unittest.main()
