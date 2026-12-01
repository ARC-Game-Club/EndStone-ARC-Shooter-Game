# -*- coding: utf-8 -*-
"""死斗出生点池改按「团队死斗复活点所在的强连通域」采样（2026-12-01）。

背景：服主报"炼狱小镇个人死斗我都复活到地下去了"，并给出修复口径——
"你应该看我那个团队死斗的复活点作为他的出生点连通域选择参考"。

离线核算（导航规则 max_up=1 / max_down=10，47467 节点）：

    团队死斗的 6 个复活点  →  全部落在 scc#4（8582 节点，城镇本体）
    "最大强连通域"        →  scc#1（16735 节点，巨大的白色羊毛底板）

    旧口径（采最大域）→ 64 个出生点 100% 踩在羊毛底板上（59 白 + 5 红）
    新口径（采锚点域）→ 320 个随机采样点，羊毛底板 0 个

所以这里用一张"两块互不连通的地"把行为钉死：
  · 不给锚点 → 采最大的那块（老行为，保留兼容）；
  · 给锚点   → 采锚点所在的那块，哪怕它更小；
  · 锚点吸不上 → 自动退回老行为，不会采不出点。
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import _endstone_stub_shooter as stub  # noqa: E402
stub.add_src_to_path()

from endstone_arc_shooter_game.nav.blocks_v1 import write_map  # noqa: E402
from endstone_arc_shooter_game.nav.navmap import NavService  # noqa: E402
from endstone_arc_shooter_game.nav.spawns import (  # noqa: E402
    MODE_ANCHOR,
    MODE_SCC,
    compute_ffa_spawn_pool_ex,
    pick_anchor_scc,
    snap_to_node,
)

#: 两块地：A 区 12×12（大，"底板"），B 区 8×8（小，"城镇"）
A_X0, A_X1 = 0, 11
B_X0, B_X1 = 40, 47
GROUND_Y = 63
FOOT_Y = 64.0


class _Log:
    def warning(self, msg):
        pass

    info = warning
    error = warning


def build_two_areas(path: Path) -> None:
    columns = []
    for x in range(A_X0, A_X1 + 1):
        for z in range(A_X0, A_X1 + 1):
            columns.append((x, z, [{"y": GROUND_Y, "name": "minecraft:white_wool"}]))
    for x in range(B_X0, B_X1 + 1):
        for z in range(B_X0, B_X1 + 1):
            columns.append((x, z, [{"y": GROUND_Y, "name": "minecraft:polished_andesite"}]))
    write_map(path, map_id="twoarea", display_name="两块地",
              bounds=[0, 60, 60, 80, 0, 60], step=1,
              columns=columns, total_columns=len(columns), unloaded_columns=0)


class AnchorDomainTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        maps_dir = self.data_dir / "nav" / "maps"
        maps_dir.mkdir(parents=True)
        build_two_areas(maps_dir / "twoarea.json")
        self.svc = NavService(self.data_dir, _Log())
        self.nav = self.svc.bake("twoarea")
        self.bounds = (0, 60, 60, 80, 0, 60)
        #: B 区中间的一个点当"团队死斗复活点"
        self.anchor = (B_X0 + 4 + 0.5, FOOT_Y, B_X0 + 4 + 0.5)

    def tearDown(self):
        self._tmp.cleanup()

    # ------------------------------------------------------------- 基础事实
    def test_two_areas_are_separate_strong_components(self):
        """两块地互不连通 → 两个强连通域，B 区更小。"""
        self.assertGreaterEqual(self.nav.scc_count, 2)
        node = snap_to_node(self.nav, self.anchor)
        self.assertIsNotNone(node)
        self.assertEqual(self.nav.nodes[node][0], B_X0 + 4)
        a_nodes = [i for i, (x, _y, z) in enumerate(self.nav.nodes)
                   if A_X0 <= x <= A_X1 and A_X0 <= z <= A_X1]
        b_nodes = [i for i, (x, _y, z) in enumerate(self.nav.nodes)
                   if B_X0 <= x <= B_X1 and B_X0 <= z <= B_X1]
        self.assertEqual(len(a_nodes), 12 * 12)
        self.assertEqual(len(b_nodes), 8 * 8)
        # 两个区的 scc 编号必须不同
        self.assertNotEqual(self.nav.scc[a_nodes[0]], self.nav.scc[b_nodes[0]])

    # ------------------------------------------------------------- 采样口径
    def test_without_anchor_uses_largest_component(self):
        """不给锚点 → 采最大强连通域（A 区，老行为不变）。"""
        pool, mode = compute_ffa_spawn_pool_ex(
            self.nav, self.bounds, min_spacing=3.0, max_points=32, seed=7)
        self.assertEqual(mode, MODE_SCC)
        self.assertTrue(pool)
        for sp in pool:
            self.assertGreaterEqual(sp["x"], A_X0)
            self.assertLessEqual(sp["x"], A_X1 + 1)
            self.assertGreaterEqual(sp["z"], A_X0)
            self.assertLessEqual(sp["z"], A_X1 + 1)

    def test_with_anchor_samples_the_anchor_component(self):
        """给锚点 → 采锚点所在的那片（B 区），哪怕它更小。"""
        pool, mode = compute_ffa_spawn_pool_ex(
            self.nav, self.bounds, min_spacing=3.0, max_points=16, seed=7,
            anchors=[self.anchor])
        self.assertTrue(mode.startswith(MODE_ANCHOR))
        self.assertTrue(pool)
        for sp in pool:
            self.assertGreaterEqual(sp["x"], B_X0)
            self.assertLessEqual(sp["x"], B_X1 + 1)
            self.assertGreaterEqual(sp["z"], B_X0)
            self.assertLessEqual(sp["z"], B_X1 + 1)

    def test_pick_anchor_scc_reports_domain(self):
        """锚点选域要能说出选了哪片、命中几个。"""
        sid, detail = pick_anchor_scc(self.nav, [self.anchor])
        self.assertIsNotNone(sid)
        self.assertEqual(detail["anchors"], 1)
        self.assertEqual(detail["hits"], 1)
        self.assertEqual(detail["scc"], sid)
        self.assertEqual(detail["scc_nodes"], 8 * 8)

    def test_anchor_outside_map_falls_back(self):
        """锚点吸附不上 → 退回最大域，不采不出点。"""
        pool, mode = compute_ffa_spawn_pool_ex(
            self.nav, self.bounds, min_spacing=3.0, max_points=8, seed=7,
            anchors=[(9999.5, 64.0, 9999.5)])
        self.assertEqual(mode, MODE_SCC)
        self.assertTrue(pool)

    def test_empty_anchor_list_keeps_old_behaviour(self):
        """空锚点列表 = 老行为。"""
        pool, mode = compute_ffa_spawn_pool_ex(
            self.nav, self.bounds, min_spacing=3.0, max_points=8, seed=7,
            anchors=[])
        self.assertEqual(mode, MODE_SCC)
        self.assertTrue(pool)


if __name__ == "__main__":
    unittest.main()
