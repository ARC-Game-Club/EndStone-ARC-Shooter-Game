# -*- coding: utf-8 -*-
"""假人插件 ↔ 枪战插件的两处事件接线。

背景（2026-11-01 假人插件 v3.10.0 重构后）：

假人插件把"自动进对局"从**轮询心跳**改成了**事件驱动**——30 秒定时
quick 被移除，只剩两个入口：

  1. **上线事件**（假人自己上线时 quick 一次）——已有；
  2. **大厅创建事件**（`api_shooter_lobby_created`）——上游明说
     "本仓库没有枪战插件源码，无法替其接线"。

少了第 2 个，新建的大厅就再也不会有假人补位——尤其是**假人自己建的
那间房**：枪战插件原来的 `_maybe_fill_with_bots` 只在**真人**触发时
补位（假人触发会被跳过以防循环），所以假人建房 → 没人进来 → 房间
永远只有它自己。

另外，枪战模式下假人**不主动说话**（需求文档 §1），只在被点名或收到
**结算类**事件时开口。这条事件同样得由枪战插件发：
`api_environment_event(name, text, settlement=True)`。

⚠️ settlement 开关是这里最容易踩的坑：假人侧把非结算类事件在枪战
模式下**一律拒收**（`mode == "gun_game" and not settlement` 直接
return False）。漏传 True，赛后就一声不吭，而且**不报错**——只能靠
读代码发现。所以下面专门有一条测试钉住这个参数。

测试不需要真服务器：用 `object.__new__` 造插件，只挂上被测方法依赖的字段。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))
import _endstone_stub_shooter as _endstone_stub

_endstone_stub.add_src_to_path()

from endstone_arc_shooter_game.arc_shooter_game_plugin import (  # noqa: E402
    ARCShooterGamePlugin,
)


class _Logger:
    def __init__(self):
        self.lines = []

    def info(self, msg, *a, **kw):
        self.lines.append(str(msg))

    def warning(self, msg, *a, **kw):
        self.lines.append(str(msg))

    def error(self, msg, *a, **kw):
        self.lines.append(str(msg))

    def debug(self, msg, *a, **kw):
        self.lines.append(str(msg))

    def text(self) -> str:
        return "\n".join(self.lines)


class _Player:
    def __init__(self, name, xuid="", team="a"):
        self.name = name
        self.xuid = xuid
        self.kills = 0  # 个人死斗结算文案要读
        # 结算文案按**收件人视角**写"我们/对面"，得知道这人属哪队
        self.team = team


class _FakeAfp:
    """假人插件的替身：记录两个接口被怎么调的。"""

    def __init__(self, with_lobby_hook=True, with_event_hook=True,
                 event_accepts_settlement=True):
        self.lobby_calls = []
        self.event_calls = []
        self._with_lobby = with_lobby_hook
        self._with_event = with_event_hook
        self._event_accepts_settlement = event_accepts_settlement

    def api_shooter_lobby_created(self, lobby_id, event_id=""):
        if not self._with_lobby:
            raise AttributeError("no such api")
        self.lobby_calls.append((lobby_id, event_id))
        return {"ok": True, "filled": []}

    def api_environment_event(self, name, text, settlement=False):
        if not self._with_event:
            raise AttributeError("no such api")
        if not self._event_accepts_settlement and settlement:
            raise TypeError("api_environment_event() takes 2 positional "
                            "arguments but 3 were given")
        self.event_calls.append((name, text, settlement))
        return {"ok": True}


class _PluginManager:
    def __init__(self, afp):
        self._afp = afp

    def get_plugin(self, name):
        return self._afp if name == "arc_fake_player" else None


class _Server:
    def __init__(self, afp, names=()):
        self.plugin_manager = _PluginManager(afp)
        # 假人判据是 xuid 为空（见 _is_bot_player）。这里给一份在线名单，
        # 让"这局谁负责开口"能真的认出假人来。
        self.online_players = [_Player(n) for n in names]


class _FakeConfigStore:
    """只提供被测方法要读的那一个设置：赛后发言频率（每 N 局放一人）。"""

    def __init__(self, every=1):
        self._every = every

    def settlement_talk_every_matches(self):
        return self._every


class _FakeLobby:
    """够用的大厅替身：只提供被测方法用到的那几个成员。"""

    def __init__(self, lobby_id="L1", names=("bot1", "bot2"), winner=None,
                 mode="tdm", teams=None):
        self.lobby_id = lobby_id
        self._names = list(names)
        self._winner = winner
        self._mode = mode
        # 每人所属队伍（默认全在 A 队）。结算文案按视角写"我们/对面"，
        # 这里要能把 A 队和 B 队的人区分出来。
        self._teams = dict(teams or {})

    @property
    def active_mode(self):
        # 2026-11-14 起 _notify_match_settlement 按模式分支文案
        return self._mode

    def team_name(self, team_id):
        return "红队" if team_id == "a" else "蓝队"

    def result_rows(self):
        # 缓存同一批对象：真实 Lobby 的 result_rows 每次返回同一批
        # PlayerState，调用方设置的 kills 在下次读取时仍可见
        if getattr(self, "_rows", None) is None:
            self._rows = [_Player(n, team=self._teams.get(n, "a"))
                          for n in self._names]
        return list(self._rows)


def _make_plugin(afp=None, every=1, names=()):
    """只挂被测方法要用的字段（跳过 __init__ 的文件存储）。"""
    plug = object.__new__(ARCShooterGamePlugin)
    plug.logger = _Logger()
    plug._lobby_event_seq = 0
    plug.server = _Server(afp, names) if afp is not None else _Server(None, names)
    # 赛后发言配额：默认每局都放（every=1），配额行为另有专门的测试类。
    plug.config_store = _FakeConfigStore(every)
    plug._settlement_match_seq = 0
    return plug


class LobbyCreatedHookTests(unittest.TestCase):
    def test_calls_hook_with_lobby_id_and_event_id(self):
        afp = _FakeAfp()
        plug = _make_plugin(afp)
        plug._notify_lobby_created(_FakeLobby(lobby_id="L42"))
        self.assertEqual(len(afp.lobby_calls), 1)
        lobby_id, event_id = afp.lobby_calls[0]
        self.assertEqual(lobby_id, "L42")
        self.assertTrue(event_id, "event_id 不能为空——假人插件靠它去重")

    def test_event_id_is_unique_per_creation(self):
        """大厅 ID 会重用，所以 event_id 必须每次不同。

        假人插件靠 event_id 去重（`_lobby_events_seen`）：两次建房
        撞成同一个 key，第二次就不会再补位——房间又空了。
        """
        afp = _FakeAfp()
        plug = _make_plugin(afp)
        plug._notify_lobby_created(_FakeLobby(lobby_id="SAME"))
        plug._notify_lobby_created(_FakeLobby(lobby_id="SAME"))
        self.assertEqual(len(afp.lobby_calls), 2)
        self.assertNotEqual(afp.lobby_calls[0][1], afp.lobby_calls[1][1])

    def test_missing_hook_is_silent(self):
        """旧版假人插件没这个接口 → 安静跳过，不能把建房搞崩。"""
        afp = _FakeAfp(with_lobby_hook=False)
        plug = _make_plugin(afp)
        plug._notify_lobby_created(_FakeLobby())      # 不抛异常即通过
        self.assertEqual(afp.lobby_calls, [])

    def test_no_fake_player_plugin_is_silent(self):
        plug = _make_plugin(None)
        plug._notify_lobby_created(_FakeLobby())      # 不抛异常即通过


class MatchSettlementHookTests(unittest.TestCase):
    def test_settlement_flag_must_be_true(self):
        """⚠️ 回归护栏：settlement 必须传 True。

        假人侧 `Agent.environment_event` 在枪战模式下把非结算事件
        直接拒收（`mode == "gun_game" and not settlement`），漏传就
        赛后再也不开口，而且**不报错**。
        """
        afp = _FakeAfp()
        plug = _make_plugin(afp)
        plug._notify_match_settlement(_FakeLobby(), None, 5, 3)
        self.assertTrue(afp.event_calls, "结算事件根本没发出去")
        for name, text, settlement in afp.event_calls:
            self.assertTrue(settlement, f"{name} 的结算事件没带 settlement=True")
            self.assertIn("比赛结束", text)

    def test_only_one_participant_gets_the_event(self):
        """⚠️ 回归护栏：一局只放**一个人**开口。

        服主 2026-12-03："基本上每 5 盘有一个人说一次话就可以了"。
        以前是每个参与者都收到结算事件，于是一局打完常常两三个人同时
        开口（2026-12-03 枪战服实测 149 局、50 条发言、32 个发言簇）。
        """
        afp = _FakeAfp()
        plug = _make_plugin(afp)
        plug._notify_match_settlement(_FakeLobby(names=("bot1", "bot2")), None, 1, 2)
        self.assertEqual(len(afp.event_calls), 1,
                         "一局只能有一个人开口，不能整屋一起说")
        self.assertIn(afp.event_calls[0][0], ("bot1", "bot2"))

    def test_result_text_mentions_winner(self):
        afp = _FakeAfp()
        plug = _make_plugin(afp)
        plug._notify_match_settlement(_FakeLobby(names=("bot1",)), "a", 10, 4)
        text = afp.event_calls[0][1]
        self.assertIn("10", text)
        self.assertIn("4", text)
        self.assertIn("我们赢了", text)

    def test_settlement_text_never_says_team_names(self):
        """⚠️ 回归护栏：结算文案不许出现"红队/蓝队"。

        服主 2026-11-18：打完在公屏喊"红队"一眼假——真人只会说
        "对面也太菜了""我们还是牛啊""ez"。假人照抄系统文案就会露馅。
        队名还会随地图配置变（红队/蓝队/玩家…），照抄更不自然。
        """
        afp = _FakeAfp()
        plug = _make_plugin(afp)
        plug._notify_match_settlement(
            _FakeLobby(names=("bot1", "bot2"),
                       teams={"bot1": "a", "bot2": "b"}),
            "a", 10, 4)
        for _name, text, _settlement in afp.event_calls:
            self.assertNotIn("红队", text)
            self.assertNotIn("蓝队", text)

    def test_settlement_text_is_per_player_perspective(self):
        """同一局的 A 队和 B 队拿到的文案不同，且自己的分数在前。

        注意：现在一局只通知**一个人**，所以文案按视角分别验证
        （直接问 _settlement_text），不再依赖"两个人都收到事件"。
        """
        afp = _FakeAfp()
        plug = _make_plugin(afp)
        lobby = _FakeLobby(names=("bot1", "bot2"),
                           teams={"bot1": "a", "bot2": "b"})
        rows = lobby.result_rows()
        texts = {row.name: plug._settlement_text(lobby, row, "a", 10, 4)
                 for row in rows}
        self.assertIn("我们赢了", texts["bot1"])          # A 队赢了
        self.assertIn("对面赢了", texts["bot2"])          # B 队输了
        self.assertIn("我们 10 比 4 对面", texts["bot1"])
        self.assertIn("我们 4 比 10 对面", texts["bot2"])  # 自己的分在前

    def test_draw_result_text(self):
        afp = _FakeAfp()
        plug = _make_plugin(afp)
        plug._notify_match_settlement(_FakeLobby(names=("bot1",)), None, 7, 7)
        self.assertIn("打平", afp.event_calls[0][1])

    def test_old_signature_falls_back_to_two_args(self):
        """旧版假人插件的 api_environment_event 只认两个参数。"""
        afp = _FakeAfp(event_accepts_settlement=False)
        plug = _make_plugin(afp)
        plug._notify_match_settlement(_FakeLobby(names=("bot1",)), None, 1, 1)
        self.assertEqual(len(afp.event_calls), 1)
        self.assertEqual(afp.event_calls[0][0], "bot1")

    def test_missing_hook_is_silent(self):
        afp = _FakeAfp(with_event_hook=False)
        plug = _make_plugin(afp)
        plug._notify_match_settlement(_FakeLobby(), None, 1, 1)
        self.assertEqual(afp.event_calls, [])

    def test_ffa_winner_text_mentions_player_name(self):
        """个人死斗：winner 是玩家名，播报"xx 以 N 杀获胜"。"""
        afp = _FakeAfp()
        plug = _make_plugin(afp)
        lobby = _FakeLobby(names=("bot1", "bot2"), mode="ffa")
        rows = lobby.result_rows()
        rows[0].kills = 12
        plug._notify_match_settlement(lobby, "bot1", 12, 0)
        self.assertEqual(len(afp.event_calls), 1, "一局只放一个人开口")
        for _name, text, settlement in afp.event_calls:
            self.assertTrue(settlement)
            self.assertIn("bot1", text)
            self.assertIn("12", text)
            self.assertIn("个人死斗", text)


class SettlementQuotaTests(unittest.TestCase):
    """赛后发言的降频配额（服主 2026-12-03）。

    "基本上每 5 盘有一个人说一次话就可以了"——拆成两条硬规则：

    1. **每 N 局才放一次**：SETTLEMENT_TALK_EVERY_MATCHES，默认 5。
       配额必须按对局算，只有枪战插件知道第几局打完了。
    2. **一局只放一个人**：以前每个参与者都收到事件，一局打完常常
       两三个人同时开口。
    """

    def test_only_every_nth_match_gets_a_speaker(self):
        afp = _FakeAfp()
        plug = _make_plugin(afp, every=5)
        for i in range(5):
            plug._notify_match_settlement(
                _FakeLobby(names=("bot1", "bot2")), None, 1, 2)
            if i < 4:
                self.assertEqual(len(afp.event_calls), 0,
                                 f"第 {i + 1} 局不该有人开口（配额是每 5 局一次）")
        self.assertEqual(len(afp.event_calls), 1,
                         "第 5 局该放一个人开口")

    def test_quota_counter_keeps_going_across_matches(self):
        """配额是按对局连续数的，不是"每 5 次调用"这种滑窗。"""
        afp = _FakeAfp()
        plug = _make_plugin(afp, every=5)
        for _ in range(9):
            plug._notify_match_settlement(_FakeLobby(names=("bot1",)), None, 1, 1)
        self.assertEqual(len(afp.event_calls), 1,
                         "9 局只该在第 5 局放一次")
        plug._notify_match_settlement(_FakeLobby(names=("bot1",)), None, 1, 1)
        self.assertEqual(len(afp.event_calls), 2,
                         "第 10 局该再放一次")

    def test_zero_disables_settlement_talk(self):
        afp = _FakeAfp()
        plug = _make_plugin(afp, every=0)
        for _ in range(10):
            plug._notify_match_settlement(
                _FakeLobby(names=("bot1", "bot2")), None, 1, 2)
        self.assertEqual(afp.event_calls, [], "0 = 赛后发言整个关掉")

    def test_speaker_is_a_bot_not_a_human(self):
        """开口的必须是假人——真人不归假人插件管，事件发过去也没人接。"""
        afp = _FakeAfp()
        plug = _make_plugin(afp, every=1)
        plug.server.online_players = [_Player("bot1"),
                                      _Player("human1", xuid="2535")]
        plug._notify_match_settlement(
            _FakeLobby(names=("bot1", "human1")), None, 1, 2)
        self.assertEqual(len(afp.event_calls), 1)
        self.assertEqual(afp.event_calls[0][0], "bot1",
                         "不能让真人当发言人")

    def test_falls_back_to_a_participant_when_bots_are_unrecognizable(self):
        """判不出假人时退化成"参与者里随机一个"。

        真人接了这个事件也没用——假人插件那边找不到对应 agent，直接返回
        ok=False，不会有任何人开口。这么退是为了"假人名单查不出来"时
        也不至于彻底哑掉（随机挑中的那半个概率是假人）。
        """
        afp = _FakeAfp()
        plug = _make_plugin(afp, every=1)
        plug.server.online_players = [_Player("human1", xuid="2535")]
        plug._notify_match_settlement(
            _FakeLobby(names=("human1",)), None, 1, 2)
        self.assertEqual(len(afp.event_calls), 1)


class HookWiringTests(unittest.TestCase):
    """确认两个钩子真的挂在了正确的位置（源码级护栏）。"""

    def setUp(self):
        src = (Path(__file__).resolve().parent.parent
               / "src" / "endstone_arc_shooter_game" / "arc_shooter_game_plugin.py")
        self.text = src.read_text(encoding="utf-8")

    def test_create_lobby_notifies(self):
        """建房必须通知——尤其是假人自己建的那间房。"""
        create_body = self.text.split("def _create_lobby", 1)[1].split(
            "def _join_lobby", 1)[0]
        self.assertIn("self._notify_lobby_created(lobby)", create_body)

    def test_end_match_notifies(self):
        end_body = self.text.split("def _end_match", 1)[1].split(
            "def _send_match_result_toast", 1)[0]
        self.assertIn("self._notify_match_settlement(", end_body)


if __name__ == "__main__":
    unittest.main(verbosity=2)
