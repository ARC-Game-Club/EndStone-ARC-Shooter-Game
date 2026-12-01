# -*- coding: utf-8 -*-
"""离线算个人死斗（ffa）出生点池 → 写进插件配置。运行时**不再自动生成**。

服主 2026-12-01 的口径（逐条落地）：

1. **出生点不自动生成** —— 由本脚本算好后**写进配置**（shooter.db 的
   map_spawns，外加一份可读的 JSON 快照），运行时游戏自己从池里挑
   （个人死斗仍按"半径内没有敌人"的梯度随机选）。
2. **连通域一律按双向可达算**（互相能走到）。导航图的边是**有向**的
   （A→B = 从 A 能落到 B；跳不上就回不来），所以必须用**强连通分量**
   （Tarjan）；并查集的弱连通会把"只能往下跳、爬不回去"的地方并成
   一整片，选出来的点就可能落在回不去的地方。
3. **采样域以服主自己配好的团队死斗（tdm）复活点为参考**：把复活点吸附
   到导航节点 → 看它们落在哪个强连通域 → 就在那一域里采样。

用法：
    python scripts/gen_ffa_spawn_pool.py 炼狱小镇
    python scripts/gen_ffa_spawn_pool.py 炼狱小镇 --dry-run
    python scripts/gen_ffa_spawn_pool.py harbor --count 32 --spacing 10
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from collections import Counter, deque
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "src"))

from endstone_arc_shooter_game.config import region_bounds  # noqa: E402
from endstone_arc_shooter_game.map_db import MapDatabase  # noqa: E402
from endstone_arc_shooter_game.nav.navmap import NavService  # noqa: E402
from endstone_arc_shooter_game.nav.spawns import (  # noqa: E402
    compute_ffa_spawn_pool_ex,
    pick_anchor_scc,
    snap_to_node,
)

DEFAULT_SERVER = Path(
    r"C:\Users\81135\Documents\SERVO\MCBE\MCBEShooterGameServer\bedrock_server")
#: 插件的**数据目录**（Endstone data_folder）——导航地形/缓存在这
DEFAULT_PLUGIN_DIR = DEFAULT_SERVER / "plugins" / "arc_shooter_game"
#: 插件的**配置库**——地图/模式/出生点在这
DEFAULT_CONFIG_DIR = DEFAULT_SERVER / "plugins" / "ARCShooterGame"
DEFAULT_DB = DEFAULT_CONFIG_DIR / "shooter.db"
DEFAULT_SETTINGS = DEFAULT_CONFIG_DIR / "settings.yml"


class _Log:
    def warning(self, msg):
        print("  [warn]", msg)

    def info(self, msg):
        pass

    error = warning


def read_settings(path: Path) -> Dict[str, str]:
    """读 settings.yml 的 key=value（只取用得上的几项）。"""
    out: Dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def bfs_forward(nav, start: int) -> set:
    """从 start 出发能走到的所有节点（有向图的出边方向）。"""
    seen = {start}
    q = deque([start])
    offsets, targets = nav.offsets, nav.targets
    while q:
        v = q.popleft()
        for k in range(offsets[v], offsets[v + 1]):
            w = targets[k]
            if w not in seen:
                seen.add(w)
                q.append(w)
    return seen


def bfs_backward(nav, start: int) -> set:
    """能走到 start 的所有节点（反向图 BFS）。"""
    rev: Dict[int, List[int]] = {}
    offsets, targets = nav.offsets, nav.targets
    for u in range(len(nav.nodes)):
        for k in range(offsets[u], offsets[u + 1]):
            rev.setdefault(targets[k], []).append(u)
    seen = {start}
    q = deque([start])
    while q:
        v = q.popleft()
        for u in rev.get(v, ()):
            if u not in seen:
                seen.add(u)
                q.append(u)
    return seen


def load_map_entry(db_path: Path, map_id: str) -> Dict:
    """用插件自己的读取器拿地图配置（保证形状跟运行时一致）。"""
    db = MapDatabase(db_path)
    try:
        entries = db.load_all()
    finally:
        db.close()
    if map_id not in entries:
        raise SystemExit(f"配置里没有地图 {map_id}（现有：{list(entries)}）")
    return entries[map_id]


def tdm_anchors(entry: Dict) -> List[Tuple[float, float, float]]:
    """团队死斗的复活点——服主自己配好的那一组，当采样域的参考。"""
    out: List[Tuple[float, float, float]] = []
    for mode in entry.get("modes") or []:
        if str(mode.get("mode") or "").lower() != "tdm":
            continue
        for team in (mode.get("teams") or {}).values():
            for sp in team.get("spawns") or []:
                try:
                    out.append((float(sp["x"]), float(sp["y"]), float(sp["z"])))
                except (KeyError, TypeError, ValueError):
                    continue
    return out


def write_pool(db_path: Path, map_id: str, spawns: Sequence[Dict]) -> int:
    """把池写进配置库（map_spawns / mode='ffa' / team='a'）。"""
    con = sqlite3.connect(str(db_path))
    try:
        with con:
            con.execute(
                "DELETE FROM map_spawns WHERE map_id=? AND mode='ffa' AND team_id='a'",
                (map_id,))
            con.executemany(
                "INSERT INTO map_spawns (map_id, mode, team_id, x, y, z, radius, yaw, pitch)"
                " VALUES (?, 'ffa', 'a', ?, ?, ?, ?, ?, ?)",
                [(map_id, float(s["x"]), float(s["y"]), float(s["z"]),
                  float(s.get("radius") or 0),
                  s.get("yaw"), s.get("pitch")) for s in spawns])
        n = con.execute(
            "SELECT COUNT(*) FROM map_spawns WHERE map_id=? AND mode='ffa' AND team_id='a'",
            (map_id,)).fetchone()[0]
    finally:
        con.close()
    return n


def write_snapshot(path: Path, map_id: str, spawns: Sequence[Dict], meta: Dict) -> None:
    """写一份人能直接看懂的 JSON 快照（配置库才是插件读的那份）。"""
    doc = {}
    if path.exists():
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            doc = {}
    doc[map_id] = {
        "meta": meta,
        "spawns": [
            {"x": s["x"], "y": s["y"], "z": s["z"],
             "radius": s.get("radius", 0), "yaw": s.get("yaw"), "pitch": s.get("pitch")}
            for s in spawns
        ],
    }
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="离线算个人死斗出生点池并写进配置")
    ap.add_argument("map_id", help="地图 id（炼狱小镇 / harbor …）")
    ap.add_argument("--db", default=str(DEFAULT_DB), help="配置库 shooter.db")
    ap.add_argument("--plugin-dir", default=str(DEFAULT_PLUGIN_DIR),
                    help="插件数据目录（导航地形/缓存）")
    ap.add_argument("--settings", default=str(DEFAULT_SETTINGS), help="settings.yml")
    ap.add_argument("--count", type=int, default=0, help="池大小（0=按设置 FFA_SPAWN_POOL_SIZE）")
    ap.add_argument("--spacing", type=float, default=0.0,
                    help="最小水平间距（0=按设置 FFA_SPAWN_MIN_SPACING）")
    ap.add_argument("--seed", type=int, default=20261201, help="采样随机种子（固定→可复现）")
    ap.add_argument("--dry-run", action="store_true", help="只算不写")
    ap.add_argument("--snapshot", default=str(DEFAULT_CONFIG_DIR / "ffa_spawn_pool.json"),
                    help="可读 JSON 快照输出路径")
    args = ap.parse_args(argv)

    db_path = Path(args.db)
    plugin_dir = Path(args.plugin_dir)
    settings = read_settings(Path(args.settings))
    max_up = int(settings.get("NAV_MAX_UP", 1) or 1)
    max_down = int(settings.get("NAV_MAX_DOWN", 10) or 10)
    pool_size = args.count or int(settings.get("FFA_SPAWN_POOL_SIZE", 64) or 64)
    spacing = args.spacing or float(settings.get("FFA_SPAWN_MIN_SPACING", 12) or 12)

    print(f"=== {args.map_id} 个人死斗出生点池（离线计算 → 写配置）===")
    print(f"  配置库: {db_path}")
    print(f"  导航目录: {plugin_dir}")
    print(f"  连通规则: max_up={max_up} max_down={max_down}"
          f"（上下都能走才算连通）")
    print(f"  池大小={pool_size} 最小间距={spacing} 种子={args.seed}")

    entry = load_map_entry(db_path, args.map_id)
    anchors = tdm_anchors(entry)
    if not anchors:
        raise SystemExit("这张图没有团队死斗复活点——没有参考域，算不了")
    print(f"  参考锚点（团队死斗复活点）: {len(anchors)} 个")

    svc = NavService(plugin_dir, _Log(), max_up=max_up, max_down=max_down)
    nav = svc.ensure(args.map_id)
    print(f"  导航图: {len(nav.nodes)} 节点, 强连通域 {nav.scc_count} 个")

    # —— 参考域：锚点所在的强连通域 ——
    sid, detail = pick_anchor_scc(nav, anchors)
    if sid is None:
        raise SystemExit(f"锚点定位失败：{detail}")
    print(f"  参考域: scc#{sid}（{detail.get('scc_nodes')} 节点，"
          f"锚点命中 {detail.get('hits')}/{detail.get('anchors')}）")

    # —— 双向可达核验（不依赖 Tarjan，独立用正/反向 BFS 复核）——
    anchor_nodes = []
    for a in anchors:
        n = snap_to_node(nav, a)
        if n is not None:
            anchor_nodes.append(n)
    if not anchor_nodes:
        raise SystemExit("锚点一个都吸附不到导航节点")
    base = anchor_nodes[0]
    fwd = bfs_forward(nav, base)
    bwd = bfs_backward(nav, base)
    mutual = fwd & bwd
    bad_anchor = [i for i in anchor_nodes if i not in mutual]
    if bad_anchor:
        print(f"  ⚠ 锚点之间不是全部双向可达：{len(bad_anchor)}/{len(anchor_nodes)} 个"
              f"（取多数所在的那一片）")

    # —— 采样 ——
    pool, mode = compute_ffa_spawn_pool_ex(
        nav, region_bounds(entry), min_spacing=spacing, max_points=pool_size,
        seed=args.seed, anchors=anchors)
    if not pool:
        raise SystemExit("采样失败：一个点都没选出来")
    print(f"  采样口径: {mode}，选出 {len(pool)} 点")

    # —— 逐点核验：双向可达 + 脚下有实地 + 头顶两格空 ——
    problems: List[str] = []
    mats: Counter = Counter()
    ys: Counter = Counter()
    for s in pool:
        node = nav.index.get((int(math.floor(s["x"])), float(s["y"]),
                              int(math.floor(s["z"]))))
        if node is None:
            problems.append(f"({s['x']},{s['y']},{s['z']}) 不在导航节点里")
            continue
        if node not in mutual:
            problems.append(f"({s['x']},{s['y']},{s['z']}) 与参考锚点不是双向可达")
        if nav.scc[node] != sid:
            problems.append(f"({s['x']},{s['y']},{s['z']}) 不在参考域 scc#{sid}")
        mats[nav.grounds[node]] += 1
        ys[float(s["y"])] += 1
    print(f"  逐点核验: {len(pool) - len(problems)}/{len(pool)} 通过"
          f"（双向可达 + 在参考域内）")
    for p in problems:
        print("    !! " + p)
    print(f"  脚下材质: {dict(mats.most_common(10))}")
    print(f"  y 分布: {dict(sorted(ys.items()))}")

    if args.dry_run:
        print()
        print("--dry-run：不写任何文件")
        return 0

    n = write_pool(db_path, args.map_id, pool)
    meta = {
        "generated_at": __import__("time").strftime("%Y-%m-%d %H:%M:%S"),
        "rule": {"max_up": max_up, "max_down": max_down, "connectivity": "强连通(双向可达)"},
        "reference": "tdm 复活点（团队死斗）所在强连通域",
        "domain_scc": sid,
        "domain_nodes": detail.get("scc_nodes"),
        "anchors": len(anchors),
        "anchor_hits": detail.get("hits"),
        "pool_size": n,
        "min_spacing": spacing,
        "seed": args.seed,
        "bidirectional_verified": not problems,
    }
    write_snapshot(Path(args.snapshot), args.map_id, pool, meta)
    print()
    print(f"✓ 已写入配置库 {db_path}（map_spawns / ffa / team a，共 {n} 点）")
    print(f"✓ 已写可读快照 {args.snapshot}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
