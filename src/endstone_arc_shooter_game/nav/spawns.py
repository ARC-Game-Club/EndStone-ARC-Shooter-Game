# -*- coding: utf-8 -*-
"""个人死斗（ffa）出生点池——从导航网格**强连通域**（双向可达·互相能走到）采样。

⚠️ **运行时不再自动生成**（2026-12-01 服主口径："不要自动生成出生点了，
改为你手动写入配置……然后再让游戏自己选择"）：

  · 本模块是**离线算法**，由 scripts/gen_ffa_spawn_pool.py 调用——
    算完之后**写进配置**（shooter.db 的 map_spawns / mode='ffa' / team='a'）；
  · 运行时插件**只从配置里的池子里挑**（个人死斗按"半径内没有敌人"的
    梯度随机选），不采样、不写库，也没有 /ffaspawn 命令了；
  · 想换池子 → 跑离线工具重新写配置 → 重启服务器。

采样规则：
- **优先按「团队死斗复活点所在的强连通域」采样**（2026-12-01 服主口径
  "你应该看我那个团队死斗的复活点作为他的出生点连通域选择参考"）。
  炼狱小镇实测（导航规则 max_up=1 / max_down=10，47467 节点）：
      团队死斗的 6 个复活点**全部**落在 scc#4（8582 节点）；
      而"最大强连通域"是 scc#1（16735 节点）——**两片不是同一块**。
      scc#1 是那张巨大的白色羊毛底板（y=60/61，占 25324 列），城镇建筑
      全盖在它上面（顶面 y=72~93）；scc#4 才是城镇本体（花岗岩/安山岩/
      圆石/珊瑚块的街道与楼层，y=60~71）。
      旧口径采 scc#1 → 64 个出生点**全部**踩在羊毛底板上（59 白 + 5 红），
      也就是服主说的"复活到地下（房子没内饰的那层底板）"。
      改按 scc#4 采样 → 5 个随机种子共 320 个点，**羊毛底板 0 个**，
      全部落在城镇本体地面（和团队死斗复活点同一批材质）。
  锚点取不到（老缓存没有强连通数据 / 复活点吸附不上）→ 自动退回下面
  两条规则，不会采不出点。
- **其次取最大强连通域**（2026-11-19 服主改判）："两个点互相可达才算连在
  一起"——屋顶平台是靠**单向落差边**被弱连通算进主城区那块大分量的，但
  从那里**爬不回去**（往上只允许跳 1 格）。按弱连通采样，人就被刷到房
  顶上去了。实测炼狱小镇：
      弱连通：152 块，最大 42348 节点（89.2%），其中 34% 的节点在 y≥69
      强连通：604 块，最大 16735 节点（35.3%），全是街道层
  现有 64 个复活点里 35 个落在主城区之外的小块（屋顶平台各自成块，
  61~707 节点）。改按强连通采样后：64 个点 y 全在 60~61，0 个在屋顶。
- 过滤到地图 region 水平界（四边各收缩 border 格，别贴墙刷人）。
- 洗牌后贪心采样：与已选点水平间距 ≥ min_spacing 才收，直到 max_points。
  网格哈希加速（格子边长 = min_spacing，只需查 3×3 邻域）。
- 输出的出生点 radius=0：pick_spawn 不会再加随机抖动，避免把人推进墙里。
- yaw 朝采样区域水平质心：进场第一眼看到的是竞技场，不是一堵墙。

兼容：老烘焙缓存没有强连通分量时（nav.scc 为空）自动退回弱连通采样，
不会采不出点；插件侧会把用的哪套口径写进日志。

坐标细节：节点是脚部坐标，x/z 为整格、y 可为 .5（半砖/楼梯顶）。
传送点用 x+0.5 / z+0.5 落到方块中心（与假人 _center_path 同约定）。
"""

from __future__ import annotations

import math
import random
from collections import Counter
from typing import Any, Dict, List, Optional, Sequence, Tuple

#: region 四边默认收缩格数——别让玩家贴着边界复活
DEFAULT_BORDER = 2.0

#: 采样口径标识（返回给插件侧写日志）
MODE_SCC = "scc"
MODE_WEAK = "weak"
#: 按锚点（团队死斗复活点）所在强连通域采样
MODE_ANCHOR = "anchor"


def largest_component_id(component: Sequence[int]) -> Optional[int]:
    """最大弱连通域的 component id；空图返回 None。"""
    if not component:
        return None
    return Counter(component).most_common(1)[0][0]


def largest_component_nodes(nav: Any) -> List[int]:
    """最大弱连通域里所有节点的下标。"""
    comp = largest_component_id(nav.component)
    if comp is None:
        return []
    return [i for i, c in enumerate(nav.component) if c == comp]


def largest_scc_id(scc: Sequence[int]) -> Optional[int]:
    """最大强连通域（互相可达）的 scc id；空图返回 None。"""
    if not scc:
        return None
    return Counter(scc).most_common(1)[0][0]


def largest_scc_nodes(nav: Any) -> List[int]:
    """最大强连通域里所有节点的下标。

    nav 没有强连通数据（旧烘焙缓存）时返回空列表 —— 调用方据此退回弱连通。
    """
    scc = getattr(nav, "scc", None)
    if not scc:
        return []
    sid = largest_scc_id(scc)
    if sid is None:
        return []
    return [i for i, c in enumerate(scc) if c == sid]


def snap_to_node(nav: Any, pos: Sequence[float]) -> Optional[int]:
    """坐标 → 导航节点下标。

    先按 (列, 脚高) 精确匹配；脚位是半格（.5）时再试 .5 / 整格两个候选；
    都不中就在附近几列里按 (高度差, 水平距离) 找最近的节点。

    ⚠️ 排序键必须是 **(高度差, 水平距离)**——跟 navmap.snap 同一口径：
    "同列但高 4 格"的节点会赢过"隔壁列、同高度"的节点，锚点就会被吸到
    房顶上，选出来的域也就错了。
    """
    index = getattr(nav, "index", None) or {}
    fx, fy, fz = float(pos[0]), float(pos[1]), float(pos[2])
    bx, bz = math.floor(fx), math.floor(fz)
    cands = [fy]
    if fy != int(fy):
        cands.append(float(math.floor(fy)) + 0.5)
        cands.append(float(math.floor(fy)))
    for cand in cands:
        hit = index.get((bx, cand, bz))
        if hit is not None:
            return hit
    by_col = getattr(nav, "by_col", None) or {}
    best: Optional[int] = None
    best_key = None
    for radius in (2, 5, 8):
        for dx in range(-radius, radius + 1):
            for dz in range(-radius, radius + 1):
                for i in by_col.get((bx + dx, bz + dz), ()):
                    x, y, z = nav.nodes[i]
                    key = (abs(y - fy), max(abs(x - bx), abs(z - bz)))
                    if best_key is None or key < best_key:
                        best_key, best = key, i
        if best is not None:
            return best
    return None


def pick_anchor_scc(
    nav: Any, anchors: Optional[Sequence[Sequence[float]]]
) -> Tuple[Optional[int], Dict[str, Any]]:
    """按锚点（团队死斗复活点）挑一个强连通域。

    返回 (scc_id, 明细)。拿不到时 scc_id 为 None，调用方退回默认口径。
    明细里带每个锚点落在哪个域，插件侧写日志——方便核对"到底选的哪片"。
    """
    scc = getattr(nav, "scc", None)
    if not scc:
        return None, {"reason": "no_scc"}
    total = 0
    hits: List[int] = []
    for anchor in anchors or ():
        total += 1
        node = snap_to_node(nav, anchor)
        if node is None:
            continue
        hits.append(scc[node])
    if not hits:
        return None, {"reason": "no_anchor_hit", "anchors": total}
    per_scc = Counter(hits)
    sizes = Counter(scc)
    # 锚点最多的域；并列时取节点多的那片（更可能是"主城区"）
    best = max(per_scc.items(), key=lambda kv: (kv[1], sizes.get(kv[0], 0)))[0]
    detail = {
        "anchors": total,
        "hits": len(hits),
        "scc": best,
        "scc_nodes": sizes.get(best, 0),
        "per_scc": dict(per_scc),
    }
    return best, detail


def _yaw_towards(fx: float, fz: float, tx: float, tz: float) -> float:
    """面向 (tx,tz) 的 Minecraft yaw（0=+Z 南，顺时针增大）。"""
    dx, dz = tx - fx, tz - fz
    if dx == 0 and dz == 0:
        return 0.0
    # 方向向量→yaw：x=-sin(yaw)、z=cos(yaw) ⇒ yaw=atan2(-dx, dz)
    return math.degrees(math.atan2(-dx, dz)) % 360.0


def compute_ffa_spawn_pool_ex(
    nav: Any,
    bounds: Optional[Sequence[float]] = None,
    *,
    min_spacing: float = 12.0,
    max_points: int = 64,
    border: float = DEFAULT_BORDER,
    seed: Optional[int] = None,
    strict: bool = True,
    anchors: Optional[Sequence[Sequence[float]]] = None,
) -> Tuple[List[Dict[str, Any]], str]:
    """采样一池互相拉开距离的出生点，返回 (出生点列表, 采样口径)。

    bounds 是 region_bounds(map_cfg) 的 (x1,x2,y1,y2,z1,z2)；None 则不按
    region 过滤（整个 nav 图都算竞技场）。每次调用都是新随机布局；调用方
    负责把结果持久化（"只算一次"的语义在插件层，不在这里）。

    strict=True（默认）按**最大强连通域**采样——互相可达才算一整片；
    strict=False 退回弱连通（老缓存无强连通数据时自动走这条）。

    anchors 是**参考锚点**（团队死斗复活点坐标）。给了就优先采「锚点所在
    的那片强连通域」——服主的口径："你应该看我那个团队死斗的复活点作为
    他的出生点连通域选择参考"。锚点取不到时自动退回默认口径。
    """
    cell = max(2.0, float(min_spacing))

    # —— 候选域：锚点域 > 最大强连通域 > 弱连通 ——
    mode = MODE_SCC
    node_idx: List[int] = []
    if anchors:
        anchor_scc, _detail = pick_anchor_scc(nav, anchors)
        if anchor_scc is not None:
            node_idx = [i for i, s in enumerate(nav.scc) if s == anchor_scc]
            mode = MODE_ANCHOR
    if not node_idx and strict:
        node_idx = largest_scc_nodes(nav)
        mode = MODE_SCC
    if not node_idx:
        mode = MODE_WEAK
        node_idx = largest_component_nodes(nav)

    lo_x = hi_x = lo_z = hi_z = None
    if bounds is not None and len(bounds) == 6:
        x1, x2, _y1, _y2, z1, z2 = (float(v) for v in bounds)
        lo_x, hi_x = x1 + border, x2 - border
        lo_z, hi_z = z1 + border, z2 - border
        if lo_x > hi_x or lo_z > hi_z:
            # region 太小收缩不出缓冲带 → 退回原界（总比刷不出点强）
            lo_x, hi_x, lo_z, hi_z = x1, x2, z1, z2
        node_idx = [
            i for i in node_idx
            if lo_x <= nav.nodes[i][0] <= hi_x and lo_z <= nav.nodes[i][2] <= hi_z
        ]
    if not node_idx:
        return [], mode

    cx = sum(nav.nodes[i][0] for i in node_idx) / len(node_idx)
    cz = sum(nav.nodes[i][2] for i in node_idx) / len(node_idx)

    order = list(node_idx)
    random.Random(seed).shuffle(order)

    grid: Dict[Tuple[int, int], List[Tuple[float, float]]] = {}
    picked: List[int] = []
    min2 = cell * cell
    for i in order:
        x, _y, z = nav.nodes[i]
        gx, gz = math.floor(x / cell), math.floor(z / cell)
        spaced = True
        for ddx in (-1, 0, 1):
            if not spaced:
                break
            for ddz in (-1, 0, 1):
                near = grid.get((gx + ddx, gz + ddz))
                if not near:
                    continue
                if any(
                    (px - x) * (px - x) + (pz - z) * (pz - z) < min2
                    for px, pz in near
                ):
                    spaced = False
                    break
        if not spaced:
            continue
        grid.setdefault((gx, gz), []).append((x, z))
        picked.append(i)
        if len(picked) >= max_points:
            break

    spawns: List[Dict[str, Any]] = []
    for i in picked:
        x, y, z = nav.nodes[i]
        # yaw 按最终落点（方块中心）计算，别用整格角点算（差 3°+）
        fx, fz = x + 0.5, z + 0.5
        spawns.append({
            "x": fx,
            "y": y,
            "z": fz,
            "radius": 0,  # pick_spawn 遇 radius=0 不加抖动，保持精确脚位
            "yaw": round(_yaw_towards(fx, fz, cx, cz), 1),
            "pitch": 0.0,
        })
    return spawns, mode


def compute_ffa_spawn_pool(
    nav: Any,
    bounds: Optional[Sequence[float]] = None,
    *,
    min_spacing: float = 12.0,
    max_points: int = 64,
    border: float = DEFAULT_BORDER,
    seed: Optional[int] = None,
    strict: bool = True,
    anchors: Optional[Sequence[Sequence[float]]] = None,
) -> List[Dict[str, Any]]:
    """兼容旧调用：只要出生点列表（采样口径见 compute_ffa_spawn_pool_ex）。"""
    spawns, _mode = compute_ffa_spawn_pool_ex(
        nav, bounds, min_spacing=min_spacing, max_points=max_points,
        border=border, seed=seed, strict=strict, anchors=anchors,
    )
    return spawns
