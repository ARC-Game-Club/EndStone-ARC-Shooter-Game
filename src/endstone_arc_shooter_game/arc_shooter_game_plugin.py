# -*- coding: utf-8 -*-
import json
import math
import random
import re
import time
import traceback
from typing import Any, Dict, List, Optional, Tuple

from endstone import Player
from endstone.command import Command, CommandSender
from endstone.event import (
    ActorDamageEvent,
    event_handler,
    EventPriority,
    PlayerDeathEvent,
    PlayerDropItemEvent,
    PlayerInteractEvent,
    PlayerItemConsumeEvent,
    PlayerJoinEvent,
    PlayerQuitEvent,
    PlayerRespawnEvent,
)
from endstone.form import ActionForm, Dropdown, ModalForm, TextInput
from endstone.plugin import Plugin

from endstone_arc_shooter_game.career_stats import (
    CareerStore,
    KD_TITLE_TIERS,
    calc_match_settlement_xp,
    level_from_xp,
    titles_unlocked_by_kd,
    xp_progress,
)
from endstone_arc_shooter_game.config import (
    IMPLEMENTED_MODES,
    KNOWN_MODES,
    MODE_SPAWN_TEAMS,
    ConfigStore,
    build_runtime_map_cfg,
    find_maps_at_point,
    get_mode_config,
    has_region,
    nearest_spawn_index,
    normalize_dimension_name,
    normalize_team_arg,
    region_bounds,
    map_incomplete_reasons,
    mode_incomplete_reasons,
    mode_playable,
    playable_modes,
    point_in_region,
    region_bounds,
    calc_match_money,
    collect_assist_and_tk,
    match_performance_score,
    pick_team_mvp,
    slot_range,
)
from endstone_arc_shooter_game.inventory import (
    apply_armor_extras,
    apply_armor_slot_items,
    bind_arc_inventory,
    clear_armor,
    delete_snapshot_disk,
    give_to_end_slots,
    load_snapshot_disk,
    read_player_armor,
    remove_armor_extras,
    remove_item_count,
    restore_inventory,
    save_snapshot_disk,
    set_slot_item,
    snapshot_player,
)
from endstone_arc_shooter_game.language import LanguageManager
from endstone_arc_shooter_game.nav.exporter import TickingAreaMapExporter
from endstone_arc_shooter_game.nav.navmap import NavService
from endstone_arc_shooter_game.nav.spawns import compute_ffa_spawn_pool_ex
from endstone_arc_shooter_game import qq_report


def _nav_data_dir(plugin: "ARCShooterGamePlugin"):
    """导航数据目录：优先插件数据目录，缺退到固定相对路径。"""
    from pathlib import Path
    return Path(getattr(plugin, "data_folder", None) or "plugins/ARCShooterGame")
from endstone_arc_shooter_game.loadout import (
    ACQUIRE_ARMORY,
    REASON_ALREADY_OWNED,
    REASON_DISABLED,
    REASON_INSUFFICIENT,
    REASON_NO_SLOT,
    REASON_UNKNOWN,
    SlotCapacities,
    WeaponAcquireStrategy,
    owned_weapon_ids,
    resolve_acquire_strategy,
)
from endstone_arc_shooter_game.loadout_store import (
    PRESET_COUNT,
    LoadoutStore,
    sanitize_loadout,
    weapon_unlocked,
)
from endstone_arc_shooter_game.session import (
    STATE_BUYING,
    STATE_COUNTDOWN,
    STATE_LOBBY,
    STATE_PLAYING,
    TEAM_A,
    TEAM_B,
    Lobby,
    PlayerState,
    compute_bot_online_quota,
    pick_assist_lobby,
    pick_spawn,
)

_GAMEMODE_CMD = {
    "0": "0",
    "survival": "0",
    "s": "0",
    "gamemode_survival": "0",
    "1": "1",
    "creative": "1",
    "c": "1",
    "gamemode_creative": "1",
    "2": "2",
    "adventure": "2",
    "a": "2",
    "gamemode_adventure": "2",
    "3": "3",
    "spectator": "3",
    "sp": "3",
    "gamemode_spectator": "3",
}

_VANILLA_CMD_DIM = {
    "minecraft:overworld": "overworld",
    "overworld": "overworld",
    "minecraft:nether": "nether",
    "nether": "nether",
    "the_nether": "nether",
    "minecraft:the_end": "the_end",
    "the_end": "the_end",
}

ARC_COIN_ITEM = "arc:arc_coin"
ARC_COIN_HOTBAR_SLOT = 8
SHOP_DEBOUNCE_SECONDS = 0.2
# 兜底；实际准备时间窗优先用 settings PREPARATION_TIME_SECONDS / RESPAWN_INVULNERABLE_SECONDS
SPAWN_PROTECT_SECONDS = 3
MATCH_BUFF_DURATION_SECONDS = 1000000
TEAM_NAME_COLOR = {
    TEAM_A: "§c",
    TEAM_B: "§9",
}
# /rmspawn 只删脚下半径内的出生点，防止误删远处点位
SPAWN_CMD_REMOVE_RADIUS = 3.0


def format_player_name(raw: str) -> str:
    name = str(raw or "")
    if " " in name:
        return f'"{name}"'
    return name


def dimension_id_of(location: Any) -> str:
    dim = getattr(location, "dimension", None) if location is not None else None
    if dim is None:
        return "overworld"
    for attr in ("id", "name"):
        val = getattr(dim, attr, None)
        if val:
            return str(val).strip()
    return str(dim).strip() or "overworld"


def dimension_for_command(dimension: str) -> str:
    raw = str(dimension or "overworld").strip()
    return _VANILLA_CMD_DIM.get(raw, _VANILLA_CMD_DIM.get(raw.lower(), raw))


def _actor_player_name(actor: Any) -> Optional[str]:
    if actor is None:
        return None
    name = getattr(actor, "name", None)
    if not name:
        return None
    if getattr(actor, "xuid", None) is not None:
        return str(name)
    type_id = str(getattr(actor, "type", "") or "").lower()
    if "player" in type_id:
        return str(name)
    return None


def _player_location_tuple(player: Player) -> Tuple[float, float, float, float, float, str]:
    loc = player.location
    return (
        float(loc.x),
        float(loc.y),
        float(loc.z),
        float(getattr(loc, "yaw", 0) or 0),
        float(getattr(loc, "pitch", 0) or 0),
        dimension_id_of(loc),
    )


def _parse_modal_form(json_str: Any) -> list:
    if isinstance(json_str, list):
        return json_str
    try:
        data = json.loads(json_str or "[]")
        return data if isinstance(data, list) else []
    except (json.JSONDecodeError, TypeError):
        return []


class ARCShooterGamePlugin(Plugin):
    prefix = "ARCShooterGame"
    api_version = "0.10"
    load = "POSTWORLD"
    # 背包发放/扣除依赖弧光背包管理器
    load_after = ["arc_inventory"]
    # 对局 buff（速度/跳跃提升）经属性核心统一管理
    depend = ["arc_attribute_core"]

    commands = {
        "gs": {
            "description": "射击游戏菜单与离开",
            "usages": [
                "/gs",
                "/gs quick",
                "/gs leave",
                "/gs reload",
                "/gs range",
                "/gs armory",
                "/gs bake",
                "/gs nav",
                # ⚠️ gs 家族**只能注册两段形式**：BDS 按 usages 建命令语法树，
                #   多一段就是 "Syntax error: Unexpected ..."（"/gs bake harbor"
                #   在 2026-11-03 就是这么挂的）。要带参数就用**顶层命令**：
                #   /ffaspawn [map_id]、/gsreport [target] [mode]。
                "/gs ffaspawn",
                "/gs report",
            ],
            "permissions": ["arc_shooter_game.command.gs"],
        },
        # ⚠️ 必须注册成**顶层命令**（和 /addspawn、/connecttoserver 一样）：
        #   "/gs ffaspawn 炼狱小镇" 这种三段形式在这个 BDS 上注册不出来，
        #   on_command 里那段分支从来没被执行过。
        "ffaspawn": {
            "description": "重算个人死斗出生点池（导航重烘后 / 点位不满意时）",
            "usages": ["/ffaspawn [map_id: str]"],
            "permissions": ["arc_shooter_game.command.mapedit"],
        },
        "gsreport": {
            "description": "群消息开关：查状态 / 开 / 关（开局播报、终局战报）",
            "usages": ["/gsreport [target: str] [mode: str]"],
            "permissions": ["arc_shooter_game.command.gs"],
        },
        # Endstone 0.11.15 起，`execute as @p run <命令>` 转发过来的 sender
        # **拿不到目标玩家身份**（上游把 ProxiedCommandSender 删了，sender 名字是空串）。
        # 插件侧只能"线上唯一真人就代他执行"，多真人时无解——所以给一条**显式点名**的命令。
        # ⚠ `message` 类型必须是**最后一个**参数，而且它会吃掉整行剩余文本
        #   （Endstone 的 parseNode 对最后一个参数走 "consume all remaining text" 分支），
        #   所以 `/gsas DEVILENMO gs armory` 的 args 是 ["DEVILENMO", "gs armory"]。
        "gsas": {
            "description": "以指定玩家的身份执行一条命令（例：/gsas DEVILENMO gs armory）",
            "usages": ["/gsas <player: str> <cmd: message>"],
            "permissions": ["arc_shooter_game.command.gsas"],
        },
        "addspawn": {
            "description": "把脚下位置加为指定模式的出生点（自动识别所在地图）",
            # ⚠ 占位符必须是纯 ASCII：BDS 解析命令 usage 时遇到非 ASCII
            #   会直接报 "Syntax Error: expect 'parameter name' or 'enum
            #   value'"，整条命令注册失败（中文说明放 description 里）。
            "usages": ["/addspawn <mode> [team]"],
            "permissions": ["arc_shooter_game.command.mapedit"],
        },
        "rmspawn": {
            "description": "删除脚下附近最近的指定模式出生点（自动识别所在地图）",
            "usages": ["/rmspawn <mode> [team]"],
            "permissions": ["arc_shooter_game.command.mapedit"],
        },
        "setrange": {
            "description": "配置靶场：站在范围两角设 pos1/pos2，站在传送点设 entry；show 查看，clear 清除",
            "usages": ["/setrange <pos1|pos2|entry|show|clear>"],
            "permissions": ["arc_shooter_game.command.mapedit"],
        },
    }

    permissions = {
        "arc_shooter_game.command.gs": {
            "description": "允许使用 /gs",
            "default": True,
        },
        "arc_shooter_game.command.mapedit": {
            "description": "游戏内快捷编辑地图出生点（/addspawn、/rmspawn）",
            "default": "op",
        },
        "arc_shooter_game.command.gsas": {
            "description": "以指定玩家身份执行命令（/gsas）",
            "default": "op",
        },
    }

    def __init__(self):
        super().__init__()
        self.config_store: Optional[ConfigStore] = None
        self.language_manager: Optional[LanguageManager] = None
        self.career_store: Optional[CareerStore] = None
        self.loadout_store: Optional[LoadoutStore] = None
        self.lobbies: Dict[str, Lobby] = {}
        self.player_to_lobby: Dict[str, str] = {}
        self.backups: Dict[str, Dict[str, Any]] = {}
        self._last_attacker: Dict[str, Tuple[str, float]] = {}
        # victim -> {attacker_name: last_damage_unix}
        self._damage_log: Dict[str, Dict[str, float]] = {}
        # api_record_kill 刚记过的击杀（防 on_player_death 双记）
        self._kill_recorded: Dict[str, float] = {}
        self._shop_open_at: Dict[str, float] = {}
        self._saved_name_tags: Dict[str, str] = {}
        self._pending_restore: set[str] = set()
        self._spawn_protect_until: Dict[str, float] = {}
        # 无敌窗的"来源"和"开始时刻"，只用于日志（排查"为什么打不动"）。
        # 2026-11-01 服主实测：真人对局里打假人，中途出现 3~4 秒"无敌中"，
        # 而假人头顶没显示[无敌状态]，分不清是哪条路开的保护窗。
        self._spawn_protect_reason: Dict[str, str] = {}
        self._spawn_protect_started: Dict[str, float] = {}
        self._armory_edit_preset: Dict[str, int] = {}
        # 大厅创建事件的序号。假人插件 3.10.0 起把"自动 quick"改成
        # **事件驱动**（30 秒轮询心跳被移除），新建房间必须由我们主动
        # 通知它补位，否则新房间再也不会有假人进来。
        # 大厅 ID 是 8 位 hex，理论上会重用，所以事件号带上自增序号，
        # 免得假人插件那侧的 event_id 去重把两次建房当成同一件事。
        self._lobby_event_seq = 0
        # 处于开局准备阶段（STATE_BUYING）内被冻结的玩家。
        # 通过 attribute 命令设 minecraft:movement base=0；窗口结束自动恢复。
        # 复活（STATE_PLAYING）的无敌窗不再冻结移速，玩家可自由跑位。
        self._prep_frozen: set[str] = set()
        self._ff_warn_at: Dict[str, float] = {}
        # 靶场中的玩家：name → 进入时间戳。进入前快照存 self.backups + 磁盘，退出/掉线自动恢复。
        self.range_players: Dict[str, float] = {}
        self._tick_task = None
        self._fast_tick_task = None
        # 导航网格子系统（nav/）：烘焙好的寻路网格 + tickingarea 地图导出
        self.nav: Optional[NavService] = None
        self._nav_exporter: Optional[TickingAreaMapExporter] = None
        self._nav_export_task = None
        # 导出/烘焙进度要播报给谁（表单按钮触发时记录玩家名）
        self._nav_notify: List[str] = []
        self._nav_export_started: float = 0.0
        # 假人调度巡检：下次可执行时间戳（time.time()；0 = 立即）。
        # 任务本体 20s 一拍，60s 节流在 _bot_balance_tick 里做——
        # BOT_BALANCE_INTERVAL_SECONDS 改配置即时生效，不用重启。
        self._bot_balance_at: float = 0.0

    def _safe_log(self, level: str, message: str) -> None:
        if hasattr(self, "logger") and self.logger is not None:
            fn = getattr(self.logger, level.lower(), None)
            if callable(fn):
                fn(message)
                return
            self.logger.info(message)
        else:
            print(f"[{level.upper()}] {message}")

    def _close_open_form(self, player: Optional[Player]) -> None:
        """关掉玩家当前已打开的表单。

        BDS 同一时刻只能给一个玩家挂一个表单：不先关掉，新表单发不出去，
        玩家那边就是"弹窗出不来"。所有弹新表单的地方都先走这里
        （与弧光核心 /arc 的处理一致）。
        """
        if player is None:
            return
        try:
            player.close_form()
        except Exception as e:
            self._safe_log(
                "warning",
                f"[ARCShooterGame] close_form failed for {getattr(player, 'name', '?')}: {e}",
            )

    def _send_form(self, player: Player, form: Any) -> None:
        """安全发表单。

        模拟玩家（AI 假人）没有客户端，收不了表单——`send_form` 对它们
        可能抛异常也可能静默丢弃。统一从这里走：假人直接跳过、异常兜住。
        否则 AI 走 `/gs quick` 这类无 UI 路径时，会在"加入对局"半路
        被一张菜单表单打断。

        发之前先关掉当前表单，保证新表单立刻送达客户端。
        """
        try:
            if not str(getattr(player, "xuid", "") or "").strip():
                return          # xuid 为空 = 模拟玩家：无客户端
            self._close_open_form(player)
            player.send_form(form)
        except Exception:
            pass

    def _t(self, key: str) -> str:
        if self.language_manager is None:
            return key
        return self.language_manager.GetText(key)

    def on_load(self) -> None:
        self.config_store = ConfigStore(logger=getattr(self, "logger", None))
        lang = self.config_store.settings.GetSetting("DEFAULT_LANGUAGE_CODE") or "ZH-CN"
        self.language_manager = LanguageManager(lang)
        try:
            self.career_store = CareerStore(logger=getattr(self, "logger", None))
        except Exception as e:
            self.career_store = None
            self._safe_log("error", f"[ARCShooterGame] career store init failed: {e}")
        try:
            self.loadout_store = LoadoutStore(logger=getattr(self, "logger", None))
        except Exception as e:
            self.loadout_store = None
            self._safe_log("error", f"[ARCShooterGame] loadout store init failed: {e}")
        # 导航网格：内置基线铺到数据目录（不覆盖服务器已有的）
        try:
            from pathlib import Path as _P
            bundled = _P(__file__).resolve().parent / "nav" / "maps"
            data_dir = _P(getattr(self, "data_folder", "plugins/ARCShooterGame"))
            # 连通性规则：向上最多跳几格 / 向下最多摔几格。
            # 落差上限**可配置**（2026-11-18）：枪战服是 peaceful 难度，
            # 摔落不掉血，原来写死的 5 格（"落地没伤害"，那是 hard 难度
            # 生存服的要求）把大片走得到的地方切成了孤岛 → AI 站着不动。
            # 改完自动重烘（烘焙产物里记着当时的规则）。
            max_up = self._nav_rule_int("NAV_MAX_UP", 1)
            max_down = self._nav_rule_int("NAV_MAX_DOWN", 10)
            self.nav = NavService(data_dir, getattr(self, "logger", None),
                                  bundled_dir=bundled,
                                  max_up=max_up, max_down=max_down)
            n = self.nav.install_bundled()
            if n:
                self._safe_log("info", f"[ARCShooterGame] 导航基线装填 {n} 张")
            self._safe_log("info", f"[ARCShooterGame] 导航连通性规则 "
                                   f"max_up={max_up} max_down={max_down}")
        except Exception as e:
            self.nav = None
            self._safe_log("warning", f"[ARCShooterGame] nav service init failed: {e}")
        # 战场常加载（服主 2026-11-03）：给每张图的 region 挂常加载区块。
        # ⚠️ 不能在 on_load 里直接 dispatch——命令系统这时还没就绪
        # （typeid nullptr 崩，2026-11-03 实测），延到 on_enable 的首个
        # 调度 tick 再发。
        self._safe_log("info", "[ARCShooterGame] on_load")

    def on_enable(self) -> None:
        inv = None
        try:
            inv = self.server.plugin_manager.get_plugin("arc_inventory")
        except Exception:
            inv = None
        if inv is None:
            self._safe_log(
                "error",
                "[ARCShooterGame] 未找到 arc_inventory（弧光背包管理器）。"
                "请将 endstone_arc_inventory-*.whl 放入 plugins/ 后重启。",
            )
        else:
            bind_arc_inventory(inv)
            self._safe_log("info", "[ARCShooterGame] 已绑定 arc_inventory 背包 API")
        self._ensure_kd_title_definitions()
        self.register_events(self)
        try:
            self._tick_task = self.server.scheduler.run_task(self, self._on_tick, delay=20, period=20)
        except Exception as e:
            self._safe_log("error", f"[ARCShooterGame] Failed to register tick: {e}")
        try:
            self._fast_tick_task = self.server.scheduler.run_task(
                self, self._on_fast_tick, delay=5, period=5
            )
        except Exception as e:
            self._safe_log("error", f"[ARCShooterGame] Failed to register fast tick: {e}")
        # 战场常加载：on_load 阶段命令系统没就绪，这里延 100 tick 再建
        try:
            self.server.scheduler.run_task(
                self, self._nav_map_ticking_areas, delay=100)
        except Exception as e:
            self._safe_log("warning", f"[ARCShooterGame] 战场常加载调度失败: {e}")
        # 假人调度巡检（默认 60s）：配额推送 + 真人房缺人时挪 AI 支援。
        # 任务 20s 一拍，60s 节流在 _bot_balance_tick 里做——
        # 改 BOT_BALANCE_INTERVAL_SECONDS 不用重启。
        try:
            self.server.scheduler.run_task(
                self, self._bot_balance_tick, delay=200, period=400)
        except Exception as e:
            self._safe_log("warning", f"[ARCShooterGame] 假人调度巡检注册失败: {e}")
        self._register_arc_main_menu_button()
        self._safe_log("info", "[ARCShooterGame] enabled")

    def _register_arc_main_menu_button(self) -> None:
        try:
            core = self.server.plugin_manager.get_plugin("arc_core")
        except Exception:
            core = None
        if core is None or not hasattr(core, "api_register_main_menu_button"):
            return
        try:
            core.api_register_main_menu_button(
                "arc_shooter_game:main",
                "枪战游戏",
                on_click=self._show_root_menu,
                priority=6,
                icon="textures/arc_core/shooter.png",
            )
        except Exception as e:
            self._safe_log("warning", f"[ARCShooterGame] Failed to register ARC main menu button: {e}")

    def on_disable(self) -> None:
        # 导出中关插件：撤掉 tickingarea 再取消任务，别留常加载区域
        if self._nav_exporter is not None:
            try:
                self._nav_exporter.cancel(remove_area=True)
            except Exception:
                pass
        try:
            core = self.server.plugin_manager.get_plugin("arc_core")
            if core is not None and hasattr(core, "api_unregister_main_menu_button"):
                core.api_unregister_main_menu_button("arc_shooter_game:main")
        except Exception:
            pass
        bind_arc_inventory(None)
        if self.career_store is not None:
            try:
                self.career_store.close()
            except Exception:
                pass
            self.career_store = None
        if self.loadout_store is not None:
            try:
                self.loadout_store.close()
            except Exception:
                pass
            self.loadout_store = None
        try:
            self.server.scheduler.cancel_tasks(self)
        except Exception:
            pass
        for lobby in list(self.lobbies.values()):
            if lobby.state in (STATE_BUYING, STATE_PLAYING):
                self._end_match(lobby, winner=None)
            else:
                for ps in list(lobby.online_players()):
                    self.player_to_lobby.pop(ps.name, None)
                    member = self._get_player(ps.name)
                    if member:
                        self._restore_name_tag(member)
                self.lobbies.pop(lobby.lobby_id, None)
        self._safe_log("info", "[ARCShooterGame] disabled")

    def _lobby_of(self, player_name: str) -> Optional[Lobby]:
        lobby_id = self.player_to_lobby.get(player_name)
        if not lobby_id:
            return None
        return self.lobbies.get(lobby_id)

    def _map_in_use(self, map_id: str, exclude_lobby_id: Optional[str] = None) -> bool:
        for lobby in self.lobbies.values():
            if exclude_lobby_id and lobby.lobby_id == exclude_lobby_id:
                continue
            if lobby.map_id == map_id:
                return True
        return False

    def _playable_maps(self) -> List[Dict[str, Any]]:
        if self.config_store is None:
            return []
        return [
            map_cfg
            for map_cfg in self.config_store.maps.values()
            if has_region(map_cfg) and playable_modes(map_cfg)
        ]

    def _free_playable_maps(self, exclude_lobby_id: Optional[str] = None) -> List[Dict[str, Any]]:
        return [
            map_cfg
            for map_cfg in self._playable_maps()
            if not self._map_in_use(map_cfg["id"], exclude_lobby_id=exclude_lobby_id)
        ]

    def _can_create_lobby(self) -> bool:
        # 大厅数必须 <= 可玩地图数
        return len(self.lobbies) < len(self._playable_maps())

    def _assign_map_for_start(self, lobby: Lobby) -> Tuple[bool, str]:
        """开局时占用空余地图；随机偏好则抽图抽模式。"""
        assert self.config_store is not None
        free = self._free_playable_maps(exclude_lobby_id=lobby.lobby_id)
        if not lobby.prefer_random_map and lobby.map_id and lobby.mode and lobby.map_cfg:
            if self._map_in_use(lobby.map_id, exclude_lobby_id=lobby.lobby_id):
                return False, "busy"
            # 已手选且仍空闲：重新绑定最新配置
            map_cfg = self.config_store.maps.get(lobby.map_id)
            if map_cfg is None or not playable_modes(map_cfg):
                return False, "not_ready"
            ok, reason = lobby.set_map_and_mode(map_cfg, lobby.mode)
            if ok:
                self._merge_ffa_teams(lobby)
            return ok, reason if not ok else "ok"

        if not free:
            return False, "no_free_map"
        map_cfg = random.choice(free)
        modes = playable_modes(map_cfg)
        if not modes:
            return False, "no_free_map"
        if (
            not lobby.prefer_random_mode
            and lobby.mode
            and lobby.mode in modes
        ):
            mode = lobby.mode
        else:
            mode = random.choice(modes)
        ok, reason = lobby.set_map_and_mode(map_cfg, mode)
        if ok:
            self._merge_ffa_teams(lobby)
        return ok, reason if not ok else "ok"

    def _merge_ffa_teams(self, lobby: Lobby) -> None:
        """个人死斗（ffa）：选定模式后把全员并进 A 池。

        为什么必须并：机器人在**大厅阶段**就分好队了——那时模式还没定，
        ``active_mode`` 是空串，走的是"红蓝平衡分队"那条分支。模式定成
        ffa 之后如果不并队，个人死斗会**长得跟团队死斗一模一样**：

          · B 队没有出生点（ffa 的点位全在 A 池），``_tp_to_team_spawn``
            拿不到 spawns 直接 return → 那半边人不会被传送；
          · ``api_lobby_info`` 的"敌人"是按队伍不同算的 → 每个人只把
            一半人当敌人，同队的人反倒成了"队友"，照样不打自己人。

        服主的原话是"怎么看着还是红蓝团队死斗"——根因就在这儿。
        """
        if lobby.active_mode != "ffa":
            return
        moved = 0
        for ps in lobby.players.values():
            if ps.team != TEAM_A:
                ps.team = TEAM_A
                moved += 1
        if moved:
            self._safe_log(
                "info",
                f"[ARCShooterGame] 个人死斗：{moved} 人并入 A 池"
                f"（房间 {lobby.lobby_id}，全员互为敌人）",
            )

    def _get_player(self, name: str) -> Optional[Player]:
        getter = getattr(self.server, "get_player", None)
        if callable(getter):
            try:
                player = getter(name)
                if player is not None:
                    return player
            except Exception:
                pass
        for player in self.server.online_players:
            if player.name == name:
                return player
        return None

    def _player_name(self, player: Player) -> Optional[str]:
        try:
            name = str(getattr(player, "name", "") or "").strip()
            return name or None
        except RuntimeError:
            return None
        except Exception:
            return None

    def _is_valid_player(self, player: Player) -> bool:
        name = self._player_name(player)
        if not name:
            return False
        live = self._get_player(name)
        if live is None:
            return False
        try:
            iv = getattr(live, "is_valid", None)
            if callable(iv):
                return bool(iv())
        except RuntimeError:
            return False
        except Exception:
            pass
        return True

    def _is_op(self, sender: CommandSender) -> bool:
        if not isinstance(sender, Player):
            return True
        return bool(getattr(sender, "is_op", False))

    def _is_console_sender(self, sender: CommandSender) -> bool:
        """这个 sender 是不是服务器控制台本体。

        控制台 sender 是 `server.command_sender` 这一个**单例对象**，而 execute
        转发过来的每次都新建一个包装对象——用对象同一性就能把两者分开。
        """
        try:
            console = getattr(self.server, "command_sender", None)
        except Exception:
            console = None
        return console is not None and sender is console

    def _human_players(self) -> list:
        """在线的**真人**玩家列表。

        判据是 xuid 非空——假人插件的模拟玩家没有 Xbox Live 客户端，xuid 必然是空的
        （枪战插件自己的 `_is_bot_player` 也是同一判据）。
        """
        humans = []
        for online_player in list(getattr(self.server, "online_players", []) or []):
            try:
                xuid = str(getattr(online_player, "xuid", "") or "").strip()
            except Exception:
                xuid = ""
            if xuid:
                humans.append(online_player)
        return humans

    def _sole_human_player(self) -> Optional[Player]:
        """线上**恰好一个**真人时返回他；0 个或多个都返回 None（多真人时无法猜）。"""
        humans = self._human_players()
        if len(humans) == 1:
            return humans[0]
        return None

    def _resolve_player_from_block_sender(self, sender: CommandSender) -> Optional[Player]:
        """命令方块 → 离方块最近的**真人**玩家。

        踏板 + 命令方块的经典玩法：命令方块里**直接写** `gs armory`，插件自己找
        "离方块最近的那个玩家"——这就是 BDS `@p` 的意思，但只算真人（假人没有
        客户端，抢到也看不见界面）。

        坐标拿得到：Endstone 的 `BlockCommandSender` 暴露了 `.block`，`Block`
        又有 `.location`（x/y/z/dimension）。
        反过来，`execute as @p run ...` 转发过来的 sender 是匿名包装（什么都拿不到），
        那种写法只能靠"线上唯一真人"兜底。
        """
        block = getattr(sender, "block", None)
        if block is None:
            return None
        loc = getattr(block, "location", None)
        if loc is None:
            return None
        try:
            block_x = float(loc.x)
            block_y = float(loc.y)
            block_z = float(loc.z)
        except Exception:
            return None
        block_dim = dimension_id_of(loc)
        candidates = []
        for online_player in list(getattr(self.server, "online_players", []) or []):
            try:
                player_loc = getattr(online_player, "location", None)
                if player_loc is None:
                    continue
                if dimension_id_of(player_loc) != block_dim:
                    continue
                distance = (
                    (float(player_loc.x) - block_x) ** 2
                    + (float(player_loc.y) - block_y) ** 2
                    + (float(player_loc.z) - block_z) ** 2
                )
            except Exception:
                continue
            candidates.append((distance, online_player))
        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0])
        for _distance, online_player in candidates:
            if not self._is_bot_player(str(getattr(online_player, "name", "") or "")):
                return online_player
        # 一个真人都没有：退而求其次给最近的假人（总比不执行强）
        return candidates[0][1]

    def _resolve_player_for_command_sender(self, sender: CommandSender) -> Optional[Player]:
        """解析命令背后真正的玩家。

        真实玩家直接返回；命令方块/代理按名字解析在线玩家。

        **execute 转发**（`execute as @p run gs armory`）在 Endstone 0.11.15 之后
        拿不到目标身份：上游 2025-06-22 删掉了 `ProxiedCommandSender`，转发过来的
        sender 变成基类 `CommandSender`，名字是**空串**（实测 `execute as @p run say x`
        在日志里显示成 `[] x`，而控制台直连是 `[Server] x`）。
        这种情况下退一步：线上**只有一个人类玩家**就代他执行；多个真人由调用方提示
        改用 `/gsas <玩家> <命令>` 显式点名。
        """
        if isinstance(sender, Player):
            return sender
        # ① 万一上游把 ProxiedCommandSender 加回来（它带 callee = execute 的目标实体）
        callee = getattr(sender, "callee", None)
        if isinstance(callee, Player):
            return callee
        # ② 命令方块（踏板玩法）：按"离方块最近的真人"执行 = BDS @p 的意思。
        #    这里**直接返回**：命令方块附近没人就是没人，不许再掉到"唯一真人"兜底
        #    ——否则会把界面开给一个离得老远的无关玩家。
        if getattr(sender, "block", None) is not None:
            return self._resolve_player_from_block_sender(sender)
        name = str(getattr(sender, "name", "") or "").strip()
        if "§r" in name:
            name = name.rsplit("§r", 1)[-1]
        name = re.sub(r"§.", "", name).strip()
        if name:
            # ② 命令方块 / 代理 / 控制台（名字是 "Server"）：按名字解析在线玩家
            try:
                resolved = self.server.get_player(name)
                if resolved is not None:
                    return resolved
            except Exception:
                pass
            for online_player in list(getattr(self.server, "online_players", []) or []):
                if str(getattr(online_player, "name", "") or "").strip().lower() == name.lower():
                    return online_player
            # 名字对不上 → 不是 execute 转发，保持旧行为（提示"只能由玩家使用"）
            return None
        # ③ 匿名 sender = execute 转发：控制台本体不算，其余按"唯一真人"兜底
        if self._is_console_sender(sender):
            return None
        return self._sole_human_player()

    def _player_only_message(self, sender: CommandSender) -> str:
        """解析不到玩家时的提示。多真人时给可操作的指引，别只丢一句"只能由玩家使用"。"""
        try:
            name = str(getattr(sender, "name", "") or "").strip()
        except Exception:
            name = ""
        if getattr(sender, "block", None) is not None:
            # 命令方块：附近没找到人（或者只有假人）
            return self._t("CMD_NO_PLAYER_NEARBY")
        if not name and not self._is_console_sender(sender):
            humans = self._human_players()
            if len(humans) > 1:
                return self._t("CMD_AMBIGUOUS_TARGET").format(len(humans))
        return self._t("CMD_PLAYER_ONLY")

    # ---------- commands ----------

    def on_command(self, sender: CommandSender, command: Command, args: list[str]) -> bool:
        if command.name in ("addspawn", "rmspawn"):
            return self._handle_quick_spawn_command(sender, command, args)
        if command.name == "setrange":
            return self._handle_setrange_command(sender, command, args)
        if command.name == "ffaspawn":
            # 顶层命令（带地图 id）：/ffaspawn 炼狱小镇
            if not self._is_op(sender):
                sender.send_message(self._t("CMD_NO_PERMISSION"))
                return True
            self._handle_ffaspawn_command(sender, args[0] if args else "")
            return True
        if command.name == "gsreport":
            # 顶层命令（带参数）：/gsreport start on
            self._handle_report_command(sender, list(args))
            return True
        if command.name == "gsas":
            # 顶层命令（带参数）：/gsas DEVILENMO gs armory
            self._handle_run_as_command(sender, list(args))
            return True
        if command.name != "gs":
            return False
        sub = args[0].lower() if args else ""
        if sub == "reload":
            if not self._is_op(sender):
                sender.send_message(self._t("CMD_NO_PERMISSION"))
                return True
            try:
                assert self.config_store is not None
                self.config_store.reload()
                lang = self.config_store.settings.GetSetting("DEFAULT_LANGUAGE_CODE") or "ZH-CN"
                self.language_manager = LanguageManager(lang)
                for lobby in list(self.lobbies.values()):
                    if lobby.state == STATE_LOBBY:
                        self._sync_lobby_map_cfg_from_store(lobby)
                sender.send_message(self._t("RELOAD_OK"))
            except Exception as e:
                sender.send_message(self._t("RELOAD_FAIL").format(e))
            return True
        if sub == "bake":
            # /gs bake [map_id]：导出地图地形（tickingarea 加载）并烘焙导航网格。
            # 控制台也能用；玩家不带 map_id 会弹选图表单。
            if not self._is_op(sender):
                sender.send_message(self._t("CMD_NO_PERMISSION"))
                return True
            self._handle_nav_bake(sender, args[1] if len(args) > 1 else "")
            return True
        if sub == "nav":
            # /gs nav [map_id]：导航报告（烘焙状态 + 出生点连通性）
            if not self._is_op(sender):
                sender.send_message(self._t("CMD_NO_PERMISSION"))
                return True
            self._handle_nav_report(sender, args[1] if len(args) > 1 else "")
            return True
        if sub == "report":
            # /gs report [start|end|all] [on|off]：群消息（开局播报/终局战报）
            # 开关。控制台也能用。
            self._handle_report_command(sender, args[1:] if len(args) > 1 else [])
            return True
        if sub == "ffaspawn":
            # /gs ffaspawn [map_id]：个人死斗出生点池强制重算（覆盖 a 池）
            # 正常只在第一次给地图创建 ffa 模式时自动算一次；这条命令用于
            # 重算（导航重烘后/点位不满意时）。
            if not self._is_op(sender):
                sender.send_message(self._t("CMD_NO_PERMISSION"))
                return True
            self._handle_ffaspawn_command(sender, args[1] if len(args) > 1 else "")
            return True
        if not isinstance(sender, Player):
            resolved = self._resolve_player_for_command_sender(sender)
            if resolved is None:
                sender.send_message(self._player_only_message(sender))
                return True
            sender = resolved
        # 命令要弹新表单前，先关掉玩家当前打开的表单，否则新表单送不到客户端
        self._close_open_form(sender)
        if sub == "leave":
            self._handle_leave(sender, confirm_match=True)
            return True
        if sub == "quick":
            # 快速开始：给 AI 玩家/急性子真人用——有房就进，没房就开
            # （随机地图+模式）。纯命令路径，不弹任何表单。
            self._handle_quick_join(sender)
            return True
        if sub in ("range", "tp"):
            # 靶场开关：/gs range（不在靶场→进；在靶场→出）
            # 只认 sender 不认"谁敲的命令"——`execute as @s run gs range` 时
            # sender 指向被 as 的那个玩家，所以能替别人调用。
            self._handle_range_command(sender)
            return True
        if sub in ("armory", "arm"):
            # 军械库快捷指令：/gs armory
            self._handle_armory_command(sender)
            return True
        if sub and sub not in ("leave", "quick", "range", "tp", "armory", "arm"):
            sender.send_message(self._t("CMD_UNKNOWN_SUB").format(sub))
            return True
        self._show_root_menu(sender)
        return True

    def _resolve_executing_player(self, sender: CommandSender) -> Optional[Player]:
        """解析"执行者"玩家。

        经 `execute as @s run gs range` 转发时，sender 指向被 as 的那个玩家
        （可能不是 Player 实例，按名字解析在线玩家）。解析不到就回一句提示。
        """
        player = self._resolve_player_for_command_sender(sender)
        if player is None:
            sender.send_message(self._player_only_message(sender))
            return None
        return player

    def _handle_run_as_command(self, sender: CommandSender, args: list[str]) -> None:
        """`/gsas <玩家> <命令>`：以指定玩家的身份执行一条命令。

        Endstone 0.11.15 起 `execute as @p run ...` 转发过来的 sender 拿不到目标身份
        （上游删了 ProxiedCommandSender），插件侧只能"唯一真人就代他执行"。
        线上有多个真人时，用这条命令把身份**显式**点清楚：命令用
        `Player.perform_command` 以**目标玩家**的身份下发，目标插件收到的
        sender 就是那个 Player 本体（`isinstance(sender, Player)` 成立）。
        """
        if len(args) < 2:
            sender.send_message(self._t("GSAS_USAGE"))
            return
        target_name = str(args[0] or "").strip()
        cmd_text = " ".join(str(a) for a in args[1:]).strip()
        if cmd_text.startswith("/"):
            cmd_text = cmd_text[1:].strip()
        if not target_name or not cmd_text:
            sender.send_message(self._t("GSAS_USAGE"))
            return
        if cmd_text.split(" ", 1)[0].lower() == "gsas":
            # 防自递归：/gsas X gsas Y ...
            sender.send_message(self._t("GSAS_RECURSIVE"))
            return
        target = self._get_player(target_name)
        if target is None:
            sender.send_message(self._t("GSAS_NO_TARGET").format(target_name))
            return
        try:
            target.perform_command(cmd_text)
        except Exception as exc:
            sender.send_message(self._t("GSAS_FAIL").format(exc))
            return
        sender.send_message(self._t("GSAS_OK").format(target_name, cmd_text))

    def _handle_armory_command(self, sender: CommandSender) -> None:
        """`/gs armory`：直接打开军械库表单，不用先进主菜单。

        只认 sender 不认"谁敲的命令"：经 `execute as @s run gs armory`
        转发时 sender 指向被 as 的那个玩家，所以能替别人弹表单。
        """
        player = self._resolve_executing_player(sender)
        if player is None:
            return
        # 弹表单前先关掉当前表单，否则新弹窗送不到客户端
        self._close_open_form(player)
        self._show_armory(player)

    def _handle_range_command(self, sender: CommandSender) -> None:
        """`/gs range`：靶场开关，一条指令进出通用。

        不在靶场 → 进靶场（快照随身物品、传送到入口、按配装发测试武器）；
        已在靶场 → 离开靶场（恢复进入前的背包、位置与游戏模式）。

        刻意只认 sender、不认"谁敲的命令"：经 `execute as @s run gs range`
        转发时 sender 指向被 as 的那个玩家，所以命令方块/脚本能替别人调用。
        """
        player = self._resolve_executing_player(sender)
        if player is None:
            return
        # 进/出靶场前先关掉当前表单：靶场菜单、军械库都要靠按钮唤出，
        # 旧表单不关的话新弹窗出不来
        self._close_open_form(player)
        if self._in_range(player):
            self._exit_range(player)
            return
        self._enter_shooting_range(player)

    def _handle_quick_join(self, player: Player, *, quiet: bool = False) -> None:
        """快速开始：立刻加入一个能进的房间；没有就创建一间。

        选择顺序：
          1. 还在等待/倒计时中的房间（凑齐就自动开局）
          2. 进行中的对局（中途加入，自动分队发装备）
          3. 都没有 → 创建新房（随机地图 + 随机模式）

        全程不弹表单——这条路径专门保证**无 UI** 也能用
        （AI 模拟玩家点不了表单；脚本/调度也一样）。
        """
        if self._lobby_of(player.name) is not None:
            player.send_message(self._t("JOIN_FAIL_IN_GAME"))
            return
        pick = None
        for lobby in self.lobbies.values():
            ok, _reason = lobby.can_join()
            if ok and lobby.state in (STATE_LOBBY, STATE_COUNTDOWN):
                pick = lobby
                break
        if pick is None:
            for lobby in self.lobbies.values():
                ok, _reason = lobby.can_join()
                if ok:
                    pick = lobby
                    break
        if pick is not None:
            player.send_message(
                f"§a快速加入房间 {pick.display_name}（{self._lobby_map_label(pick)} · "
                f"{self._lobby_mode_label(pick)}）")
            self._join_lobby(player, pick.lobby_id)
            if not quiet:
                self._quick_autostart(pick)
            return
        if not self._playable_maps():
            player.send_message(self._t("CREATE_LOBBY_NO_MAPS"))
            return
        # AI 群体最多自建一间大厅：已有纯 AI 等待房时，假人 quick 不再
        # 建新房（散进各处的 AI 房会把可玩地图全占掉，真人反而没图开）。
        # 真人 quick 不受限。bake 模式的 api_create_lobby_for_map 也不受限
        # （功能性探图，逐图占位是刻意的）。
        if self._is_bot_player(player.name) and self._bot_only_waiting_lobby_exists():
            player.send_message(self._t("BOT_LOBBY_LIMIT"))
            return
        player.send_message("§a没有可加入的房间，已为你创建新房（随机地图/模式）")
        self._create_lobby(player)
        lobby = self._lobby_of(player.name)
        if lobby is not None and not quiet:
            self._quick_autostart(lobby)

    def _quick_autostart(self, lobby: Lobby) -> None:
        """快速开始路径的自动开局。

        `/gs quick` 的语义就是"马上玩"：等在房间里没人点开始的话，
        房间会一直挂着。人齐（两队都有人）就自动倒计时开局。
        由 quick 进来的玩家已经表达了"立刻开打"的意愿；真人手动
        建的房间维持原样（仍由房主手动开始），只有 quick 触发过加入
        的房间才自动开。
        """
        try:
            if lobby.state != STATE_LOBBY or not lobby.teams_ready_to_start():
                return
            starter = self._get_player(lobby.admin or "")
            if starter is None:
                # 房主不在（比如房主是刚走的假人）——拿任意在线成员顶上
                for ps in lobby.online_players():
                    member = self._get_player(ps.name)
                    if member is not None:
                        starter = member
                        break
            if starter is None:
                return
            self._start_match(starter, lobby)
            self._safe_log("info",
                           f"[ARCShooterGame] quick 房间 {lobby.lobby_id} 人齐自动开局")
        except Exception as exc:
            self._safe_log("warning", f"[ARCShooterGame] quick 自动开局失败: {exc}")

    def api_lobby_info(self, player_name: str) -> Dict[str, Any]:
        """查询某玩家在枪战里的状态（给 AI 假人插件辨敌我用）。

        返回 {"ok", "state", "team", "enemies": [对方队伍玩家名],
        "match_seconds"}。不在房间时 ok=False。队伍名牌平时是隐藏的，
        外部插件没法靠名牌辨队——只能从这里问。
        """
        try:
            name = str(player_name or "")
            lobby = self._lobby_of(name)
            if lobby is None:
                return {"ok": False, "text": "不在房间"}
            ps = lobby.players.get(name)
            my_team = str(getattr(ps, "team", "") or "")
            if lobby.active_mode == "ffa":
                # 个人死斗没有队友：除自己以外全是敌人。
                # （正常路径下 _merge_ffa_teams 已把全员并进 A 池，这里是
                # 兜底——万一有人漏并，也不能让 AI 把同队的人当队友。）
                enemies = [str(p.name) for p in lobby.online_players()
                           if str(p.name) != name]
            else:
                enemies = [str(p.name) for p in lobby.online_players()
                           if str(getattr(p, "team", "")) != my_team]
            return {
                "ok": True,
                "state": lobby.state,
                "team": my_team,
                "enemies": enemies,
                "match_seconds": int(lobby.match_time_seconds or 300),
                "lobby_id": lobby.lobby_id,
                # 地图标识：假人插件用它给"可达点缓存"分桶。
                # 不同地图的坐标区间可能重叠，混用会拿 A 图的"这格能走"
                # 去指导 B 图，把假人导进墙里（2026-11-02）。
                "map_id": str(lobby.map_id or ""),
                "map_name": lobby.display_name,
                "mode": lobby.active_mode,
                # 地图边界 [x1,x2,y1,y2,z1,z2]：假人插件拿它做"地图烘焙"
                # （把整张图能站且能走到的地方预先扫成一张表）。
                # 没有 region 的地图返回 None，烘焙会跳过。
                "bounds": list(region_bounds(lobby.map_cfg))
                if lobby.map_cfg and region_bounds(lobby.map_cfg) else None,
            }
        except Exception as exc:
            return {"ok": False, "text": f"api_lobby_info: {exc}"}

    def api_map_list(self) -> Dict[str, Any]:
        """所有**可玩**地图的 id / 名字 / 边界（给假人插件做地图烘焙用）。

        为什么要暴露：烘焙是"进哪张图就烘哪张"，要主动把**所有图**都烘
        一遍，假人插件得先知道有哪些图、各自的 region 在哪
        （2026-11-03 服主："应该是自动烘焙所有图"）。
        """
        try:
            out: List[Dict[str, Any]] = []
            for map_cfg in self._playable_maps():
                bounds = region_bounds(map_cfg)
                modes = playable_modes(map_cfg)
                out.append({
                    "id": str(map_cfg.get("id") or ""),
                    "name": str(map_cfg.get("display_name")
                                or map_cfg.get("id") or ""),
                    "bounds": list(bounds) if bounds else None,
                    "mode": modes[0] if modes else "",
                })
            return {"ok": True, "maps": out}
        except Exception as exc:
            return {"ok": False, "text": f"api_map_list: {exc}"}

    def api_create_lobby_for_map(self, player: Any, map_id: str) -> Dict[str, Any]:
        """用**指定地图**建一间房并让该玩家加入（地图烘焙专用）。

        和 `_create_lobby` 的区别只有一处：不随机选图，直接指定。
        这样假人插件可以把 8 个假人**分散到不同地图**，一次命令就把所有
        图都烘出来，不用等随机轮换。
        """
        try:
            name = getattr(player, "name", None)
            if not name:
                return {"ok": False, "text": "没有玩家名"}
            if self._lobby_of(name) is not None:
                return {"ok": False, "text": "已经在房间里"}
            target = None
            for map_cfg in self._playable_maps():
                if str(map_cfg.get("id") or "") == str(map_id or ""):
                    target = map_cfg
                    break
            if target is None:
                return {"ok": False, "text": f"地图不存在或不可玩: {map_id}"}
            if not self._can_create_lobby():
                return {"ok": False, "text": "房间数已达上限"}
            modes = playable_modes(target)
            if not modes:
                return {"ok": False, "text": f"地图没有可玩模式: {map_id}"}
            lobby = Lobby(admin=name)
            ok, reason = lobby.set_map_and_mode(target, modes[0])
            if not ok:
                return {"ok": False, "text": f"选图失败: {reason}"}
            self.lobbies[lobby.lobby_id] = lobby
            joined, why = lobby.join(
                name,
                self.config_store.starting_points() if self.config_store else 1000)
            if not joined:
                self.lobbies.pop(lobby.lobby_id, None)
                return {"ok": False, "text": f"加入失败: {why}"}
            self.player_to_lobby[name] = lobby.lobby_id
            try:
                self._apply_team_name_tag(player, lobby)
            except Exception:
                pass
            self._maybe_fill_with_bots(lobby, trigger=player)
            self._notify_lobby_created(lobby)
            return {"ok": True, "lobby_id": lobby.lobby_id,
                    "map_id": str(target.get("id") or "")}
        except Exception as exc:
            return {"ok": False, "text": f"api_create_lobby_for_map: {exc}"}

    def api_lobby_status(self) -> Dict[str, Any]:
        """枪战房间现状（给假人插件的主循环判断用）。

        返回：
            total           现在有几间房
            open            几间还能进（没满）
            running         几间正在打（buying/playing）
            running_lobby_id 其中一间进行中对局的 id（优先给第一个）
        """
        try:
            total = len(self.lobbies)
            open_n = 0
            running = 0
            running_id = ""
            for lobby in self.lobbies.values():
                ok, _reason = lobby.can_join()
                if ok:
                    open_n += 1
                if lobby.state in (STATE_BUYING, STATE_PLAYING):
                    running += 1
                    if not running_id:
                        running_id = lobby.lobby_id
            return {"ok": True, "total": total, "open": open_n,
                    "running": running, "running_lobby_id": running_id}
        except Exception as exc:
            return {"ok": False, "text": f"api_lobby_status: {exc}"}

    def api_autostart(self, lobby_id: str) -> Dict[str, Any]:
        """全假人的房间人齐了就自动开打。

        为什么需要：假人不会去点"开始"按钮。没有这条，
        假人自己建的房间会一直挂在等待状态，直到 LOBBY_TIMEOUT
        （默认 15 分钟）被回收——服上看过去就是"房间建了没人开"。

        房里有**真人**就不动：开局权归房主（他可能还想改地图/配装）。
        """
        try:
            lobby = self.lobbies.get(str(lobby_id or ""))
            if lobby is None:
                return {"ok": False, "text": "房间不在了"}
            if lobby.state != STATE_LOBBY:
                return {"ok": False, "text": "不是等待状态"}
            if not lobby.teams_ready_to_start():
                return {"ok": False, "text": "人还没齐"}
            for ps in lobby.online_players():
                if not self._is_bot_player(ps.name):
                    return {"ok": False, "text": "房里有真人，开局权归房主"}
            starter = self._get_player(lobby.admin or "")
            if starter is None:
                for ps in lobby.online_players():
                    member = self._get_player(ps.name)
                    if member is not None:
                        starter = member
                        break
            if starter is None:
                return {"ok": False, "text": "找不到房主"}
            self._start_match(starter, lobby)
            self._safe_log("info",
                           f"[ARCShooterGame] 全 AI 房间 {lobby.lobby_id} 人齐自动开局")
            return {"ok": True, "text": "已开局"}
        except Exception as exc:
            return {"ok": False, "text": f"api_autostart: {exc}"}

    def _is_bot_player(self, name: str) -> bool:
        """这个名字是不是假人。

        判据是 **xuid 为空**——SimulatedPlayer 没有 Xbox Live 客户端，
        xuid 必然是空的（实测日志里明明白白是 `xuid: ,`）。
        真人的 xuid 非空（离线登录的真人例外，但那本来也分不出）。
        """
        player = self._get_player(str(name or ""))
        if player is None:
            return False
        return not str(getattr(player, "xuid", "") or "").strip()

    def api_leave(self, player: Any) -> Dict[str, Any]:
        """给其他插件调用的离开接口（房间/对局都适用）。主线程调用。"""
        try:
            name = str(getattr(player, "name", "") or "")
            lobby = self._lobby_of(name)
            if lobby is None:
                return {"ok": False, "text": f"{name} 不在任何房间里"}
            self._handle_leave(player, confirm_match=True)
            return {"ok": True, "text": "已离开"}
        except Exception as exc:
            return {"ok": False, "text": f"api_leave: {exc}"}

    def _maybe_fill_with_bots(self, lobby: Lobby, trigger: Player) -> None:
        """真人在等待中的大厅里时，请 arc_fake_player 派 AI 来凑人数。

        只在触发者是**真人**（xuid 非空）且房间还在等待/倒计时时调用；
        假人插件按自己的配置（shooter_fill）决定派不派、派几个。
        派来的 AI 走 quiet 加入——**不抢房主的开局权**（想立刻开打
        就按「快速开始」按钮）。
        """
        try:
            if lobby.state not in (STATE_LOBBY, STATE_COUNTDOWN):
                return
            if not str(getattr(trigger, "xuid", "") or "").strip():
                return          # 假人自己进房不触发（防循环补人）
            pm = getattr(self.server, "plugin_manager", None)
            afp = pm.get_plugin("arc_fake_player") if pm else None
            fill = getattr(afp, "api_fill_shooter", None)
            if not callable(fill):
                return
            # ffa 的 max_per_team 就是总人数上限（pick_join_team 单池），
            # 再 ×2 会按双倍要人——个人死斗房会被塞爆。
            if lobby.active_mode == "ffa":
                max_players = lobby.max_per_team
            else:
                max_players = lobby.max_per_team * 2
            free = max_players - lobby.player_count()
            if free <= 0:
                return
            # 把目标房间告诉假人插件——它们要进的是**这一间**，
            # 不是"随便哪间能进的"。否则多个房间并存时，补位的人
            # 会按 quick 的优先级散进各个等待室，新房间反而没人。
            try:
                fill(free, lobby_id=lobby.lobby_id)
            except TypeError:
                fill(free)          # 老版本假人插件只认一个参数
        except Exception as exc:
            self._safe_log("debug", f"fill_with_bots: {exc}")

    # ---------- 假人调度巡检：配额推送 + 真人房迁移支援 ----------

    def _afp_api(self, api_name: str):
        """拿 arc_fake_player 插件的某个 api（不在/旧版没这接口 → None）。"""
        pm = getattr(self.server, "plugin_manager", None)
        afp = pm.get_plugin("arc_fake_player") if pm else None
        fn = getattr(afp, api_name, None)
        return fn if callable(fn) else None

    def _lobby_has_human(self, lobby: Lobby) -> bool:
        for ps in lobby.online_players():
            if not self._is_bot_player(ps.name):
                return True
        return False

    def _bot_only_waiting_lobby_exists(self) -> bool:
        """是否已有一间"纯 AI 等待房"（全员假人且还在等待/倒计时）。
        有 → 假人 quick 不允许再建新房（AI 群体最多自建一间）。"""
        for lobby in self.lobbies.values():
            if lobby.state not in (STATE_LOBBY, STATE_COUNTDOWN):
                continue
            members = lobby.online_players()
            if members and all(self._is_bot_player(ps.name) for ps in members):
                return True
        return False

    def _bot_balance_tick(self) -> None:
        """假人调度巡检（默认 60s 一轮，20s 任务内自行节流）：
        1) 按地图规模 + 等待大厅数算在线假人配额，推给假人插件；
        2) 真人建的等待大厅缺人 → 请假人插件挪 1 个 AI 过去支援。
        任何一步失败只记日志，绝不影响对局。"""
        try:
            now = time.time()
            interval = (
                self.config_store.bot_balance_interval()
                if self.config_store else 60
            )
            if now < getattr(self, "_bot_balance_at", 0.0):
                return
            self._bot_balance_at = now + max(10, interval)

            waiting = 0
            lobbies_desc: List[Dict[str, Any]] = []
            for lobby in self.lobbies.values():
                is_waiting = lobby.state in (STATE_LOBBY, STATE_COUNTDOWN)
                if is_waiting:
                    waiting += 1
                joinable, _r = lobby.can_join()
                lobbies_desc.append({
                    "lobby_id": lobby.lobby_id,
                    "started_at": lobby.lobby_started_at,
                    "has_human": self._lobby_has_human(lobby),
                    "waiting": is_waiting,
                    "joinable": joinable,
                    "ready": lobby.teams_ready_to_start(),
                })

            # 1) 配额推送（旧版假人插件没这接口 → 静默跳过）
            if self.config_store is not None:
                quota = compute_bot_online_quota(
                    waiting,
                    len(self._playable_maps()),
                    base=self.config_store.bot_online_base(),
                    per_lobby=self.config_store.bot_online_per_lobby(),
                    hard_max=self.config_store.bot_online_max(),
                )
                quota_api = self._afp_api("api_shooter_online_quota")
                if quota_api is not None:
                    try:
                        quota_api(quota)
                    except Exception as exc:
                        self._safe_log("debug", f"bot quota push: {exc}")

            # 2) 迁移支援：每轮最多挪 1 个
            target_id = pick_assist_lobby(lobbies_desc)
            if target_id is None:
                return
            lobby = self.lobbies.get(target_id)
            if lobby is None:
                return
            assist = self._afp_api("api_shooter_assist")
            if assist is None:
                return
            try:
                result = assist(target_id)
            except Exception as exc:
                self._safe_log("debug", f"bot assist call: {exc}")
                return
            if not (isinstance(result, dict) and result.get("ok")):
                return
            moved = result.get("name") or ""
            self._safe_log(
                "info",
                f"[ARCShooterGame] 假人调度：{moved or '一名 AI'} 已支援大厅 "
                f"{target_id}（真人 {lobby.player_count() - 1 if moved else lobby.player_count()} 人等待）",
            )
            # 挪完人齐了 → 提醒房主可以开局（开局权仍归房主，不代按）
            if lobby.teams_ready_to_start():
                admin = self._get_player(lobby.admin or "")
                if admin is not None:
                    admin.send_message(self._t("BOT_ASSIST_READY"))
        except Exception as exc:
            self._safe_log("debug", f"bot_balance_tick: {exc}")

    # ==================================================================
    # 导航网格：命令 / 表单 / API（nav/ 子系统）
    # ==================================================================

    def _handle_nav_bake(self, sender: CommandSender, map_id: str) -> None:
        if not map_id:
            if isinstance(sender, Player):
                self._show_nav_bake_form(sender)
            else:
                ids = ", ".join(self._nav_map_ids()) or "（无带区域的地图）"
                sender.send_message(self._t("NAV_USAGE_CONSOLE").format(ids))
            return
        if map_id not in (self.config_store.maps if self.config_store else {}):
            sender.send_message(self._t("NAV_MAP_NOT_FOUND").format(map_id))
            return
        self._nav_start_export(map_id, [str(getattr(sender, "name", "") or "")])

    def _nav_map_ids(self) -> List[str]:
        if not self.config_store:
            return []
        return [m.get("id") for m in self.config_store.maps.values()
                if m.get("id") and has_region(m)]

    def _show_nav_bake_form(self, player: Player) -> None:
        if not self._is_op(player):
            player.send_message(self._t("CMD_NO_PERMISSION"))
            return
        form = ActionForm(title=self._t("NAV_BAKE_TITLE"),
                          content=self._t("NAV_BAKE_BODY"))
        for mid in self._nav_map_ids():
            cfg = (self.config_store.maps or {}).get(mid, {})
            label = self._t("NAV_BAKE_MAP_BTN").format(
                cfg.get("display_name") or mid, mid)
            form.add_button(label, on_click=lambda sender, m=mid: self._nav_start_export(
                m, [str(getattr(sender, "name", "") or "")]))
        form.add_button(self._t("BACK"),
                        on_click=lambda sender: self._show_config_maps(sender))
        self._send_form(player, form)

    def _nav_start_export(self, map_id: str, notify: List[str]) -> None:
        assert self.config_store is not None
        map_cfg = self.config_store.maps.get(map_id)
        if map_cfg is None:
            self._nav_say(notify, self._t("NAV_MAP_NOT_FOUND").format(map_id))
            return
        bounds = region_bounds(map_cfg)
        if bounds is None:
            self._nav_say(notify, self._t("NAV_NO_REGION").format(map_id))
            return
        if self._map_in_use(map_id):
            self._nav_say(notify, self._t("NAV_MAP_BUSY").format(map_id))
            return
        dim = self._nav_dimension(str(map_cfg.get("dimension") or "overworld"))
        if dim is None:
            self._nav_say(notify, self._t("NAV_NO_DIMENSION").format(map_id))
            return
        if self._nav_exporter is None:
            self._nav_exporter = TickingAreaMapExporter(
                self, _nav_data_dir(self), on_done=self._nav_export_done)
        y_below = self._nav_setting_int("NAV_Y_PAD_BELOW", 12)
        y_above = self._nav_setting_int("NAV_Y_PAD_ABOVE", 8)
        ok = self._nav_exporter.start(
            map_id, str(map_cfg.get("display_name") or map_id), dim,
            list(bounds), y_pad_below=y_below, y_pad_above=y_above)
        if not ok:
            self._nav_say(notify, self._t("NAV_START_FAIL").format(map_id))
            return
        self._nav_notify = [n for n in notify if n]
        self._nav_export_started = time.time()
        try:
            self._nav_export_task = self.server.scheduler.run_task(
                self, self._nav_export_tick, delay=5, period=5)
        except Exception as e:
            self._safe_log("error", f"[ARCShooterGame] nav export task: {e}")
        self._nav_say(notify, self._t("NAV_BAKE_STARTED").format(
            map_cfg.get("display_name") or map_id))

    def _nav_export_tick(self) -> None:
        if self._nav_exporter is None:
            return
        try:
            st = self._nav_exporter.tick()
            if st is None or not st.get("done"):
                return
        except Exception:
            self._safe_log("warning",
                           f"[ARCShooterGame] nav export tick:\n{traceback.format_exc()}")
            return
        # done —— 收尾由 on_done 回调处理（bake + 播报），这里只撤任务
        self._nav_stop_task()

    def _nav_stop_task(self) -> None:
        if self._nav_export_task is not None:
            try:
                self.server.scheduler.cancel_task(self._nav_export_task)
            except Exception:
                pass
            self._nav_export_task = None

    def _nav_export_done(self, map_id: str, ok: bool, detail: str) -> None:
        notify = list(self._nav_notify)
        self._nav_stop_task()
        if not ok:
            self._nav_say(notify, self._t("NAV_EXPORT_FAIL").format(detail))
            return
        try:
            nav = self.nav.bake(map_id, force=True) if self.nav else None
        except Exception as e:
            self._nav_say(notify, self._t("NAV_EXPORT_FAIL").format(e))
            return
        if nav is None:
            return
        st = nav.stats
        self._nav_say(notify, self._t("NAV_BAKE_DONE").format(
            map_id,
            st.get("standables", 0), st.get("edges", 0),
            st.get("components", 0), st.get("biggest_component_pct", 0)))

    def _nav_say(self, names: List[str], msg: str) -> None:
        for name in names:
            try:
                p = self._get_player(str(name))
                if p is not None:
                    p.send_message(msg)
            except Exception:
                pass

    def _nav_setting_int(self, key: str, default: int) -> int:
        try:
            assert self.config_store is not None
            v = self.config_store.settings.GetSettingInt(key)
            return default if v is None else int(v)
        except Exception:
            return default

    def _nav_rule_int(self, key: str, default: int) -> int:
        """读导航连通性规则的整数；没配过就把默认值写回 settings.yml。

        写回去是有意的：settings.yml 里能直接看到"现在生效的落差上限
        是多少"，改完重启自动重烘——不用翻代码猜。
        """
        try:
            assert self.config_store is not None
            raw = self.config_store.settings.GetSetting(key)
            if raw is None or str(raw).strip() == "":
                self.config_store.settings.SetSetting(key, default)
                return default
            return int(float(raw))
        except Exception:
            return default

    def _nav_dimension(self, dimension_str: str):
        """维度字符串 → Dimension 对象（get_block_at 要用）。"""
        name = str(dimension_str or "overworld").replace("minecraft:", "")
        for cand in (name, f"minecraft:{name}"):
            try:
                dim = self.server.get_dimension(cand)
                if dim is not None:
                    return dim
            except Exception:
                continue
        return None

    def _nav_spawn_list(self, map_cfg: Dict[str, Any]) -> List[Tuple[str, float, float, float]]:
        """全模式双队出生点拍平成 [(名字, x, y, z), ...]。"""
        out: List[Tuple[str, float, float, float]] = []
        for mode_cfg in map_cfg.get("modes") or []:
            mode = str(mode_cfg.get("mode") or "?")
            teams = mode_cfg.get("teams") or {}
            for team_key, team in teams.items():
                for i, sp in enumerate(team.get("spawns") or []):
                    try:
                        out.append((f"{mode}/{team_key}/{i + 1}",
                                    float(sp.get("x", 0)), float(sp.get("y", 0)),
                                    float(sp.get("z", 0))))
                    except (TypeError, ValueError):
                        continue
        return out

    def _handle_nav_report(self, sender: CommandSender, map_id: str) -> None:
        assert self.config_store is not None
        ids = [map_id] if map_id else self._nav_map_ids()
        if not ids:
            sender.send_message(self._t("NAV_NO_MAPS"))
            return
        for mid in ids:
            cfg = self.config_store.maps.get(mid)
            if cfg is None:
                sender.send_message(self._t("NAV_MAP_NOT_FOUND").format(mid))
                continue
            st = self.nav.status(mid) if self.nav else {"maps": []}
            info = next((m for m in st.get("maps", [])
                         if m.get("map_id") == mid), None)
            sender.send_message(self._t("NAV_REPORT_HEAD").format(
                cfg.get("display_name") or mid, mid,
                (info or {}).get("state", self._t("NAV_NO_DATA"))))
            spawns = self._nav_spawn_list(cfg)
            if spawns and self.nav:
                res = self.nav.spawn_check(mid, spawns)
                sender.send_message(self._t("NAV_SPAWN_SUMMARY").format(res["text"]))
                for line in res.get("detail", [])[:12]:
                    sender.send_message(f"§7  {line}")
                if res.get("oneway"):
                    sender.send_message(self._t("NAV_SPAWN_ONEWAY").format(
                        ", ".join(f"{a}→{b}" for a, b, _v in res["oneway"][:6])))
                if res.get("unreachable"):
                    sender.send_message(self._t("NAV_SPAWN_UNREACHABLE").format(
                        ", ".join(f"{a}→{b}" for a, b in res["unreachable"][:6])))
            elif not spawns:
                sender.send_message(self._t("NAV_NO_SPAWNS"))

    def _nav_map_ticking_areas(self) -> None:
        """每张图的 region 挂常加载区块（重启后由这里重建，命令加的不持久）。

        一张图尽量一个矩形（≤96×96 切块，配合 BDS 的 10 个区域上限：
        harbor 1 + 炼狱小镇 4 + 假人自带 2 ≈ 7）。y 取 region 的一层薄带——
        tickingarea 只认 xz 范围，y 给两端点即可。
        """
        if not self.config_store:
            return
        added = 0
        for map_cfg in self.config_store.maps.values():
            mid = str(map_cfg.get("id") or "")
            bounds = region_bounds(map_cfg)
            if not mid or bounds is None:
                continue
            x1, x2, _y1, _y2, z1, z2 = [int(v) for v in bounds]
            safe = "".join(ch for ch in mid if ch.isascii() and ch.isalnum())[:16] or "map"
            from endstone_arc_shooter_game.nav.exporter import split_tiles
            # ≤98×98/块（6×6=36 区块，100 区块上限内；圆形上限 4 区块装不下
            # 战场，用中心覆盖的矩形网格代替）。炼狱小镇 194×190 → 2×2=4 块。
            for i, t in enumerate(split_tiles(x1, x2, z1, z2, 98)[:6]):
                cmd = (f"tickingarea add {t['x1']} 64 {t['z1']} "
                       f"{t['x2']} 64 {t['z2']} arena_{safe}_{i}")
                try:
                    self.server.dispatch_command(self.server.command_sender, cmd)
                    added += 1
                except Exception as e:
                    self._safe_log("warning", f"战场常加载失败 [{cmd}]: {e}")
        if added:
            self._safe_log("info", f"[ARCShooterGame] 战场常加载已建立 {added} 块")

    def api_request_path(self, map_id: Optional[str], start, goal,
                         requester: str = "") -> Dict[str, Any]:
        """给其他插件（AI 假人）调用的烘焙导航寻路。

        主线程调用。``map_id`` 传空串/None 时按起点坐标自动定位地图。
        start/goal 接受 (x, y, z) 或 (x, y, z, dimension)。
        ``requester`` 是发起请求的假人名（路径多样性：拥堵热度按请求者
        记名，自己的热度对自己不可见，只挡别人）。
        返回 {"ok", "text", "path": [[x,y,z], ...]}（不可达时 path 空）。
        """
        try:
            if self.nav is None:
                return {"ok": False, "text": "api_request_path: nav 未初始化", "path": []}
            mid = str(map_id or "")
            if not mid:
                assert self.config_store is not None
                dim = normalize_dimension_name(
                    start[3] if len(tuple(start)) > 3 else "overworld")
                hits = find_maps_at_point(self.config_store.maps,
                                          float(start[0]), float(start[1]),
                                          float(start[2]), dim)
                mid = next((str(h.get("id")) for h in hits
                            if self.nav.has_blocks(str(h.get("id")))), "")
                if not mid:
                    if hits:
                        return {"ok": False,
                                "text": "api_request_path: 起点所在地图没有 blocks-v1 地形数据"
                                        f"（先 /gs bake {hits[0].get('id')}）",
                                "path": []}
                    return {"ok": False,
                            "text": "api_request_path: 起点 "
                                    f"({float(start[0]):.0f},{float(start[1]):.0f},"
                                    f"{float(start[2]):.0f}) 不在任何已导出的地图里"
                                    f"（维度 {dim}）",
                            "path": []}
            return self.nav.query(mid, start, goal, requester)
        except Exception as exc:
            return {"ok": False, "text": f"api_request_path: {exc}", "path": []}

    def api_nav_status(self, map_id: Optional[str] = None) -> Dict[str, Any]:
        """烘焙状态与统计（api_* 约定）。"""
        try:
            if self.nav is None:
                return {"ok": False, "text": "api_nav_status: nav 未初始化", "maps": []}
            return self.nav.status(map_id)
        except Exception as exc:
            return {"ok": False, "text": f"api_nav_status: {exc}", "maps": []}

    def api_bake_nav(self, map_id: str) -> Dict[str, Any]:
        """用已有 blocks-v1 地形（内置基线或上次导出）烘焙导航网格。主线程。"""
        try:
            if self.nav is None:
                return {"ok": False, "text": "api_bake_nav: nav 未初始化"}
            nav = self.nav.bake(str(map_id), force=True)
            return {"ok": True, "text": f"{map_id}: {nav.stats}", "stats": nav.stats}
        except Exception as exc:
            return {"ok": False, "text": f"api_bake_nav: {exc}"}

    def api_export_map(self, map_id: str) -> Dict[str, Any]:
        """程序化触发地图导出（同 /gs bake）。异步执行，完成看日志。"""
        try:
            assert self.config_store is not None
            if map_id not in self.config_store.maps:
                return {"ok": False, "text": f"api_export_map: 地图 {map_id} 不存在"}
            self._nav_start_export(str(map_id), [])
            return {"ok": True, "text": f"地图 {map_id} 导出已开始"}
        except Exception as exc:
            return {"ok": False, "text": f"api_export_map: {exc}"}

    def api_record_kill(self, killer_name: str, victim_name: str) -> Dict[str, Any]:
        """给其他插件（假人桥接包）调用的击杀记录接口。

        假人 fireSimShot 走自定义扣血不触发引擎 EntityDamageEvent，
        on_player_death 拿不到 damage_source 里的击杀者——这条 API 让
        桥接包在击杀发生时主动上报，走和引擎事件同一条结算链路
        （apply_player_kill：比分/KD/金币/友伤判定/击杀播报）。
        主线程调用。
        """
        try:
            killer_name = str(killer_name or "")
            victim_name = str(victim_name or "")
            if not killer_name or not victim_name:
                return {"ok": False, "text": "api_record_kill: 名字为空"}
            lobby = self._lobby_of(victim_name)
            if lobby is None or lobby.state not in (STATE_BUYING, STATE_PLAYING):
                return {"ok": False, "text": f"api_record_kill: {victim_name} 不在对局"}
            if self._lobby_of(killer_name) is not lobby:
                return {"ok": False, "text": f"api_record_kill: {killer_name} 不在同房间"}
            # 记 damage_log（助攻/TK 判定靠它）
            self._last_attacker[victim_name] = (killer_name, time.time())
            self._damage_log.setdefault(victim_name, {})[killer_name] = time.time()
            self._kill_recorded[victim_name] = time.time()  # 防双记
            result = lobby.apply_player_kill(
                killer_name, victim_name, self.config_store.kill_reward())
            if result:
                killer = self._get_player(killer_name)
                if killer:
                    if result["friendly"]:
                        killer.send_message(self._t("KILL_FRIENDLY_FIRE").format(victim_name))
                    else:
                        killer.send_message(self._t("KILL_MSG").format(victim_name))
                        try:
                            money = int(result.get("reward", 0))
                            if money > 0:
                                killer.send_message(
                                    f"§6+{money} 弧光币（击杀 {victim_name}）")
                        except Exception:
                            pass
            return {"ok": True, "text": f"击杀已记录：{killer_name} → {victim_name}",
                    "result": result}
        except Exception as exc:
            return {"ok": False, "text": f"api_record_kill: {exc}"}

    def api_quick_join(self, player: Any, quiet: bool = False,
                       lobby_id: str = "") -> Dict[str, Any]:
        """给其他插件（如 AI 假人插件）调用的快速开始接口。

        在**主线程**调用，传在线 Player 对象。返回 {"ok": bool, "text": str,
        "lobby_id": str, "created": bool}。

        ``lobby_id`` 不为空时**只**进这一个房间：塞不下就失败，
        绝不退而求其次去建新房——"全部假人补位到某个房间"要的是
        "进不去就进不去"，而不是每个塞不下的假人各自开一间房。
        """
        try:
            name = str(getattr(player, "name", "") or "")
            if not name:
                return {"ok": False, "text": "player 无效"}
            if self._get_player(name) is None:
                return {"ok": False, "text": f"{name} 不在线"}
            if lobby_id:
                lobby = self.lobbies.get(str(lobby_id))
                if lobby is None:
                    return {"ok": False, "text": "指定的房间不在了"}
                ok, _reason = lobby.can_join()
                if not ok:
                    return {"ok": False, "text": "指定房间已满"}
                player.send_message(
                    f"§a快速加入房间 {lobby.display_name}"
                    f"（{self._lobby_map_label(lobby)} · "
                    f"{self._lobby_mode_label(lobby)}）")
                self._join_lobby(player, lobby.lobby_id)
                if not quiet:
                    self._quick_autostart(lobby)
                return {"ok": True,
                        "text": f"已进入房间 {lobby.display_name}",
                        "lobby_id": lobby.lobby_id,
                        "created": False}
            before = len(self.lobbies)
            self._handle_quick_join(player, quiet=quiet)
            lobby = self._lobby_of(name)
            if lobby is None:
                return {"ok": False, "text": "加入失败（没有可用地图或房间已满）"}
            return {"ok": True,
                    "text": f"已进入房间 {lobby.display_name} "
                            f"({self._lobby_map_label(lobby)} · "
                            f"{self._lobby_mode_label(lobby)})",
                    "lobby_id": lobby.lobby_id,
                    "created": len(self.lobbies) > before}
        except Exception as exc:
            return {"ok": False, "text": f"api_quick_join: {exc}"}

    # ---------- events ----------

    @event_handler
    def on_player_join(self, event: PlayerJoinEvent):
        player = event.player
        if self._lobby_of(player.name) is not None:
            return
        snap = self.backups.get(player.name) or load_snapshot_disk(player.name)
        if snap:
            self.backups[player.name] = snap
            self._restore_player(player)
            player.send_message(self._t("BACKUP_RECOVERED"))

    @event_handler
    def on_player_quit(self, event: PlayerQuitEvent):
        player = event.player
        # 靶场玩家退线：丢弃会话状态即可，快照在磁盘上，重进服时 on_player_join 自动恢复
        self.range_players.pop(player.name, None)
        lobby = self._lobby_of(player.name)
        if lobby is not None:
            if lobby.state in (STATE_LOBBY, STATE_COUNTDOWN):
                self._leave_lobby(player, lobby, schedule_menu=False)
            elif lobby.state in (STATE_BUYING, STATE_PLAYING):
                self._leave_match(player, lobby)
        if player.name in self._pending_restore:
            self._restore_player(player, force=True)

    @event_handler
    def on_actor_damage(self, event: ActorDamageEvent):
        victim = getattr(event, "actor", None)
        victim_name = _actor_player_name(victim)
        if not victim_name:
            return
        if victim_name in self.range_players:
            # 靶场玩家免伤：测试开火不致死，避免破坏进靶场前的快照
            if hasattr(event, "is_cancelled"):
                event.is_cancelled = True
            return
        lobby = self._lobby_of(victim_name)
        if lobby is None or lobby.state not in (STATE_BUYING, STATE_PLAYING):
            return
        if lobby.state == STATE_BUYING or self._is_spawn_protected(victim_name):
            if hasattr(event, "is_cancelled"):
                event.is_cancelled = True
            return
        killer_name = self._killer_name_from_source(getattr(event, "damage_source", None))
        if killer_name and killer_name != victim_name and self._lobby_of(killer_name) is lobby:
            now = time.time()
            self._last_attacker[victim_name] = (killer_name, now)
            self._damage_log.setdefault(victim_name, {})[killer_name] = now
            if lobby.state == STATE_PLAYING:
                killer_ps = lobby.players.get(killer_name)
                victim_ps = lobby.players.get(victim_name)
                # 个人死斗没有队友：所有人都算敌人，不弹误伤提示
                if (
                    lobby.active_mode != "ffa"
                    and killer_ps is not None
                    and victim_ps is not None
                    and killer_ps.team == victim_ps.team
                ):
                    self._warn_friendly_fire(killer_name, now)

    def _warn_friendly_fire(self, attacker_name: str, now: float) -> None:
        last = float(self._ff_warn_at.get(attacker_name, 0) or 0)
        if now - last < 0.75:
            return
        self._ff_warn_at[attacker_name] = now
        attacker = self._get_player(attacker_name)
        if attacker is None:
            return
        self._send_popup(attacker, self._t("FRIENDLY_FIRE_POPUP"))

    @event_handler
    def on_player_death(self, event: PlayerDeathEvent):
        victim = getattr(event, "player", None) or getattr(event, "actor", None)
        if victim is None:
            return
        victim_name = getattr(victim, "name", None)
        if not victim_name:
            return
        lobby = self._lobby_of(victim_name)
        if lobby is None or lobby.state not in (STATE_BUYING, STATE_PLAYING):
            return
        if hasattr(event, "keep_inventory"):
            event.keep_inventory = True
        drops = getattr(event, "drops", None)
        if drops is not None:
            try:
                event.drops = []
            except Exception:
                try:
                    drops.clear()
                except Exception:
                    pass
        recorded_at = self._kill_recorded.pop(victim_name, None)
        if recorded_at is not None and time.time() - recorded_at <= 3.0:
            killer_name = None  # api_record_kill 已计过，防双记
        else:
            killer_name = self._killer_name_from_source(getattr(event, "damage_source", None))
            if not killer_name:
                last = self._last_attacker.get(victim_name)
                if last and time.time() - last[1] <= 12:
                    killer_name = last[0]
        if killer_name == victim_name:
            killer_name = None
        ps = lobby.players.get(victim_name)
        if killer_name and self._lobby_of(killer_name) is lobby:
            result = lobby.apply_player_kill(killer_name, victim_name, self.config_store.kill_reward())
            if result:
                killer = self._get_player(killer_name)
                if killer:
                    if result["friendly"]:
                        killer.send_message(self._t("KILL_TEAM").format(victim_name))
                    else:
                        killer.send_message(
                            self._t("KILL_ENEMY").format(victim_name, result["reward"], result["killer_points"])
                        )
                        self._send_kill_toast(killer, victim_name)
                victim_player = self._get_player(victim_name)
                if victim_player:
                    victim_player.send_message(self._t("PLAYER_KILLED").format(killer_name or "未知"))
                self._credit_assists_and_tk(lobby, victim_name, killer_name)
                if result["friendly"]:
                    self._record_career_combat(killer_name, victim_name, friendly=True)
                else:
                    weapon_id = None
                    if killer is not None:
                        weapon_id = self._resolve_kill_weapon_id(
                            killer, lobby.players.get(killer_name)
                        )
                    self._record_career_combat(
                        killer_name,
                        victim_name,
                        weapon_id=weapon_id,
                        friendly=False,
                    )
                self._broadcast_death_feed(
                    lobby,
                    victim_name,
                    killer_name,
                    friendly=bool(result.get("friendly")),
                )
                if result["winner"]:
                    self._damage_log.pop(victim_name, None)
                    self._last_attacker.pop(victim_name, None)
                    self._end_match(lobby, result["winner"])
                    return
        elif ps is not None:
            ps.deaths += 1
            self._record_career_death(victim_name)
            self._broadcast_death_feed(lobby, victim_name, None, friendly=False)
        self._damage_log.pop(victim_name, None)
        self._last_attacker.pop(victim_name, None)

    @event_handler
    def on_player_respawn(self, event: PlayerRespawnEvent):
        player = event.player
        if player.name in self._pending_restore:
            name = self._player_name(player)
            if name:
                try:
                    self.server.scheduler.run_task(
                        self, lambda n=name: self._restore_player_by_name(n, force=True), delay=1
                    )
                except Exception:
                    if self._is_valid_player(player):
                        self._restore_player(player, force=True)
            return
        lobby = self._lobby_of(player.name)
        if lobby is None or lobby.state not in (STATE_BUYING, STATE_PLAYING):
            return
        name = self._player_name(player)
        if not name:
            return
        lobby_id = lobby.lobby_id
        try:
            self.server.scheduler.run_task(
                self,
                lambda n=name, lid=lobby_id: self._respawn_in_match_by_name(n, lid),
                delay=1,
            )
        except Exception:
            self._respawn_in_match(player, lobby)
            self._apply_team_name_tag(player, lobby)

    @event_handler(priority=EventPriority.LOW)
    def on_player_interact(self, event: PlayerInteractEvent):
        player = getattr(event, "player", None)
        if player is None:
            return
        if self._hand_item_id(player) != ARC_COIN_ITEM:
            return
        if hasattr(event, "is_cancelled"):
            event.is_cancelled = True
        if self._in_range(player):
            self._try_open_range_menu(player)
            return
        self._try_open_shop(player)

    @event_handler
    def on_player_item_consume(self, event: PlayerItemConsumeEvent):
        player = getattr(event, "player", None)
        if player is None:
            return
        item = getattr(event, "item", None)
        item_type = getattr(getattr(item, "type", None), "id", None) or str(getattr(item, "type", "") or "")
        if str(item_type) != ARC_COIN_ITEM:
            return
        if hasattr(event, "is_cancelled"):
            event.is_cancelled = True
        if self._in_range(player):
            self._try_open_range_menu(player)
            return
        self._try_open_shop(player)

    @event_handler
    def on_player_drop_item(self, event: PlayerDropItemEvent):
        player = getattr(event, "player", None)
        if player is None:
            return
        lobby = self._lobby_of(player.name)
        if lobby is not None and lobby.state in (STATE_BUYING, STATE_PLAYING):
            event.is_cancelled = True

    # ---------- tick ----------

    def _on_tick(self) -> None:
        try:
            now = time.time()
            timeout = self.config_store.lobby_timeout() if self.config_store else 900
            for lobby in list(self.lobbies.values()):
                if lobby.state == STATE_LOBBY and lobby.lobby_timed_out(timeout, now):
                    self._dissolve_lobby(lobby, timeout=True)
                    continue
                if lobby.state == STATE_COUNTDOWN:
                    self._tick_start_countdown(lobby, now)
                    continue
                if lobby.state == STATE_BUYING and lobby.buy_remaining(now) <= 0:
                    self._enter_playing(lobby, now)
                if lobby.state == STATE_PLAYING:
                    self._tick_match_end_warnings(lobby, now)
                    if lobby.match_timed_out(now):
                        self._end_match(lobby, lobby.winner_by_score(), timed_out=True)
                        continue
                if lobby.state in (STATE_BUYING, STATE_PLAYING):
                    self._send_score_tips(lobby, now)
                    self._enforce_region(lobby)
            if self.range_players:
                self._enforce_shooting_range()
        except Exception as e:
            self._safe_log("error", f"[ARCShooterGame] tick error: {e}\n{traceback.format_exc()}")

    def _on_fast_tick(self) -> None:
        try:
            self._expire_purchase_windows()
            for lobby in list(self.lobbies.values()):
                # 注：2026-09-05 取消 _enforce_preparation_freeze（让玩家准备时间自由跑）
                if lobby.state in (STATE_BUYING, STATE_PLAYING, STATE_COUNTDOWN, STATE_LOBBY):
                    self._update_sprint_name_tags(lobby)
        except Exception as e:
            self._safe_log("error", f"[ARCShooterGame] fast tick error: {e}\n{traceback.format_exc()}")

    def _enforce_region(self, lobby: Lobby) -> None:
        if lobby.map_cfg is None:
            return
        dim = str(lobby.map_cfg.get("dimension") or "overworld")
        for ps in lobby.online_players():
            player = self._get_player(ps.name)
            if player is None:
                continue
            loc = player.location
            if normalize_dimension_name(dimension_id_of(loc)) != normalize_dimension_name(dim):
                self._tp_to_team_spawn(player, lobby)
                player.send_message(self._t("REGION_PULLBACK"))
                continue
            if not point_in_region(lobby.map_cfg, float(loc.x), float(loc.y), float(loc.z)):
                self._tp_to_team_spawn(player, lobby)
                player.send_message(self._t("REGION_PULLBACK"))

    def _send_score_tips(self, lobby: Lobby, now: float) -> None:
        remain = int(math.ceil(lobby.buy_remaining(now))) if lobby.state == STATE_BUYING else 0
        for ps in lobby.online_players():
            player = self._get_player(ps.name)
            if player is None:
                continue
            a_name = self._score_tip_team_name(lobby, TEAM_A, ps.team)
            b_name = self._score_tip_team_name(lobby, TEAM_B, ps.team)
            if lobby.state == STATE_BUYING:
                msg = self._t("BUY_TIME_TIP").format(remain, a_name, lobby.score_a, lobby.score_b, b_name, ps.points)
            else:
                match_remain = int(math.ceil(lobby.match_remaining(now)))
                strategy = self._acquire_strategy(lobby)
                protect_remain = self._spawn_protect_remaining(ps.name)
                if protect_remain > 0:
                    tip_key = (
                        "PLAYING_TIP_PURCHASE_ARMORY"
                        if not strategy.uses_shop
                        else "PLAYING_TIP_PURCHASE"
                    )
                    msg = self._t(tip_key).format(
                        match_remain,
                        a_name,
                        lobby.score_a,
                        lobby.score_b,
                        b_name,
                        ps.points,
                        protect_remain,
                    )
                else:
                    tip_key = "PLAYING_TIP_ARMORY" if not strategy.uses_shop else "PLAYING_TIP"
                    msg = self._t(tip_key).format(
                        match_remain, a_name, lobby.score_a, lobby.score_b, b_name, ps.points
                    )
            if hasattr(player, "send_tip"):
                try:
                    player.send_tip(msg)
                    continue
                except Exception:
                    pass
            if hasattr(player, "send_popup"):
                try:
                    player.send_popup(msg)
                except Exception:
                    pass

    # ---------- lobby flow ----------

    def _create_lobby(self, player: Player) -> None:
        if self._lobby_of(player.name) is not None:
            player.send_message(self._t("JOIN_FAIL_IN_GAME"))
            return
        if self._in_range(player):
            player.send_message(self._t("RANGE_LEAVE_FIRST"))
            return
        if not self._playable_maps():
            player.send_message(self._t("CREATE_LOBBY_NO_MAPS"))
            return
        if not self._can_create_lobby():
            player.send_message(
                self._t("CREATE_LOBBY_FULL").format(len(self.lobbies), len(self._playable_maps()))
            )
            return
        lobby = Lobby(admin=player.name)
        lobby.set_prefer_random(map_=True, mode=True)
        self.lobbies[lobby.lobby_id] = lobby
        ok, reason = lobby.join(player.name, self.config_store.starting_points() if self.config_store else 1000)
        if not ok:
            self.lobbies.pop(lobby.lobby_id, None)
            player.send_message(self._t("JOIN_FAIL_FULL"))
            return
        self.player_to_lobby[player.name] = lobby.lobby_id
        self._notify(player, self._t("JOIN_OK_ADMIN"))
        self._apply_team_name_tag(player, lobby)
        self._broadcast_server(
            self._t("LOBBY_CREATED_BROADCAST").format(
                player.name,
                self._lobby_map_label(lobby),
                self._lobby_mode_label(lobby),
            )
        )
        self._refresh_lobby_menus(lobby)
        # 建房也要补位：原先只在"真人加入已有房间"时补，而建房走的是
        # `Lobby.join()` 不是 `_join_lobby()`，钩子漏掉了——结果就是
        # "真人建了房，房间一直空着没人来"。
        self._maybe_fill_with_bots(lobby, trigger=player)
        # 假人插件 3.10.0 起是事件驱动：没有轮询心跳了。除了"真人触发"
        # 那一路，还得在**每次建房**时主动通知一次——尤其是假人自己建
        # 的房（`_maybe_fill_with_bots` 会跳过假人触发以防循环补人），
        # 不通知的话那间房永远只有它自己一个。
        self._notify_lobby_created(lobby)

    def _notify_lobby_created(self, lobby: Lobby) -> None:
        """大厅建成 → 通知假人插件往这一间补位。

        为什么不只靠 `_maybe_fill_with_bots`：那个钩子只在**真人**触发时
        补位（假人自己建房会被跳过，怕循环补人）。可假人插件 3.10.0 起
        把"自动 quick"改成了**事件驱动**——30 秒轮询心跳被移除，只剩
        "上线事件 + 大厅创建事件"两个入口。缺了这个回调，新建的房间就
        再也不会有别的假人进来。

        不会递归：假人插件内部按 event_id 去重，补位时又指定了 lobby_id，
        假人只往这一间进，塞不下就失败，绝不会各自另开新房。
        """
        try:
            pm = getattr(self.server, "plugin_manager", None)
            afp = pm.get_plugin("arc_fake_player") if pm else None
            notify = getattr(afp, "api_shooter_lobby_created", None)
            if not callable(notify):
                return          # 旧版假人插件没这个接口
            self._lobby_event_seq += 1
            notify(lobby.lobby_id, f"{lobby.lobby_id}#{self._lobby_event_seq}")
        except Exception as exc:
            self._safe_log("debug", f"notify_lobby_created: {exc}")

    def _join_lobby(self, player: Player, lobby_id: str) -> None:
        if self._lobby_of(player.name) is not None:
            player.send_message(self._t("JOIN_FAIL_IN_GAME"))
            return
        if self._in_range(player):
            player.send_message(self._t("RANGE_LEAVE_FIRST"))
            return
        lobby = self.lobbies.get(lobby_id)
        if lobby is None:
            player.send_message(self._t("JOIN_FAIL_UNKNOWN"))
            return
        ok, reason = lobby.join(player.name, self.config_store.starting_points() if self.config_store else 1000)
        if not ok:
            player.send_message(self._t("JOIN_FAIL_FULL"))
            return
        self.player_to_lobby[player.name] = lobby.lobby_id
        if lobby.state in (STATE_BUYING, STATE_PLAYING):
            self._notify(player, self._t("JOIN_OK_MATCH"))
            strategy = self._acquire_strategy(lobby)
            self._assign_match_loadout(lobby.players[player.name], lobby)
            self._prepare_fighter(player, lobby)
            self._restore_player_loadout(player, lobby, gadgets=True)
            self._apply_team_name_tag(player, lobby)
            self._send_team_assign_title(player, lobby)
            if lobby.state == STATE_BUYING and strategy.uses_buy_phase:
                # 中途加入开局准备窗：继承剩余时长（2026-09-05 取消冻结移速）
                remaining = max(1, int(math.ceil(lobby.buy_remaining())))
                self._apply_spawn_protect(
                    player, duration=remaining, reason="中途加入·准备阶段")
            elif lobby.state == STATE_PLAYING:
                self._apply_match_buffs(player)
                # 中途加入 STATE_PLAYING：按复活无敌时长开；不冻结移速
                self._apply_spawn_protect(
                    player, duration=self._respawn_invuln_window_seconds(),
                    reason="中途加入·对局中",
                )
            self._show_match_menu(player, lobby)
            return
        count = lobby.player_count()
        max_players = lobby.max_per_team * 2
        self._notify(player, self._t("JOIN_OK").format(lobby.admin or "-"))
        self._notify_lobby_members_joined(lobby, player.name, count, max_players)
        self._apply_team_name_tag(player, lobby)
        self._refresh_lobby_menus(lobby)
        if lobby.state == STATE_COUNTDOWN:
            remain = int(math.ceil(lobby.countdown_remaining()))
            self._send_title(
                player,
                self._t("TITLE_COUNTDOWN").format(remain),
                self._t("TITLE_COUNTDOWN_SUB"),
                fade_in=0,
                stay=25,
                fade_out=5,
            )
        # 真人进入等待中的房间 → 请假人插件派 AI 凑人数
        if lobby.state in (STATE_LOBBY, STATE_COUNTDOWN):
            self._maybe_fill_with_bots(lobby, trigger=player)

    def _leave_lobby(self, player: Player, lobby: Lobby, *, schedule_menu: bool = True) -> None:
        leaver_name = player.name
        was_countdown = lobby.state == STATE_COUNTDOWN
        new_admin = lobby.leave(leaver_name)
        self.player_to_lobby.pop(leaver_name, None)
        self._restore_name_tag(player)
        player.send_message(self._t("LEAVE_OK"))
        if schedule_menu:
            self._schedule_root_menu(player)
        if lobby.player_count() == 0:
            self.lobbies.pop(lobby.lobby_id, None)
            return
        if was_countdown and not lobby.teams_ready_to_start():
            lobby.cancel_countdown()
            self._broadcast(lobby, self._t("COUNTDOWN_CANCELLED"))
        if new_admin:
            admin_player = self._get_player(new_admin)
            if admin_player:
                admin_player.send_message(self._t("ADMIN_TRANSFERRED"))
        self._notify_lobby_members_left(lobby, leaver_name)

    def _handle_leave(self, player: Player, confirm_match: bool) -> None:
        lobby = self._lobby_of(player.name)
        if lobby is None:
            player.send_message(self._t("LEAVE_NOT_IN"))
            return
        if lobby.state in (STATE_LOBBY, STATE_COUNTDOWN):
            self._leave_lobby(player, lobby)
            return
        if lobby.state in (STATE_BUYING, STATE_PLAYING):
            if confirm_match:
                self._show_leave_match_confirm(player)
                return
            self._leave_match(player, lobby)

    def _leave_match(self, player: Player, lobby: Lobby) -> None:
        lobby.leave(player.name)
        self.player_to_lobby.pop(player.name, None)
        self._ff_warn_at.pop(player.name, None)
        self._clear_preparation_freeze(player)
        self._clear_match_effects(player.name)
        self._restore_player(player, after_match=True)
        self._restore_name_tag(player)
        player.send_message(self._t("LEAVE_OK"))
        if lobby.state not in (STATE_BUYING, STATE_PLAYING):
            return
        if lobby.player_count() == 0:
            self._end_match(lobby, winner=None)
            return
        winner = lobby.remaining_winner()
        if winner is not None:
            self._end_match(lobby, winner)

    def _dissolve_lobby(self, lobby: Lobby, timeout: bool) -> None:
        names = [p.name for p in lobby.online_players()]
        key = "LOBBY_DISSOLVED_TIMEOUT" if timeout else "LOBBY_DISSOLVED_EMPTY"
        msg = self._t(key)
        for name in names:
            self.player_to_lobby.pop(name, None)
            player = self._get_player(name)
            if player:
                self._restore_name_tag(player)
                player.send_message(msg)
        self.lobbies.pop(lobby.lobby_id, None)

    def _start_phase_title(
        self, lobby: Lobby, ps: PlayerState, default_sub: str
    ) -> Tuple[str, str]:
        """开局/开战阶段的个人 title：分队模式显示"你是 X 队"；
        个人死斗显示"你是所有人敌人 + 目标击杀数"。"""
        if lobby.active_mode == "ffa":
            return (
                self._t("TITLE_FFA_YOU"),
                self._t("TITLE_FFA_SUB").format(lobby.target_score),
            )
        color = TEAM_NAME_COLOR.get(ps.team, "§f")
        return (
            self._t("TITLE_YOUR_TEAM").format(color, lobby.team_name(ps.team)),
            default_sub,
        )

    def _start_match(self, player: Player, lobby: Lobby) -> None:
        if lobby.admin != player.name:
            player.send_message(self._t("CMD_NO_PERMISSION"))
            return
        ok, reason = lobby.can_start()
        if not ok:
            if reason == "need_map":
                player.send_message(self._t("START_NEED_MAP"))
            elif reason == "need_spawns":
                player.send_message(self._t("START_NEED_SPAWNS"))
            else:
                player.send_message(self._t("START_NEED_PLAYERS"))
            return
        assigned, assign_reason = self._assign_map_for_start(lobby)
        if not assigned:
            if assign_reason == "busy":
                name = self._map_display_name(lobby.map_id)
                if lobby.prefer_random_map:
                    lobby.clear_map_selection()
                else:
                    # 手选图被占：清掉无效选择，让房主重选
                    lobby.set_prefer_random(map_=True, mode=True)
                player.send_message(self._t("MAP_SELECT_TAKEN").format(name))
                self._show_map_select(player, lobby)
            elif assign_reason == "no_free_map":
                player.send_message(self._t("START_NO_FREE_MAP"))
            else:
                player.send_message(self._t("START_NEED_SPAWNS"))
            return
        # 分配后复核出生点等
        # 模式在这时才定下来（quick 建房是随机模式），所以**这里**是唯一
        # 能确定"这局到底是团队死斗还是个人死斗"的地方——打一条出来，
        # 服主问"怎么还是红蓝队"时直接看日志，不用猜。
        self._safe_log(
            "info",
            f"[ARCShooterGame] 对局开始：房间 {lobby.lobby_id} "
            f"地图={self._lobby_map_label(lobby)} "
            f"模式={self._lobby_mode_label(lobby)} "
            f"人数={lobby.player_count()}",
        )
        ok, reason = lobby.can_start()
        if not ok:
            if lobby.prefer_random_map:
                lobby.clear_map_selection()
            if reason == "need_spawns":
                player.send_message(self._t("START_NEED_SPAWNS"))
            else:
                player.send_message(self._t("START_NEED_PLAYERS"))
            return
        buy_seconds = self.config_store.preparation_time() if self.config_store else 20
        countdown = self.config_store.start_countdown() if self.config_store else 5
        starting = self.config_store.starting_points() if self.config_store else 1000
        strategy = self._acquire_strategy(lobby)
        for ps in lobby.online_players():
            ps.points = starting
            ps.kills = 0
            ps.deaths = 0
            ps.assists = 0
            ps.team_kills = 0
            strategy.clear_for_match_start(ps)
        lobby.begin_countdown(countdown)
        self._broadcast(
            lobby,
            self._t("START_MAP_ASSIGNED").format(
                self._lobby_map_label(lobby),
                self._lobby_mode_label(lobby),
            ),
        )
        if strategy.uses_buy_phase:
            self._broadcast(lobby, self._t("START_BROADCAST").format(buy_seconds))
        else:
            self._broadcast(lobby, self._t("START_BROADCAST_NO_BUY"))
        self._apply_lobby_name_tags(lobby)
        remain = int(math.ceil(lobby.countdown_remaining()))
        self._title_lobby(
            lobby,
            self._t("TITLE_COUNTDOWN").format(remain),
            self._t("TITLE_COUNTDOWN_SUB"),
            fade_in=0,
            stay=25,
            fade_out=5,
        )
        lobby.mark_announced(f"cd:{remain}")
        self._refresh_lobby_menus(lobby)

    def _tick_start_countdown(self, lobby: Lobby, now: float) -> None:
        if not lobby.teams_ready_to_start():
            lobby.cancel_countdown()
            self._broadcast(lobby, self._t("COUNTDOWN_CANCELLED"))
            self._refresh_lobby_menus(lobby)
            return
        remain = lobby.countdown_remaining(now)
        if remain <= 0:
            self._finish_countdown_and_start(lobby, now)
            return
        sec = int(math.ceil(remain))
        key = f"cd:{sec}"
        if lobby.mark_announced(key):
            self._title_lobby(
                lobby,
                self._t("TITLE_COUNTDOWN").format(sec),
                self._t("TITLE_COUNTDOWN_SUB"),
                fade_in=0,
                stay=25,
                fade_out=5,
            )

    def _finish_countdown_and_start(self, lobby: Lobby, now: float) -> None:
        strategy = self._acquire_strategy(lobby)
        buy_seconds = self.config_store.preparation_time() if self.config_store else 20
        # 军械库/商店开局都进入准备时间窗：全员无敌 + 移速 0 + 发放弧光币
        if not strategy.uses_buy_phase:
            buy_seconds = 0
        for ps in lobby.online_players():
            member = self._get_player(ps.name)
            if member is None:
                continue
            self._assign_match_loadout(ps, lobby)
            self._prepare_fighter(member, lobby)
            self._restore_player_loadout(member, lobby, gadgets=True)
            if buy_seconds > 0:
                self._apply_spawn_protect(member, duration=buy_seconds,
                                          reason="开局准备阶段")
                # 注：2026-09-05 取消 _set_preparation_freeze（让玩家准备时间自由跑）
        self._apply_lobby_name_tags(lobby)
        lobby.begin_buy(buy_seconds, now)
        if buy_seconds <= 0:
            self._enter_playing(lobby, now, remind_team=True)
            return
        buy_title = self._t("TITLE_BUY")
        buy_sub = self._t("TITLE_BUY_SUB").format(buy_seconds)
        for ps in lobby.online_players():
            member = self._get_player(ps.name)
            if member is None:
                continue
            title, sub = self._start_phase_title(lobby, ps, buy_sub)
            self._send_title(
                member,
                title,
                sub,
                fade_in=5,
                stay=55,
                fade_out=10,
            )
            member.send_message(f"{buy_title} · {buy_sub}")
            self._apply_team_name_tag(member, lobby)


    def _enter_playing(self, lobby: Lobby, now: float, remind_team: bool = False) -> None:
        match_seconds = lobby.match_time_seconds
        lobby.begin_playing(match_seconds, now)
        for ps in lobby.online_players():
            # ⚠️ 取消无敌窗**必须放在拿玩家句柄之前**。
            #
            # 老顺序是 `member = self._get_player(...)` → `if member is None:
            # continue` → 再 `pop(_spawn_protect_until)`。于是拿不到句柄的玩家
            # （模拟玩家尤其常见：`server.get_player()` 有时给 None）**永远
            # 取消不了自己的无敌窗**，只能等它自然到期——表现就是"对局已经
            # 开打了，打他还在掉血 0，且头顶没有[无敌状态]提示"
            # （2026-11-01 服主实测）。
            # 清记账不需要玩家对象，先无条件清掉。
            self._log_protect_end(ps.name, "进入对局")
            member = self._get_player(ps.name)
            if member is None:
                continue
            self._clear_preparation_freeze(member)
            self._take_arc_coin(member)
            self._apply_match_buffs(member)
            self._apply_team_name_tag(member, lobby)
            # === 2026-09-05：比赛开始时再 tp 一次（保险，护甲已在 _prepare_fighter 发过） ===
            self._tp_to_team_spawn(member, lobby)
            self._send_toast(
                member,
                self._t("MATCH_START_TOAST_TITLE"),
                self._t("MATCH_START_TOAST_CONTENT"),
            )
        match_min = lobby.match_time_minutes
        self._broadcast(lobby, self._t("GAME_STARTED").format(match_min, lobby.target_score))
        # 开战了 → 群里发一条开局播报（比分 0:0、两边名单）。
        self._qq_report_start(lobby)
        battle_sub = self._t("TITLE_BATTLE_SUB").format(match_min, lobby.target_score)
        if remind_team:
            for ps in lobby.online_players():
                member = self._get_player(ps.name)
                if member is None:
                    continue
                title, sub = self._start_phase_title(lobby, ps, battle_sub)
                self._send_title(
                    member,
                    title,
                    sub,
                    fade_in=5,
                    stay=55,
                    fade_out=10,
                )
        else:
            self._title_lobby(
                lobby,
                self._t("TITLE_BATTLE"),
                battle_sub,
                fade_in=5,
                stay=50,
                fade_out=10,
            )

    def _tick_match_end_warnings(self, lobby: Lobby, now: float) -> None:
        remain = lobby.match_remaining(now)
        sec = int(math.ceil(remain))
        if sec <= 0:
            return
        if sec == 60 and lobby.mark_announced("warn:60"):
            self._broadcast(lobby, self._t("MATCH_WARN_ONE_MINUTE"))
            return
        if 1 <= sec <= 10 and lobby.mark_announced(f"warn:{sec}"):
            self._broadcast(lobby, self._t("MATCH_WARN_SECONDS").format(sec))
            self._title_lobby(
                lobby,
                self._t("TITLE_MATCH_END_COUNT").format(sec),
                self._t("TITLE_MATCH_END_COUNT_SUB"),
                fade_in=0,
                stay=20,
                fade_out=5,
            )

    def _prepare_fighter(self, player: Player, lobby: Lobby) -> None:
        """开赛准备阶段：清空玩家物品 + 满血 + 给 arc_coin + 传送到队伍出生点
        + 第一次传送时立即发队伍色护甲。
        2026-09-05 改：不再冻结移速（让玩家准备时间自由跑）；护甲在第一次
        传送时立即发（不再拖到 _enter_playing）。
        """
        snap = snapshot_player(player, dimension_id_of(player.location))
        self.backups[player.name] = snap
        try:
            save_snapshot_disk(player.name, snap)
        except Exception as e:
            self._safe_log("warning", f"[ARCShooterGame] backup disk fail for {player.name}: {e}")
        self._clear_player(player.name)
        self._set_gamemode(player.name, "0")
        try:
            if hasattr(player, "health"):
                player.health = getattr(player, "max_health", 20) or 20
        except Exception:
            pass
        self._tp_to_team_spawn(player, lobby)
        # === 2026-09-05：第一次传送时立即发队伍色护甲（OP 要求） ===
        self._apply_team_colored_armor(player, lobby)
        self._give_arc_coin(player)

    def _respawn_in_match(self, player: Player, lobby: Lobby) -> None:
        self._tp_to_team_spawn(player, lobby)
        self._clear_player(player.name)
        clear_armor(player)
        # === 2026-09-05：复活时 clear_armor 之后立即重穿队伍色护甲 ===
        self._apply_team_colored_armor(player, lobby)
        ps = lobby.players.get(player.name)
        if ps is not None and lobby.state == STATE_PLAYING:
            strategy = self._acquire_strategy(lobby)
            weapons = self.config_store.weapons if self.config_store else {}
            strategy.assign_on_respawn(ps, weapons, lobby.map_cfg or {})
        self._restore_player_loadout(player, lobby, gadgets=True)
        if ps is not None:
            name = self._player_name(player)
            lobby_id = lobby.lobby_id
            if name:
                try:
                    self.server.scheduler.run_task(
                        self,
                        lambda n=name, lid=lobby_id: self._apply_owned_weapon_ammo_by_name(n, lid),
                        delay=3,
                    )
                except Exception:
                    if self._is_valid_player(player):
                        self._apply_owned_weapon_ammo(player, ps)
        try:
            if hasattr(player, "health"):
                player.health = getattr(player, "max_health", 20) or 20
        except Exception:
            pass
        if lobby.state == STATE_PLAYING:
            self._apply_match_buffs(player)
            # 复活后只开短无敌窗：无敌 + 弧光币（默认 3s）。不冻结移速，
            # 玩家复活即可自由跑位（同时拿 speed 效果）。
            self._apply_spawn_protect(
                player, duration=self._respawn_invuln_window_seconds(),
                reason="复活",
            )
        elif lobby.state == STATE_BUYING:
            # 极端情况：开局阶段玩家被踢出又重新加入。沿用剩余开局准备时长
            # （2026-09-05 取消冻结移速）。
            remaining = max(1, int(math.ceil(lobby.buy_remaining())))
            self._apply_spawn_protect(player, duration=remaining,
                                      reason="准备阶段重新加入")

    def _respawn_in_match_by_name(self, player_name: str, lobby_id: str) -> None:
        player = self._get_player(player_name)
        if player is None:
            return
        lobby = self.lobbies.get(lobby_id)
        if lobby is None:
            return
        self._respawn_in_match(player, lobby)
        self._apply_team_name_tag(player, lobby)

    def _apply_owned_weapon_ammo_by_name(self, player_name: str, lobby_id: str) -> None:
        player = self._get_player(player_name)
        if player is None:
            return
        lobby = self.lobbies.get(lobby_id)
        if lobby is None:
            return
        ps = lobby.players.get(player_name)
        if ps is None:
            return
        self._apply_owned_weapon_ammo(player, ps)

    def _apply_team_colored_armor(self, player: Player, lobby: Lobby) -> None:
        """按队伍颜色自动给玩家穿护甲（2026-09-05 加入）。
        配置项：settings.yml 的 TEAM_A_DEFAULT_ARMOR / TEAM_B_DEFAULT_ARMOR，
        每槽为 item_info 对象（type/data/enchants/lore/nbt_b64；OP 主菜单一键保存，
        旧格式纯 id 字符串自动兼容）。
        - TEAM_A/B：按配置逐槽穿戴（走 arc_inventory api_set_armor_slot，还原 NBT/附魔/Lore）
        - 其它/无队伍：仅给原版绿色防弹衣（兜底，不区分颜色）
        """
        if player is None or lobby is None:
            return
        ps = lobby.players.get(player.name)
        team = ps.team if ps is not None else None
        if team in (TEAM_A, TEAM_B):
            cfg = self.config_store.default_team_armor(team) if self.config_store else {}
        else:
            # 旁观 / 未分队：只给原版绿色防弹衣，避免玩家完全裸装
            cfg = {"chestplate": {"type": "arc:6b45_vest"}}
        if not cfg:
            return
        try:
            apply_armor_slot_items(player, cfg)
        except Exception as e:
            self._safe_log(
                "warning",
                f"[ARCShooterGame] apply_team_colored_armor failed for {player.name}: {e}",
            )

    def _give_arc_coin(self, player: Player) -> None:
        remove_item_count(player, ARC_COIN_ITEM, 64)
        set_slot_item(player, ARC_COIN_HOTBAR_SLOT, ARC_COIN_ITEM, 1, 0)

    def _take_arc_coin(self, player: Player) -> None:
        remove_item_count(player, ARC_COIN_ITEM, 64)

    def _preparation_window_seconds(self) -> float:
        """开局长度（购买/换装窗；冻结移速）。"""
        if self.config_store is not None:
            return float(max(1, self.config_store.preparation_time()))
        return float(SPAWN_PROTECT_SECONDS)

    def _respawn_invuln_window_seconds(self) -> float:
        """复活后无敌窗长度（仅无敌 + 弧光币；不冻结移速）。0 = 关闭。"""
        if self.config_store is not None:
            return float(max(0, self.config_store.respawn_invuln_time()))
        return 0.0

    def _spawn_protect_remaining(self, player_name: str) -> int:
        until = self._spawn_protect_until.get(player_name)
        if until is None:
            return 0
        remain = until - time.time()
        if remain <= 0:
            return 0
        return int(math.ceil(remain))

    def _can_use_purchase_ui(self, player: Player) -> bool:
        """购买/换装仅限开局准备阶段（STATE_BUYING）或复活无敌窗内。"""
        lobby = self._lobby_of(player.name)
        if lobby is None:
            return False
        if lobby.state == STATE_BUYING:
            return True
        if lobby.state == STATE_PLAYING and self._is_spawn_protected(player.name):
            return True
        return False

    def _expire_purchase_windows(self) -> None:
        """处理到期的准备/无敌窗 timer。
        开局准备窗的 timer 已在 _enter_playing 显式弹出，到这里的只剩复活无敌窗。
        """
        now = time.time()
        expired = [
            name
            for name, until in list(self._spawn_protect_until.items())
            if until is not None and now >= until
        ]
        for name in expired:
            # _log_protect_end 自己会 pop 记账（带"持续多久"的日志）
            self._log_protect_end(name, "自然到期")
            player = self._get_player(name)
            if player is None:
                continue
            # 复活玩家未被冻结（_prep_frozen 不含），故 _clear_preparation_freeze 是 no-op
            self._clear_preparation_freeze(player)
            self._take_arc_coin(player)
            lobby = self._lobby_of(name)
            if lobby is not None:
                self._apply_team_name_tag(player, lobby)
            # 仅复活无敌窗会走到这里，提示文案区分
            player.send_message(self._t("RESPAWN_INVULN_ENDED"))

    def _try_open_shop(self, player: Player) -> bool:
        lobby = self._lobby_of(player.name)
        if lobby is None or lobby.state not in (STATE_BUYING, STATE_PLAYING):
            return False
        now = time.time()
        last = self._shop_open_at.get(player.name, 0.0)
        if now - last < SHOP_DEBOUNCE_SECONDS:
            return True
        self._shop_open_at[player.name] = now
        if not self._can_use_purchase_ui(player):
            player.send_message(self._t("PURCHASE_ONLY_INVULN"))
            return True
        strategy = self._acquire_strategy(lobby)
        if not strategy.uses_shop:
            self._sky_eye_log_action("ShopOpen", player, f"shop=shooter;mode=armory;lobby={lobby.lobby_id}")
            self._show_armory(player)
            return True
        self._sky_eye_log_action("ShopOpen", player, f"shop=shooter;mode=coin_shop;lobby={lobby.lobby_id}")
        self._show_shop(player)
        return True

    def _schedule_lobby_menu(self, player: Player, lobby: Lobby, delay: int = 5) -> None:
        name = self._player_name(player)
        if not name:
            return
        lobby_id = lobby.lobby_id
        try:
            self.server.scheduler.run_task(
                self,
                lambda n=name, lid=lobby_id: self._show_lobby_menu_by_name(n, lid),
                delay=delay,
            )
        except Exception:
            if self._is_valid_player(player):
                self._show_lobby_menu(player, lobby)

    def _schedule_root_menu(self, player: Player, delay: int = 5) -> None:
        name = self._player_name(player)
        if not name:
            return
        try:
            self.server.scheduler.run_task(
                self,
                lambda n=name: self._show_root_menu_by_name(n),
                delay=delay,
            )
        except Exception:
            if self._is_valid_player(player):
                self._show_root_menu(player)

    def _set_weapon_ammo(self, player_name: str, weapon: Dict[str, Any]) -> None:
        objective = str(weapon.get("ammo_scoreboard") or "").strip()
        if not objective:
            return
        try:
            ammo = max(0, int(weapon.get("default_ammo") or 0))
        except (TypeError, ValueError):
            return
        cmd = f"scoreboard players set {format_player_name(player_name)} {objective} {ammo}"
        self.server.dispatch_command(self.server.command_sender, cmd)

    def _apply_weapon_ammo(self, player: Player, weapon: Dict[str, Any]) -> None:
        self._set_weapon_ammo(player.name, weapon)

    def _apply_owned_weapon_ammo(self, player: Player, ps: Any) -> None:
        if self.config_store is None:
            return
        weapons = self.config_store.weapons
        for wid in (ps.primary_id, ps.secondary_id, ps.melee_id):
            if not wid:
                continue
            weapon = weapons.get(wid)
            if weapon:
                self._apply_weapon_ammo(player, weapon)

    def _restore_player_loadout(self, player: Player, lobby: Lobby, *, gadgets: bool = True) -> None:
        ps = lobby.players.get(player.name)
        if ps is None:
            return
        self._give_loadout_items(player, ps, gadgets=gadgets)

    def _give_loadout_items(self, player: Player, ps: Any, *, gadgets: bool = True) -> None:
        if self.config_store is None:
            return
        layout = self.config_store.layout()
        reserved = int(layout.get("reserved", 0))
        weapons = self.config_store.weapons

        def give_owned(wid: Optional[str], wtype: str, slot_index: int = 0) -> None:
            if not wid or wid not in weapons:
                return
            weapon = weapons[wid]
            if wtype == "armor":
                apply_armor_extras(player, weapon.get("extras") or {}, int(weapon.get("data") or 0))
                return
            start, end = slot_range(layout, wtype)
            if end <= start:
                return
            slot = start + slot_index
            if slot >= end:
                return
            set_slot_item(
                player,
                slot,
                weapon["item"],
                int(weapon.get("amount") or 1),
                int(weapon.get("data") or 0),
            )
            for extra_id, extra_count in (weapon.get("extras") or {}).items():
                give_to_end_slots(player, extra_id, extra_count, reserved, 0)

        give_owned(ps.primary_id, "primary")
        give_owned(ps.secondary_id, "secondary")
        give_owned(ps.melee_id, "melee")
        give_owned(ps.armor_id, "armor")
        if gadgets:
            for idx, gid in enumerate(ps.gadgets):
                if gid:
                    give_owned(gid, "gadget", idx)
        self._give_arc_coin(player)

    def _hand_item_id(self, player: Player) -> str:
        inv = getattr(player, "inventory", None)
        if inv is None:
            return ""
        hand = getattr(inv, "item_in_main_hand", None) or getattr(inv, "item_in_hand", None)
        if hand is None:
            return ""
        item_type = getattr(hand, "type", None)
        ident = getattr(item_type, "id", None)
        if ident:
            return str(ident)
        return str(item_type or "")

    def _player_xuid(self, player: Optional[Player]) -> str:
        if player is None:
            return ""
        for attr in ("xuid", "uuid"):
            val = getattr(player, attr, None)
            if val:
                return str(val)
        return ""

    def _resolve_kill_weapon_id(self, killer: Player, ps: Any) -> Optional[str]:
        if self.config_store is None:
            return None
        held = self._hand_item_id(killer)
        weapons = self.config_store.weapons
        owned: List[str] = []
        if ps is not None:
            for wid in (ps.primary_id, ps.secondary_id, ps.melee_id, *(ps.gadgets or [])):
                if wid:
                    owned.append(str(wid))
        if held:
            for wid in owned:
                w = weapons.get(wid)
                if w and str(w.get("item") or "") == held:
                    return wid
            for wid, w in weapons.items():
                if str(w.get("item") or "") == held:
                    return wid
        if owned:
            return owned[0]
        return None

    def _lobby_team_size(self, lobby: Lobby, team_id: str) -> int:
        count = sum(
            1 for ps in lobby.players.values() if ps.team == team_id and ps.still_in
        )
        return max(1, count)

    def _record_career_death(self, name: str) -> None:
        if self.career_store is None:
            return
        player = self._get_player(name)
        try:
            self.career_store.record_death(name, xuid=self._player_xuid(player))
        except Exception as e:
            self._safe_log("warning", f"[ARCShooterGame] career death {name}: {e}")

    def _record_career_combat(
        self,
        killer_name: str,
        victim_name: str,
        *,
        weapon_id: Optional[str] = None,
        friendly: bool = False,
    ) -> None:
        if self.career_store is None:
            return
        killer = self._get_player(killer_name)
        victim = self._get_player(victim_name)
        try:
            # 友军误杀：不记杀手击杀，也不记受害者死亡（避免无端 KD 被误伤）
            if friendly:
                return
            self.career_store.record_death(victim_name, xuid=self._player_xuid(victim))
            xp_gain = 0
            if self.config_store is not None:
                lobby = self._lobby_of(killer_name)
                team_size = 1
                if lobby is not None:
                    killer_ps = lobby.players.get(killer_name)
                    if killer_ps is not None:
                        team_size = self._lobby_team_size(lobby, killer_ps.team)
                xp_gain = self.config_store.xp_kill_for_team(team_size)
            stats = self.career_store.record_kill(
                killer_name,
                weapon_id=weapon_id,
                xuid=self._player_xuid(killer),
                xp_gain=xp_gain,
            )
            if killer is not None and xp_gain > 0:
                killer.send_message(self._t("XP_KILL_GAIN").format(xp_gain))
            if killer is not None:
                self._sync_kd_titles(killer, stats.kd)
        except Exception as e:
            self._safe_log("warning", f"[ARCShooterGame] career combat: {e}")

    def _record_career_match(
        self,
        name: str,
        *,
        won: bool,
        draw: bool = False,
        mvp: bool = False,
        kills: int = 0,
        team_size: int = 1,
    ) -> None:
        if self.career_store is None:
            return
        player = self._get_player(name)
        settlement = 0
        if self.config_store is not None:
            settlement = calc_match_settlement_xp(
                kills,
                won=won and not draw,
                mvp=mvp,
                team_size=team_size,
                xp_kill_per_teammate=self.config_store.xp_kill_per_teammate(),
                win_bonus_percent=self.config_store.xp_win_bonus_percent(),
                mvp_per_teammate=self.config_store.xp_mvp_per_teammate(),
            )
        try:
            stats = self.career_store.record_match_end(
                name,
                won=won and not draw,
                draw=draw,
                mvp=mvp,
                xuid=self._player_xuid(player),
                settlement_xp=settlement,
            )
            if player is not None:
                self._sync_kd_titles(player, stats.kd)
                if settlement > 0:
                    player.send_message(self._t("XP_SETTLEMENT_GAIN").format(settlement))
        except Exception as e:
            self._safe_log("warning", f"[ARCShooterGame] career match {name}: {e}")

    def _ensure_kd_title_definitions(self) -> None:
        try:
            core = self.server.plugin_manager.get_plugin("arc_core")
        except Exception:
            core = None
        if core is None or not hasattr(core, "api_ensure_title_definition"):
            return
        desc = self._t("CAREER_TITLE_DESC")
        for _threshold, rarity, title in KD_TITLE_TIERS:
            try:
                core.api_ensure_title_definition(title, rarity, desc, 0.0, [])
            except Exception as e:
                self._safe_log("warning", f"[ARCShooterGame] ensure title {title}/{rarity}: {e}")

    def _sync_kd_titles(self, player: Player, kd: float) -> None:
        try:
            core = self.server.plugin_manager.get_plugin("arc_core")
        except Exception:
            core = None
        if core is None:
            return
        unlocked = titles_unlocked_by_kd(kd)
        if not unlocked:
            return
        for rarity, title in unlocked:
            try:
                if hasattr(core, "api_ensure_title_definition"):
                    core.api_ensure_title_definition(
                        title, rarity, self._t("CAREER_TITLE_DESC"), 0.0, []
                    )
                if hasattr(core, "api_unlock_title"):
                    core.api_unlock_title(player, title, rarity)
            except Exception as e:
                self._safe_log("warning", f"[ARCShooterGame] unlock title {title}: {e}")

    def _weapon_display_name(self, weapon_id: str) -> str:
        if self.config_store is None:
            return weapon_id
        w = self.config_store.weapons.get(weapon_id)
        if w:
            return str(w.get("display_name") or weapon_id)
        return weapon_id

    def _rarity_color(self, rarity: str) -> str:
        return {
            "普通": "§7",
            "稀有": "§9",
            "史诗": "§5",
            "传奇": "§6",
            "神话": "§c",
        }.get(str(rarity), "§f")

    def _notify(self, player: Player, message: str) -> None:
        player.send_message(message)
        if hasattr(player, "send_tip"):
            try:
                player.send_tip(message)
            except Exception:
                pass

    def _send_title(
        self,
        player: Player,
        title: str,
        subtitle: str = "",
        *,
        fade_in: int = 10,
        stay: int = 70,
        fade_out: int = 20,
    ) -> None:
        if not hasattr(player, "send_title"):
            if title or subtitle:
                player.send_message(" ".join(x for x in (title, subtitle) if x))
            return
        try:
            player.send_title(str(title or ""), str(subtitle or ""), fade_in, stay, fade_out)
        except Exception:
            try:
                player.send_title(str(title or ""), str(subtitle or ""))
            except Exception:
                if title or subtitle:
                    player.send_message(" ".join(x for x in (title, subtitle) if x))

    def _send_toast(self, player: Player, title: str, content: str = "") -> None:
        title_s = str(title or "").strip() or self._t("MATCH_RESULT_TOAST_TITLE")
        content_s = str(content or "")
        if hasattr(player, "send_toast"):
            try:
                player.send_toast(title_s, content_s)
                return
            except Exception:
                pass
        player.send_message(f"[{title_s}] {content_s}".rstrip())

    def _send_popup(self, player: Player, message: str) -> None:
        msg = str(message or "")
        if not msg:
            return
        if hasattr(player, "send_popup"):
            try:
                player.send_popup(msg)
                return
            except Exception:
                pass
        if hasattr(player, "send_tip"):
            try:
                player.send_tip(msg)
                return
            except Exception:
                pass
        player.send_message(msg)

    def _send_team_assign_title(self, player: Player, lobby: Lobby) -> None:
        ps = lobby.players.get(player.name)
        if ps is None:
            return
        title, sub = self._start_phase_title(lobby, ps, self._t("TITLE_YOUR_TEAM_SUB"))
        if lobby.active_mode != "ffa":
            sub = self._t("TITLE_YOUR_TEAM_SUB")
        self._send_title(
            player,
            title,
            sub,
            fade_in=5,
            stay=50,
            fade_out=10,
        )

    def _send_kill_toast(self, player: Player, victim_name: str) -> None:
        # 基岩字形 \uE109 = 剑（与弧光核心 bedrock_glyphs.SWORD 一致）
        sword = "\uE109"
        title = self._t("KILL_TOAST_TITLE")
        if sword not in title:
            title = f"{sword} {title}".strip()
        self._send_toast(player, title, self._t("KILL_TOAST_CONTENT").format(victim_name))

    def _credit_assists_and_tk(
        self,
        lobby: Lobby,
        victim_name: str,
        killer_name: Optional[str],
    ) -> None:
        victim_ps = lobby.players.get(victim_name)
        if victim_ps is None:
            return
        window = 3.0
        if self.config_store is not None:
            window = self.config_store.assist_window_seconds()
        team_of = {name: p.team for name, p in lobby.players.items()}
        # 个人死斗没有队友：伤害过受害者的人全算助攻（victim_team 用
        # 哨兵值 → 没人会被判 TK）
        victim_team = "__ffa_no_teams__" if lobby.active_mode == "ffa" else victim_ps.team
        assists, tks = collect_assist_and_tk(
            self._damage_log.get(victim_name) or {},
            now=time.time(),
            window=window,
            killer_name=killer_name,
            victim_team=victim_team,
            team_of=team_of,
        )
        for name in assists:
            lobby.apply_assist(name)
            helper = self._get_player(name)
            if helper is not None:
                helper.send_message(self._t("ASSIST_CREDIT").format(victim_name))
            if self.career_store is not None and self.config_store is not None:
                team_id = team_of.get(name, "")
                team_size = self._lobby_team_size(lobby, team_id) if team_id else 1
                xp_gain = self.config_store.xp_assist_for_team(team_size)
                if xp_gain > 0:
                    try:
                        self.career_store.add_xp(
                            name, xp_gain, xuid=self._player_xuid(helper)
                        )
                        if helper is not None:
                            helper.send_message(self._t("XP_ASSIST_GAIN").format(xp_gain))
                    except Exception as e:
                        self._safe_log(
                            "warning", f"[ARCShooterGame] assist xp for {name}: {e}"
                        )
        for name in tks:
            lobby.apply_team_kill_credit(name)
        # 击杀者本人的友军击杀已在 apply_player_kill 计入 team_kills

    def _title_lobby(
        self,
        lobby: Lobby,
        title: str,
        subtitle: str = "",
        *,
        fade_in: int = 10,
        stay: int = 70,
        fade_out: int = 20,
    ) -> None:
        for ps in lobby.online_players():
            member = self._get_player(ps.name)
            if member is None:
                continue
            self._send_title(member, title, subtitle, fade_in=fade_in, stay=stay, fade_out=fade_out)

    def _tp_to_team_spawn(self, player: Player, lobby: Lobby) -> None:
        ps = lobby.players.get(player.name)
        if ps is None:
            return
        spawns = lobby.team_spawns(ps.team)
        if not spawns:
            return
        if lobby.active_mode == "ffa":
            # 个人死斗：最大连通域出生点池里随机挑一个"半径内没有敌人"的点
            pos = self._pick_ffa_spawn(lobby, spawns, player.name)
        else:
            pos = pick_spawn(spawns)
        self._tp_player(
            player.name,
            pos["x"],
            pos["y"],
            pos["z"],
            lobby.map_cfg.get("dimension") if lobby.map_cfg else "overworld",
            pos.get("yaw"),
            pos.get("pitch"),
        )

    #: 个人死斗复活选点半径梯度：配置半径（FFA_SPAWN_ENEMY_RADIUS）找不到
    #: 点时按这个顺序逐档放宽，全都不达标才是纯随机兜底
    #: （2026-11-14 服主："10 没有点就 5，再到 3、1 去找"）。
    _FFA_SPAWN_RADIUS_LADDER = (5.0, 3.0, 1.0)

    def _pick_ffa_spawn(
        self, lobby: Lobby, spawns: List[Dict[str, Any]], exclude_name: Optional[str]
    ) -> Dict[str, float]:
        """个人死斗复活选点：洗牌后按半径梯度（配置值 → 5 → 3 → 1）找
        第一个与所有其他参战者水平距离都达标的出生点；全部贴脸时才兜底
        纯随机。"""
        radius = 10.0
        if self.config_store is not None:
            radius = self.config_store.ffa_spawn_enemy_radius()
        radii = sorted(
            {r for r in (radius,) + self._FFA_SPAWN_RADIUS_LADDER if r > 0},
            reverse=True,
        )
        enemies: List[Tuple[float, float]] = []
        for ps in lobby.online_players():
            if ps.name == exclude_name:
                continue
            member = self._get_player(ps.name)
            if member is None:
                continue
            try:
                loc = member.location
                enemies.append((float(loc.x), float(loc.z)))
            except Exception:
                continue
        order = list(spawns)
        random.shuffle(order)
        for r in radii:
            r2 = r * r
            for spawn in order:
                sx = float(spawn.get("x") or 0)
                sz = float(spawn.get("z") or 0)
                if all(
                    (sx - ex) * (sx - ex) + (sz - ez) * (sz - ez) > r2
                    for ex, ez in enemies
                ):
                    return pick_spawn([spawn])
        return pick_spawn(spawns)

    def _generate_ffa_spawn_pool(
        self, map_id: str, *, force: bool
    ) -> Tuple[bool, str]:
        """个人死斗出生点池：导航网格最大连通域采样 → 存 a 池持久化复用。

        首次创建 ffa 模式（force=True）或 /gs ffaspawn（force=True）时计算；
        force=False 只在 a 池为空时补算。返回 (成功?, 描述)。
        """
        assert self.config_store is not None
        map_cfg = self.config_store.maps.get(map_id)
        if map_cfg is None:
            return False, "map_missing"
        mode_cfg = get_mode_config(map_cfg, "ffa")
        if mode_cfg is None:
            return False, "mode_missing"
        a_spawns = ((mode_cfg.get("teams") or {}).get(TEAM_A) or {}).get("spawns") or []
        if not force and a_spawns:
            # 已有池：按"只算一次"的约定直接复用
            return True, f"reuse:{len(a_spawns)}"
        if self.nav is None:
            return False, "nav_missing"
        try:
            nav = self.nav.ensure(map_id)
        except Exception as exc:
            return False, f"nav_fail:{exc}"
        pool_size = self.config_store.ffa_spawn_pool_size()
        min_spacing = self.config_store.ffa_spawn_min_spacing()
        # 采样域参考：团队死斗（tdm）的复活点 —— 服主 2026-12-01 的口径
        # "你应该看我那个团队死斗的复活点作为他的出生点连通域选择参考"。
        # 炼狱小镇实测：那 6 个复活点全在 scc#4（城镇本体），而"最大强
        # 连通域" scc#1 是那张巨大的白色羊毛底板 —— 旧口径采它，64 个死
        # 斗出生点全部踩在底板上（服主说的"复活到地下"）。
        anchors: List[Tuple[float, float, float]] = []
        tdm_cfg = get_mode_config(map_cfg, "tdm")
        if tdm_cfg:
            for _team_id, _team in (tdm_cfg.get("teams") or {}).items():
                for _sp in (_team or {}).get("spawns") or []:
                    try:
                        anchors.append((float(_sp["x"]), float(_sp["y"]),
                                        float(_sp["z"])))
                    except (KeyError, TypeError, ValueError):
                        continue
        spawns, spawn_mode = compute_ffa_spawn_pool_ex(
            nav,
            region_bounds(map_cfg),
            min_spacing=min_spacing,
            max_points=pool_size,
            anchors=anchors,
        )
        if not spawns:
            return False, "no_nodes"
        count = len(spawns)
        # 采样口径写进日志：强连通=互相可达（不会刷到屋顶平台）；弱连通=
        # 老缓存没有强连通数据时的退路（2026-11-19）。
        self._safe_log(
            "info",
            f"[ARCShooterGame] 个人死斗出生点池重算 {map_id}: {count} 点"
            f"（口径 {spawn_mode}，参考锚点 {len(anchors)} 个团队死斗复活点）")

        def updater(entry: Dict[str, Any]) -> None:
            mode_entry = get_mode_config(entry, "ffa")
            if mode_entry is None:
                return
            teams = mode_entry.setdefault("teams", {})
            teams[TEAM_A] = {"name": "玩家", "spawns": spawns}

        self.config_store.update_map(map_id, updater)
        self._sync_lobbies_for_map(map_id)
        return True, f"ok:{count}"

    def _resolve_map_id(self, raw: str) -> str:
        """把用户给的地图名解析成 map_id。

        服主习惯用显示名叫图（"港口-装卸货场"），而 map_id 可能是英文
        （harbor）——两种都认，最后再模糊包含一次。
        """
        text = str(raw or "").strip()
        if not text or self.config_store is None:
            return ""
        maps = self.config_store.maps
        if text in maps:
            return text
        low = text.lower()
        for mid in maps:
            if str(mid or "").lower() == low:
                return mid
        for mid, cfg in maps.items():
            if str((cfg or {}).get("display_name") or "").strip() == text:
                return mid
        for mid, cfg in maps.items():
            name = str((cfg or {}).get("display_name") or "")
            if name and (text in name or name in text):
                return mid
        return ""

    def _handle_ffaspawn_command(self, sender: CommandSender, map_id: str) -> None:
        """`/ffaspawn [map_id]`：强制重算个人死斗出生点池。

        `/gs ffaspawn`（两段形式）走同一条路：不带地图 id 时按玩家所在的
        地图算——那是服主在游戏里最常用的形态。
        """
        assert self.config_store is not None
        map_id = str(map_id or "").strip()
        if map_id:
            resolved = self._resolve_map_id(map_id)
            if not resolved:
                sender.send_message(self._t("FFA_SPAWN_FAILED").format(
                    map_id, "map_missing"))
                return
            map_id = resolved
        else:
            player = self._resolve_player_for_command_sender(sender)
            if player is None:
                sender.send_message(self._t("CMD_PLAYER_ONLY"))
                return
            x, y, z, _yaw, _pitch, dim = _player_location_tuple(player)
            candidates = find_maps_at_point(self.config_store.maps, x, y, z, dim)
            if not candidates:
                sender.send_message(self._t("SPAWN_CMD_NOT_IN_REGION"))
                return
            map_id = str(candidates[0].get("id") or "")
        ok, detail = self._generate_ffa_spawn_pool(map_id, force=True)
        display = self._map_display_name(map_id)
        if ok and detail.startswith(("ok:", "reuse:")):
            count = detail.split(":", 1)[1]
            sender.send_message(self._t("FFA_SPAWN_GENERATED").format(count, display))
        elif detail.startswith("nav_fail:") or detail == "nav_missing":
            sender.send_message(self._t("FFA_SPAWN_NEED_NAV").format(display, map_id))
        else:
            sender.send_message(self._t("FFA_SPAWN_FAILED").format(display, detail))

    def _end_match(self, lobby: Lobby, winner: Optional[str], *, timed_out: bool = False) -> None:
        # 终局战报要在最前面发：这函数最后会把大厅从 self.lobbies 里摘掉，
        # 晚了就读不到终局比分了。
        self._qq_report_end(lobby, winner, timed_out=timed_out)
        rewards, mvp_names = self._distribute_match_rewards(lobby, winner)
        result_content = self._match_result_content(
            lobby, winner, timed_out=timed_out, rewards=rewards, mvp_names=mvp_names
        )
        still = [ps.name for ps in lobby.online_players()]
        participants = {ps.name for ps in lobby.result_rows()}
        target_names = set(still) | participants
        team_by_name = {ps.name: ps.team for ps in lobby.result_rows()}
        a_name = lobby.team_name(TEAM_A)
        b_name = lobby.team_name(TEAM_B)
        score_a, score_b = lobby.score_a, lobby.score_b
        rows = lobby.result_rows()
        team_sizes = {
            TEAM_A: sum(1 for row in rows if row.team == TEAM_A),
            TEAM_B: sum(1 for row in rows if row.team == TEAM_B),
        }
        for ps in rows:
            draw = winner is None
            won = (not draw) and bool(winner) and ps.team == winner
            self._record_career_match(
                ps.name,
                won=won,
                draw=draw,
                mvp=ps.name in mvp_names,
                kills=ps.kills,
                team_size=team_sizes.get(ps.team, 1),
            )
        for name in still:
            self.player_to_lobby.pop(name, None)
            member = self._get_player(name)
            if member:
                self._clear_preparation_freeze(member)
                self._clear_match_effects(name)
                self._restore_player(member, after_match=True)
                self._restore_name_tag(member)
        for name in target_names:
            member = self._get_player(name)
            if member is None:
                continue
            self._send_match_result_toast(
                member,
                team_by_name.get(name),
                winner,
                a_name,
                score_a,
                score_b,
                b_name,
                lobby=lobby,
            )
            self._schedule_match_result_form(member, result_content)
        # 赛后让假人说一句。枪战模式下它们**不主动说话**（需求文档 §1），
        # 只有结算事件才会开口——这个事件必须由我们发。
        self._notify_match_settlement(lobby, winner, score_a, score_b)
        self.lobbies.pop(lobby.lobby_id, None)

    def _settlement_text(
        self,
        lobby: Lobby,
        ps: Any,
        winner: Optional[str],
        score_a: int,
        score_b: int,
    ) -> str:
        """结算文案按**收件人视角**写：自己这边叫"我们"，对面叫"对面"。

        为什么不用队名（红队/蓝队）：那是系统视角的标签，真人聊天里没人
        这么说——打完顶多说"对面也太菜了""我们还是牛啊""ez"。而且队名会随
        地图配置变（红队/蓝队/玩家…），假人照抄系统文案就会在公屏喊
        "红队"，一眼假。服主 2026-11-18 明确要求改用
        我们/对面/你们/咱们这类自然称呼。

        所以这段文案**按每个收件人各生成一份**：自己队的分数在前，
        对方叫"对面"，赢的一方在文案里也会跟着变（"我们赢了"/
        "对面赢了"）。
        """
        if lobby.active_mode == "ffa":
            # 个人死斗：winner 是玩家名，播报个人战绩（没有队伍概念）。
            winner_ps = next(
                (p for p in lobby.result_rows() if p.name == winner), None
            ) if winner else None
            if winner_ps is not None:
                return (f"枪战个人死斗结束：{winner_ps.name} 以 "
                        f"{winner_ps.kills} 杀获胜。")
            if winner is not None:
                return f"枪战个人死斗结束：{winner} 获胜。"
            return "枪战个人死斗结束：平局，无人获胜。"
        my_team = str(getattr(ps, "team", "") or "")
        if my_team == TEAM_B:
            mine, theirs = score_b, score_a
        else:
            mine, theirs = score_a, score_b
        if winner is None:
            return f"枪战比赛结束：我们 {mine} 比 {theirs} 对面，打平了。"
        if winner == my_team:
            return f"枪战比赛结束：我们 {mine} 比 {theirs} 对面，我们赢了。"
        return f"枪战比赛结束：我们 {mine} 比 {theirs} 对面，对面赢了。"

    def _notify_match_settlement(self, lobby: Lobby, winner: Optional[str],
                                  score_a: int, score_b: int) -> None:
        """一局结束 → 告诉假人"打完了"，让它们在赛后说一句。

        假人插件在枪战模式下不主动发言，只在被点名或收到**结算类**事件
        时才开口。走的是 `api_environment_event(name, text, settlement=True)`
        —— settlement 必须传 True：假人侧把普通现场闲聊在枪战模式下一律
        拒收（`mode == "gun_game" and not settlement` 直接 return False），
        不传这个开关，赛后就一声不吭。

        假人插件自带 300 秒限频，一局打完不会刷屏；非假人玩家调过去
        会返回 ok=False，无副作用。
        """
        try:
            pm = getattr(self.server, "plugin_manager", None)
            afp = pm.get_plugin("arc_fake_player") if pm else None
            notify = getattr(afp, "api_environment_event", None)
            if not callable(notify):
                return
            for ps in lobby.result_rows():
                name = ps.name
                text = self._settlement_text(lobby, ps, winner, score_a, score_b)
                try:
                    notify(name, text, True)
                except TypeError:
                    # 旧版假人插件的 api_environment_event 不认第三个参数
                    try:
                        notify(name, text)
                    except Exception:
                        continue
                except Exception:
                    continue
        except Exception as exc:
            self._safe_log("debug", f"notify_match_settlement: {exc}")

    def _send_match_result_toast(
        self,
        player: Player,
        team: Optional[str],
        winner: Optional[str],
        a_name: str,
        score_a: int,
        score_b: int,
        b_name: str,
        lobby: Optional[Lobby] = None,
    ) -> None:
        title = self._t("MATCH_RESULT_TOAST_TITLE")
        if lobby is not None and lobby.active_mode == "ffa":
            # 个人死斗：winner 是玩家名，按"是不是你"给不同 toast
            if winner is None:
                content = self._t("FFA_RESULT_TOAST_DRAW")
            elif player.name == winner:
                content = self._t("FFA_RESULT_TOAST_WIN")
            else:
                content = self._t("FFA_RESULT_TOAST_LOSE").format(winner)
            self._send_toast(player, title, content)
            return
        a_disp = self._colored_label(a_name, TEAM_A)
        b_disp = self._colored_label(b_name, TEAM_B)
        if winner is None or team is None:
            content = self._t("MATCH_RESULT_TOAST_DRAW").format(a_disp, score_a, b_disp, score_b)
        elif team == winner:
            content = self._t("MATCH_RESULT_TOAST_WIN").format(a_disp, score_a, b_disp, score_b)
        else:
            content = self._t("MATCH_RESULT_TOAST_LOSE").format(a_disp, score_a, b_disp, score_b)
        self._send_toast(player, title, content)

    def _get_arc_core(self):
        try:
            return self.server.plugin_manager.get_plugin("arc_core")
        except Exception:
            return None

    def _sky_eye_log_action(self, action: str, player, detail: str):
        """写入弧光核心天眼（若已安装且已开启）；核心缺失或异常时静默跳过。"""
        try:
            core = self._get_arc_core()
            if core is None:
                return
            logger = getattr(core, "api_sky_eye_log", None)
            if callable(logger):
                logger(action, player=player, detail=detail)
        except Exception:
            pass

    def _distribute_match_rewards(
        self, lobby: Lobby, winner: Optional[str]
    ) -> Tuple[Dict[str, Dict[str, int]], set]:
        rewards: Dict[str, Dict[str, int]] = {}
        mvp_names: set = set()
        if self.config_store is None:
            return rewards, mvp_names
        money_per_kill = self.config_store.match_money_per_kill()
        win_bonus = self.config_store.match_win_bonus()
        mvp_bonus = self.config_store.match_mvp_bonus()
        contrib_mult = self.config_store.win_guild_contribution_per_kd()
        assist_weight = self.config_store.match_assist_weight()
        tk_weight = self.config_store.match_tk_weight()
        if money_per_kill <= 0 and win_bonus <= 0 and contrib_mult <= 0 and mvp_bonus <= 0:
            return rewards, mvp_names
        core = self._get_arc_core()
        if core is None:
            self._safe_log("warning", "[ARCShooterGame] arc_core not loaded; skip match rewards")
            return rewards, mvp_names

        rows = lobby.result_rows()
        if lobby.active_mode == "ffa":
            # 个人死斗：MVP 就是获胜者本人（全员同池，不按队挑 MVP）
            if winner is not None:
                mvp_names.add(winner)
        else:
            for team_id in (TEAM_A, TEAM_B):
                members = [p for p in rows if p.team == team_id]
                mvp = pick_team_mvp(
                    members, assist_weight=assist_weight, tk_weight=tk_weight
                )
                if mvp is not None:
                    mvp_names.add(mvp.name)

        for ps in rows:
            if lobby.active_mode == "ffa":
                # winner 是玩家名
                won = bool(winner) and ps.name == winner
            else:
                won = bool(winner) and ps.team == winner
            money = calc_match_money(
                ps.kills,
                ps.deaths,
                ps.assists,
                ps.team_kills,
                money_per_kill=money_per_kill,
                win_bonus=win_bonus,
                won=won,
                assist_weight=assist_weight,
                tk_weight=tk_weight,
            )
            is_mvp = ps.name in mvp_names
            if is_mvp and mvp_bonus > 0:
                money += mvp_bonus
            perf = max(
                0.0,
                match_performance_score(
                    ps.kills,
                    ps.assists,
                    ps.team_kills,
                    assist_weight=assist_weight,
                    tk_weight=tk_weight,
                ),
            )
            contribution = (
                int(round(perf * contrib_mult))
                if won and contrib_mult > 0 and perf > 0
                else 0
            )
            entry = {"money": 0, "contribution": 0, "mvp": 1 if is_mvp else 0}
            if money > 0:
                try:
                    if core.api_change_player_money(ps.name, float(money), notify=True):
                        entry["money"] = money
                except Exception as e:
                    self._safe_log(
                        "warning",
                        f"[ARCShooterGame] match money reward for {ps.name}: {e}",
                    )
            if contribution > 0:
                try:
                    result = core.api_add_guild_contribution(ps.name, int(contribution))
                    if result.get("ok"):
                        entry["contribution"] = contribution
                    elif result.get("error") != "GUILD_NOT_IN_GUILD":
                        self._safe_log(
                            "warning",
                            f"[ARCShooterGame] guild contribution for {ps.name}: {result.get('error')}",
                        )
                except Exception as e:
                    self._safe_log(
                        "warning",
                        f"[ARCShooterGame] match guild contribution for {ps.name}: {e}",
                    )
            if entry["money"] > 0 or entry["contribution"] > 0 or is_mvp:
                rewards[ps.name] = entry
        return rewards, mvp_names

    def _match_result_content(
        self,
        lobby: Lobby,
        winner: Optional[str],
        *,
        timed_out: bool = False,
        rewards: Optional[Dict[str, Dict[str, int]]] = None,
        mvp_names: Optional[set] = None,
    ) -> str:
        if lobby.active_mode == "ffa":
            return self._ffa_match_result_content(
                lobby, winner,
                timed_out=timed_out, rewards=rewards, mvp_names=mvp_names,
            )
        a_name = self._colored_team_name(lobby, TEAM_A)
        b_name = self._colored_team_name(lobby, TEAM_B)
        mvps = mvp_names or set()
        parts: List[str] = []
        if timed_out:
            parts.append(self._t("MATCH_END_TIME_NOTE"))
        parts.append(self._t("MATCH_END_SCORE").format(a_name, lobby.score_a, b_name, lobby.score_b))
        if winner:
            parts.append(self._t("MATCH_END_WINNER").format(self._colored_team_name(lobby, winner)))
        else:
            parts.append(self._t("MATCH_END_DRAW"))
        parts.append("")
        rows = lobby.result_rows()
        for team_id in (TEAM_A, TEAM_B):
            parts.append(
                self._t("MATCH_END_STATS_TEAM").format(self._colored_team_name(lobby, team_id))
            )
            members = sorted(
                [p for p in rows if p.team == team_id],
                key=lambda p: (-int(p.kills), -int(p.assists), int(p.deaths), p.name),
            )
            if not members:
                parts.append(self._t("NO_PLAYER"))
            for ps in members:
                label = self._colored_label(ps.name, ps.team)
                if ps.name in mvps:
                    label = self._t("MATCH_END_MVP_TAG") + label
                parts.append(
                    self._t("MATCH_END_STATS_PLAYER").format(
                        label,
                        ps.kills,
                        ps.deaths,
                        ps.assists,
                        ps.team_kills,
                    )
                )
        reward_map = rewards or {}
        parts.append("")
        parts.append(self._t("MATCH_END_REWARDS_HEADER"))
        for ps in rows:
            colored = self._colored_label(ps.name, ps.team)
            if ps.name in mvps:
                colored = self._t("MATCH_END_MVP_TAG") + colored
            entry = reward_map.get(ps.name)
            if entry:
                money = int(entry.get("money", 0))
                contribution = int(entry.get("contribution", 0))
                if money > 0 and contribution > 0:
                    parts.append(
                        self._t("MATCH_END_REWARD_BOTH").format(colored, money, contribution)
                    )
                elif money > 0:
                    parts.append(self._t("MATCH_END_REWARD_MONEY").format(colored, money))
                elif contribution > 0:
                    parts.append(self._t("MATCH_END_REWARD_CONTRIB").format(colored, contribution))
                else:
                    parts.append(self._t("MATCH_END_REWARD_NONE").format(colored))
            else:
                parts.append(self._t("MATCH_END_REWARD_NONE").format(colored))
        return "\n".join(parts)

    def _ffa_match_result_content(
        self,
        lobby: Lobby,
        winner: Optional[str],
        *,
        timed_out: bool = False,
        rewards: Optional[Dict[str, Dict[str, int]]] = None,
        mvp_names: Optional[set] = None,
    ) -> str:
        """个人死斗结算文本：不分队，全员按击杀排名；winner 是玩家名。"""
        mvps = mvp_names or set()
        parts: List[str] = []
        if timed_out:
            parts.append(self._t("MATCH_END_TIME_NOTE"))
        parts.append(self._t("FFA_RESULT_HEADER"))
        winner_ps = next(
            (p for p in lobby.result_rows() if p.name == winner), None
        ) if winner else None
        if winner_ps is not None:
            parts.append(
                self._t("MATCH_END_FFA_WINNER").format(
                    self._colored_label(winner_ps.name, winner_ps.team),
                    winner_ps.kills,
                )
            )
        else:
            parts.append(self._t("FFA_RESULT_DRAW_LINE"))
        parts.append("")
        rows = sorted(
            lobby.result_rows(),
            key=lambda p: (-int(p.kills), -int(p.assists), int(p.deaths), p.name),
        )
        for rank, ps in enumerate(rows, 1):
            label = self._colored_label(ps.name, ps.team)
            if ps.name in mvps:
                label = self._t("MATCH_END_MVP_TAG") + label
            parts.append(
                self._t("FFA_RANK_LINE").format(
                    rank,
                    self._t("MATCH_END_STATS_PLAYER").format(
                        label,
                        ps.kills,
                        ps.deaths,
                        ps.assists,
                        ps.team_kills,
                    ),
                )
            )
        reward_map = rewards or {}
        parts.append("")
        parts.append(self._t("MATCH_END_REWARDS_HEADER"))
        for ps in rows:
            colored = self._colored_label(ps.name, ps.team)
            if ps.name in mvps:
                colored = self._t("MATCH_END_MVP_TAG") + colored
            entry = reward_map.get(ps.name)
            if entry:
                money = int(entry.get("money", 0))
                contribution = int(entry.get("contribution", 0))
                if money > 0 and contribution > 0:
                    parts.append(
                        self._t("MATCH_END_REWARD_BOTH").format(colored, money, contribution)
                    )
                elif money > 0:
                    parts.append(self._t("MATCH_END_REWARD_MONEY").format(colored, money))
                elif contribution > 0:
                    parts.append(self._t("MATCH_END_REWARD_CONTRIB").format(colored, contribution))
                else:
                    parts.append(self._t("MATCH_END_REWARD_NONE").format(colored))
            else:
                parts.append(self._t("MATCH_END_REWARD_NONE").format(colored))
        return "\n".join(parts)

    def _show_match_result_form(self, player: Player, content: str) -> None:
        try:
            form = ActionForm(title=self._t("MATCH_END_TITLE"), content=content)
            form.add_button(self._t("CLOSE"), on_click=lambda sender: None)
            self._send_form(player, form)
        except Exception as e:
            self._safe_log("error", f"[ARCShooterGame] match result form: {e}\n{traceback.format_exc()}")
            for line in content.splitlines():
                if line.strip():
                    player.send_message(line)

    def _schedule_match_result_form(self, player: Player, content: str, delay: int = 5) -> None:
        name = self._player_name(player)
        if not name:
            return
        try:
            self.server.scheduler.run_task(
                self,
                lambda n=name, c=content: self._show_match_result_form_by_name(n, c),
                delay=delay,
            )
        except Exception:
            if self._is_valid_player(player):
                self._show_match_result_form(player, content)

    def _is_probably_dead(self, player: Player) -> bool:
        if bool(getattr(player, "is_dead", False)):
            return True
        health = getattr(player, "health", None)
        try:
            if health is not None and float(health) <= 0:
                return True
        except (TypeError, ValueError):
            pass
        return False

    def _restore_player_by_name(self, player_name: str, *, force: bool = False, after_match: bool = False) -> None:
        player = self._get_player(player_name)
        if player is None:
            return
        self._restore_player(player, force=force, after_match=after_match)

    def _restore_player(self, player: Player, force: bool = False, after_match: bool = False) -> None:
        if not force and self._is_probably_dead(player):
            self._pending_restore.add(player.name)
            return
        self._pending_restore.discard(player.name)
        snap = self.backups.pop(player.name, None) or load_snapshot_disk(player.name)
        if snap is None:
            return
        if after_match:
            # 先清掉对局物品，再还原赛前快照；否则快照会被丢弃、背包清空。
            self._clear_player(player.name)
        try:
            restore_inventory(player, snap)
        except Exception as e:
            self._safe_log("error", f"[ARCShooterGame] restore inventory {player.name}: {e}")
        loc = snap.get("location") or {}
        self._tp_player(
            player.name,
            float(loc.get("x") or 0),
            float(loc.get("y") or 64),
            float(loc.get("z") or 0),
            str(loc.get("dimension") or "overworld"),
            loc.get("yaw"),
            loc.get("pitch"),
        )
        gm = str(snap.get("game_mode") or "survival")
        self._set_gamemode(player.name, gm)
        delete_snapshot_disk(player.name)
        player.send_message(self._t("RESTORED"))

    def _tp_player(
        self,
        player_name: str,
        x: float,
        y: float,
        z: float,
        dimension: str,
        yaw: Any = None,
        pitch: Any = None,
    ) -> None:
        dim = dimension_for_command(dimension)
        name = format_player_name(player_name)
        if yaw is not None:
            cmd = (
                f"execute in {dim} run tp {name} {float(x):.2f} {float(y):.2f} {float(z):.2f} "
                f"{float(yaw)} {float(pitch or 0)}"
            )
        else:
            cmd = f"execute in {dim} run tp {name} {float(x):.2f} {float(y):.2f} {float(z):.2f}"
        self.server.dispatch_command(self.server.command_sender, cmd)

    def _clear_player(self, player_name: str) -> None:
        self.server.dispatch_command(
            self.server.command_sender,
            f"clear {format_player_name(player_name)}",
        )

    def _set_gamemode(self, player_name: str, mode: str) -> None:
        raw = str(mode or "0").strip().lower().split(".")[-1].replace("gamemode_", "")
        cmd_mode = _GAMEMODE_CMD.get(raw, "0")
        self.server.dispatch_command(
            self.server.command_sender,
            f"gamemode {cmd_mode} {format_player_name(player_name)}",
        )

    def _attr_core(self):
        """获取硬依赖 arc_attribute_core（玩家属性/buff 管理器）；找到后缓存。"""
        core = getattr(self, "_attr_core_cache", None)
        if core is not None:
            return core
        try:
            core = self.server.plugin_manager.get_plugin("arc_attribute_core")
        except Exception:
            return None
        if core is not None and callable(getattr(core, "api_apply_buff", None)):
            self._attr_core_cache = core
            self.logger.info(
                "[ARCShooterGame] 已接入 arc_attribute_core，对局 buff 交由属性核心统一管理"
            )
            return core
        return None

    def _apply_match_buffs(self, player: Player) -> None:
        """对局 buff（速度1 + 跳跃提升1）经属性核心 buff 队列下发。

        走 api_apply_buff 而非 /effect 命令：不顶掉其他插件挂的效果，
        对局结束 api_remove_buff 只撤自己来源（队列还有别人就自动回退）。
        """
        core = self._attr_core()
        if core is None:
            if not getattr(self, "_attr_core_missing_warned", False):
                self._attr_core_missing_warned = True
                self.logger.error(
                    "[ARCShooterGame] 未找到 arc_attribute_core（硬依赖），对局 buff 无法生效"
                )
            return
        for effect in ("speed", "jump_boost"):
            try:
                core.api_apply_buff(
                    player,
                    effect,
                    level=1,
                    duration=MATCH_BUFF_DURATION_SECONDS,
                    source="shooter:match",
                )
            except Exception as e:
                self.logger.error(f"[ARCShooterGame] apply match buff {effect} error: {e}")

    def _clear_match_effects(self, player_name: str) -> None:
        self._log_protect_end(player_name, "清场/离开对局")
        core = self._attr_core()
        if core is None:
            return
        player = self._get_player(player_name)
        if player is None:
            # 玩家已离线：属性核心在退出事件里清空其 buff 队列
            return
        for effect in ("speed", "jump_boost"):
            try:
                core.api_remove_buff(player, effect, source="shooter:match")
            except Exception as e:
                self.logger.error(f"[ARCShooterGame] remove match buff {effect} error: {e}")

    def _is_spawn_protected(self, player_name: str) -> bool:
        until = self._spawn_protect_until.get(player_name)
        if until is None:
            return False
        if time.time() >= until:
            return False
        return True

    def _apply_spawn_protect(
        self, player: Player, duration: Optional[float] = None,
        reason: str = "",
    ) -> None:
        """开启玩家无敌窗：无敌 + 发放弧光币（不冻结移速）。
        冻结（walk_speed=0）只在开局准备阶段需要，调用方应额外调用
        _set_preparation_freeze；复活场景不需要冻结，玩家复活即可自由行动。
        duration=None 时回退到开局长度（self._preparation_window_seconds）。

        `reason` 只用于日志：排查"打不动"时，必须能一眼看出这个无敌窗
        是哪条路开的（开局准备 / 复活 / 中途加入 / 重新加入）。
        """
        if duration is None:
            duration = self._preparation_window_seconds()
        if duration <= 0:
            return
        self._spawn_protect_until[player.name] = time.time() + float(duration)
        self._log_protect_start(player.name, float(duration), reason)
        self._give_arc_coin(player)
        lobby = self._lobby_of(player.name)
        if lobby is not None:
            self._apply_team_name_tag(player, lobby)

    @staticmethod
    def _fmt_clock(ts: Optional[float]) -> str:
        if not ts:
            return "?"
        return time.strftime("%H:%M:%S", time.localtime(ts))

    def _log_protect_start(self, player_name: str, duration: float,
                           reason: str) -> None:
        """无敌窗开始：谁、多久、为什么、到几点结束。"""
        self._spawn_protect_reason[player_name] = str(reason or "未标注")
        self._spawn_protect_started[player_name] = time.time()
        until = self._spawn_protect_until.get(player_name)
        self.logger.info(
            f"[无敌] {player_name} 开始 {duration:.1f}s"
            f"（来源 {reason or '未标注'}，到 {self._fmt_clock(until)}）")

    def _log_protect_end(self, player_name: str, why: str) -> None:
        """无敌窗结束：因为什么结束、持续了多久、还剩多少被取消。

        ⚠️ 这个方法自己会 `pop` 记账，调用方不要再 pop。
        """
        until = self._spawn_protect_until.pop(player_name, None)
        started = self._spawn_protect_started.pop(player_name, None)
        reason = self._spawn_protect_reason.pop(player_name, "")
        if until is None and started is None:
            return          # 本来就没有无敌窗，不用刷日志
        parts = [f"来源 {reason or '未标注'}"]
        if started is not None:
            parts.append(f"已持续 {max(0.0, time.time() - started):.1f}s")
        if until is not None:
            parts.append(f"取消时剩 {max(0.0, until - time.time()):.1f}s")
        self.logger.info(f"[无敌] {player_name} 结束（{why}）：" + "，".join(parts))

    def _set_preparation_freeze(self, player: Player) -> None:
        """将玩家移入准备时间窗（仅记账）。

        移速冻结已于 2026-09-05 按 OP 要求取消（准备时间允许自由跑），
        不再写任何移速；若将来恢复冻结，应通过 arc_attribute_core 的
        api_add_factor(player, "walk_speed", source="shooter:freeze", ...) 实现。
        """
        self._prep_frozen.add(player.name)

    def _clear_preparation_freeze(self, player: Player) -> None:
        if player.name not in self._prep_frozen:
            return
        self._prep_frozen.discard(player.name)

    def _enforce_preparation_freeze(self, lobby: Lobby) -> None:
        """已停用（2026-09-05）：准备时间不冻结移速。保留空实现兼容旧调用点。"""
        return

    def _player_is_sprinting(self, player: Player) -> bool:
        for attr in ("is_sprinting", "sprinting"):
            val = getattr(player, attr, None)
            if isinstance(val, bool):
                return val
            if callable(val):
                try:
                    return bool(val())
                except Exception:
                    continue
        return False

    def _update_sprint_name_tags(self, lobby: Lobby) -> None:
        """头顶 ID：冲刺或无敌时显示，其它时候清空。"""
        for ps in lobby.online_players():
            player = self._get_player(ps.name)
            if player is None:
                continue
            self._apply_team_name_tag(player, lobby)

    def _score_tip_team_name(self, lobby: Lobby, team_id: str, viewer_team: str) -> str:
        """底部比分：自己队伍名上色，对方保持白色。"""
        name = lobby.team_name(team_id)
        if team_id == viewer_team:
            color = TEAM_NAME_COLOR.get(team_id, "§f")
            return f"{color}{name}§r"
        return f"§f{name}§r"

    def _colored_label(self, text: str, team_id: Optional[str]) -> str:
        color = TEAM_NAME_COLOR.get(team_id or "", "§f")
        return f"{color}{text}"

    def _colored_team_name(self, lobby: Lobby, team_id: str) -> str:
        return self._colored_label(lobby.team_name(team_id), team_id)

    def _colored_player_name(self, lobby: Lobby, player_name: str) -> str:
        ps = lobby.players.get(player_name)
        team = ps.team if ps is not None else None
        return self._colored_label(player_name, team)

    def _broadcast_death_feed(
        self,
        lobby: Lobby,
        victim_name: str,
        killer_name: Optional[str],
        *,
        friendly: bool,
    ) -> None:
        victim = self._colored_player_name(lobby, victim_name)
        a_name = self._colored_team_name(lobby, TEAM_A)
        b_name = self._colored_team_name(lobby, TEAM_B)
        score_a = lobby.score_a
        score_b = lobby.score_b
        if killer_name:
            killer = self._colored_player_name(lobby, killer_name)
            if friendly:
                msg = self._t("DEATH_FEED_TK").format(
                    victim, killer, a_name, score_a, score_b, b_name
                )
            else:
                msg = self._t("DEATH_FEED").format(
                    victim, killer, a_name, score_a, score_b, b_name
                )
        else:
            msg = self._t("DEATH_FEED_SUICIDE").format(
                victim, a_name, score_a, score_b, b_name
            )
        self._broadcast(lobby, msg)

    def _broadcast(self, lobby: Lobby, message: str) -> None:
        for ps in lobby.online_players():
            player = self._get_player(ps.name)
            if player:
                player.send_message(message)

    def _broadcast_server(self, message: str) -> None:
        for player in self.server.online_players:
            player.send_message(message)

    # ------------------------------------------------------------------
    # 战报 → QQ 群
    # ------------------------------------------------------------------
    #
    # 发消息的接口只有群服互通插件（arc_qq_sync_astrbot）有，枪战插件
    # 自己不发消息，但开赛/收尾只有它知道——所以在这儿叫群服互通插件
    # 代发。任何一步失败都静默跳过：战报是锦上添花，不能反过来把对局
    # 搞崩。

    #: settings.yml 里的开关名。
    QQ_REPORT_ENABLED_KEY = "QQ_REPORT_ENABLED"
    QQ_REPORT_START_KEY = "QQ_REPORT_START"
    QQ_REPORT_END_KEY = "QQ_REPORT_END"

    #: ``/gs report <目标> <on|off>`` 的目标名 → settings.yml 键。
    #: ``start`` = 开局播报（房间创建时那条），``end`` = 终局战报。
    QQ_REPORT_TARGETS = {
        "start": QQ_REPORT_START_KEY,
        "end": QQ_REPORT_END_KEY,
        "all": QQ_REPORT_ENABLED_KEY,
    }

    def _qq_report_flag(self, key: str) -> bool:
        """读 settings.yml 里的开关（1/0、true/false 都认）。"""
        store = getattr(self, "config_store", None)
        settings = getattr(store, "settings", None)
        if settings is None:
            return False
        try:
            raw = settings.GetSetting(key)
        except Exception:
            return False
        if raw is None:
            return False
        return str(raw).strip().lower() not in ("0", "false", "no", "off", "")

    def _qq_report_set_flag(self, key: str, value: bool) -> bool:
        """把开关写回 settings.yml（立即生效，且重启后仍然生效）。

        ``SettingManager.SetSetting`` 会重写整个 settings.yml，所以这里
        直接调它——不要自己拼文件，那会漏掉别的键。
        """
        store = getattr(self, "config_store", None)
        settings = getattr(store, "settings", None)
        if settings is None:
            return False
        try:
            settings.SetSetting(key, "1" if value else "0")
        except Exception as exc:
            self._safe_log(
                "warning",
                "[ARCShooterGame] 写入群消息开关失败 {0}: {1}".format(key, exc))
            return False
        return True

    def _handle_report_command(self, sender: CommandSender,
                               args: list[str]) -> None:
        """``/gs report [start|end|all] [on|off]``：查/切群消息开关。

        为什么要有这条命令：以前只能手动改 settings.yml 再重启（或
        ``/gs reload``）才关得掉战报。群里太吵时服主想立刻闭嘴，
        不该被一次重启卡住。

        ``/gs report``（不带参数）= 看当前状态。
        """
        if not self._is_op(sender):
            sender.send_message(self._t("CMD_NO_PERMISSION"))
            return
        store = getattr(self, "config_store", None)
        settings = getattr(store, "settings", None)
        if settings is None:
            sender.send_message(self._t("RELOAD_FAIL").format("设置未就绪"))
            return

        def _onoff(key: str) -> str:
            return "§a开" if self._qq_report_flag(key) else "§c关"

        # 不带参数 = 只看状态
        if not args:
            sender.send_message(self._t("REPORT_STATUS").format(
                _onoff(self.QQ_REPORT_START_KEY),
                _onoff(self.QQ_REPORT_END_KEY),
                _onoff(self.QQ_REPORT_ENABLED_KEY),
            ))
            return

        target = str(args[0] or "").strip().lower()
        key = self.QQ_REPORT_TARGETS.get(target)
        if key is None:
            sender.send_message(self._t("REPORT_BAD_TARGET").format(target))
            return

        # 只给了目标、没给开关值 → 报这个目标当前的状态
        if len(args) < 2:
            sender.send_message(self._t("REPORT_STATUS").format(
                _onoff(self.QQ_REPORT_START_KEY),
                _onoff(self.QQ_REPORT_END_KEY),
                _onoff(self.QQ_REPORT_ENABLED_KEY),
            ))
            return

        raw = str(args[1] or "").strip().lower()
        if raw in ("on", "1", "true", "yes", "enable", "开"):
            value = True
        elif raw in ("off", "0", "false", "no", "disable", "关"):
            value = False
        else:
            sender.send_message(self._t("REPORT_BAD_VALUE").format(raw))
            return

        if not self._qq_report_set_flag(key, value):
            sender.send_message(self._t("RELOAD_FAIL").format("写入设置失败"))
            return
        label = {
            self.QQ_REPORT_START_KEY: "开局播报（房间创建）",
            self.QQ_REPORT_END_KEY: "终局战报",
            self.QQ_REPORT_ENABLED_KEY: "总开关",
        }.get(key, key)
        sender.send_message(self._t("REPORT_SET_OK").format(
            label, "§a开" if value else "§c关"))
        sender.send_message(self._t("REPORT_SAVED"))

    def _qq_send_report(self, text: str) -> bool:
        """把一段战报文本发进 QQ 群（经群服互通插件）。

        事件类型用 ``custom``——中枢按"自定义播报"原样转发，前面自动
        带服务器名（``[弧光枪械战争服务器]``）。force_text=True 让多行
        战报按我们排好的样子原样出去，不让中枢再排一遍。
        """
        if not text:
            return False
        try:
            pm = getattr(self.server, "plugin_manager", None)
            plug = pm.get_plugin("arc_qq_sync_astrbot") if pm else None
        except Exception:
            plug = None
        fn = getattr(plug, "api_send_event", None)
        if not callable(fn):
            return False
        try:
            try:
                fn("custom", "弧光枪战", "弧光枪战", message=text,
                   force_text=True)
            except TypeError:
                # 老版本没有 force_text / message 关键字
                fn("custom", "弧光枪战", "弧光枪战", text)
        except Exception as exc:
            self._safe_log("warning", "[ARCShooterGame] 战报转发失败: {0}".format(exc))
            return False
        return True

    def _qq_report_start(self, lobby: Lobby) -> None:
        """开赛瞬间发一条开局播报。"""
        if not self._qq_report_flag(self.QQ_REPORT_ENABLED_KEY):
            return
        if not self._qq_report_flag(self.QQ_REPORT_START_KEY):
            return
        try:
            text = qq_report.build_start_report(
                lobby,
                map_label=self._lobby_map_label(lobby),
                mode_label=self._lobby_mode_label(lobby),
            )
        except Exception as exc:
            self._safe_log("warning",
                           "[ARCShooterGame] 开局战报生成失败: {0}".format(exc))
            return
        if self._qq_send_report(text):
            self._safe_log("info", "[ARCShooterGame] 开局战报已转发到 QQ 群")

    def _qq_report_end(self, lobby: Lobby, winner: Optional[str], *,
                       timed_out: bool = False) -> None:
        """对局结束瞬间发一条终局战报。

        必须在 ``_end_match`` **最前面**调：那边会把大厅摘掉（lobbies.pop），
        晚了就读不到终局比分了。
        """
        if not self._qq_report_flag(self.QQ_REPORT_ENABLED_KEY):
            return
        if not self._qq_report_flag(self.QQ_REPORT_END_KEY):
            return
        # 没胜负也没超时 = 人走光 / 插件停服导致的大厅解散，不是一局。
        if not winner and not timed_out:
            return
        try:
            text = qq_report.build_end_report(
                lobby, winner,
                timed_out=timed_out,
                map_label=self._lobby_map_label(lobby),
            )
        except Exception as exc:
            self._safe_log("warning",
                           "[ARCShooterGame] 终局战报生成失败: {0}".format(exc))
            return
        if self._qq_send_report(text):
            self._safe_log("info", "[ARCShooterGame] 终局战报已转发到 QQ 群")

    def _notify_lobby_members_joined(
        self, lobby: Lobby, joiner_name: str, count: int, max_players: int
    ) -> None:
        for ps in lobby.online_players():
            if ps.name == joiner_name:
                continue
            member = self._get_player(ps.name)
            if member is None:
                continue
            if ps.name == lobby.admin:
                self._notify(
                    member,
                    self._t("LOBBY_PLAYER_JOINED_ADMIN").format(joiner_name, count, max_players),
                )
            else:
                self._notify(
                    member,
                    self._t("LOBBY_PLAYER_JOINED").format(joiner_name, count, max_players),
                )

    def _notify_lobby_members_left(self, lobby: Lobby, leaver_name: str) -> None:
        count = lobby.player_count()
        max_players = lobby.max_per_team * 2
        for ps in lobby.online_players():
            member = self._get_player(ps.name)
            if member is None:
                continue
            if ps.name == lobby.admin:
                self._notify(
                    member,
                    self._t("LOBBY_PLAYER_LEFT_ADMIN").format(leaver_name, count, max_players),
                )
            else:
                self._notify(
                    member,
                    self._t("LOBBY_PLAYER_LEFT").format(leaver_name, count, max_players),
                )
        self._refresh_lobby_menus(lobby)

    def _killer_name_from_source(self, source: Any) -> Optional[str]:
        if source is None:
            return None
        for attr in ("actor", "damaging_actor", "damaging_entity", "entity", "attacker"):
            name = _actor_player_name(getattr(source, attr, None))
            if name:
                return name
        return None

    def _mode_label(self, mode: str) -> str:
        text = self._t(f"MODE_{mode}")
        return text if text and text != f"MODE_{mode}" else mode

    def _lobby_status_label(self, lobby: Lobby) -> str:
        if lobby.state == STATE_LOBBY:
            return self._t("LOBBY_STATUS_WAITING")
        if lobby.state == STATE_COUNTDOWN:
            return self._t("LOBBY_STATUS_COUNTDOWN")
        if lobby.state == STATE_BUYING:
            return self._t("LOBBY_STATUS_BUYING")
        return self._t("LOBBY_STATUS_PLAYING")

    def _lobby_dissolve_countdown_text(self, lobby: Lobby) -> str:
        """大厅未开局自动解散的倒计时（与比赛时长无关）。"""
        timeout = self.config_store.lobby_timeout() if self.config_store else 900
        remain = max(0, int(timeout - (time.time() - lobby.lobby_started_at)))
        minutes, seconds = divmod(remain, 60)
        return f"{minutes:02d}:{seconds:02d}"

    def _sync_lobby_map_cfg_from_store(self, lobby: Lobby) -> None:
        """等待中的大厅从配置库刷新地图规则，避免 OP 改时长后界面仍显示旧值。"""
        if self.config_store is None or lobby.state != STATE_LOBBY:
            return
        if not lobby.map_id or not lobby.mode:
            return
        map_cfg = self.config_store.maps.get(lobby.map_id)
        if map_cfg is None:
            return
        lobby.set_map_and_mode(map_cfg, lobby.mode)

    def _sync_lobbies_for_map(self, map_id: str) -> None:
        for lobby in list(self.lobbies.values()):
            if lobby.map_id == map_id and lobby.state == STATE_LOBBY:
                self._sync_lobby_map_cfg_from_store(lobby)
                self._refresh_lobby_menus(lobby)

    def _lobby_rules_block(self, lobby: Lobby) -> str:
        self._sync_lobby_map_cfg_from_store(lobby)
        if lobby.map_cfg:
            target = lobby.target_score
            match_min = lobby.match_time_minutes
            team_cap = lobby.max_per_team
        else:
            target = match_min = team_cap = "-"
        lines = [
            self._t("LOBBY_LINE_MAP").format(self._lobby_map_label(lobby)),
            self._t("LOBBY_LINE_MODE").format(self._lobby_mode_label(lobby)),
            self._t("LOBBY_LINE_ADMIN").format(lobby.admin or "-"),
            self._t("LOBBY_LINE_LOBBY_TIMEOUT").format(self._lobby_dissolve_countdown_text(lobby)),
            self._t("LOBBY_LINE_TARGET").format(target),
            self._t("LOBBY_LINE_MATCH_TIME").format(match_min),
            self._t("LOBBY_LINE_TEAM_CAP").format(team_cap),
            "",
            self._team_block(lobby, TEAM_A),
        ]
        if lobby.active_mode != "ffa":
            # 个人死斗全员在红池，没有第二队可显示
            lines.append(self._team_block(lobby, TEAM_B))
        return "\n".join(lines)

    def _team_block(self, lobby: Lobby, team_id: str) -> str:
        names = [p.name for p in lobby.online_players() if p.team == team_id]
        body = "、".join(names) if names else self._t("NO_PLAYER")
        return self._t("TEAM_LINE").format(
            lobby.team_name(team_id),
            lobby.team_count(team_id),
            lobby.max_per_team,
            body,
        )

    def _lobby_map_label(self, lobby: Lobby) -> str:
        if lobby.map_cfg:
            return str(lobby.map_cfg.get("display_name") or lobby.map_id)
        if lobby.prefer_random_map:
            return self._t("LOBBY_RANDOM_MAP")
        return self._t("LOBBY_LIST_NO_MAP")

    def _lobby_mode_label(self, lobby: Lobby) -> str:
        if lobby.mode:
            return self._mode_label(lobby.mode)
        if lobby.prefer_random_mode:
            return self._t("LOBBY_RANDOM_MODE")
        return self._t("LOBBY_LIST_NO_MODE")

    def _team_name_tag(self, player_name: str, team_id: str, *, invincible: bool = False) -> str:
        color = TEAM_NAME_COLOR.get(team_id, "§f")
        name_line = f"{color}{player_name}"
        if not invincible:
            return name_line
        prefix = self._t("NAME_TAG_INVINCIBLE")
        return f"{prefix}\n{name_line}"

    def _apply_team_name_tag(self, player: Player, lobby: Lobby) -> None:
        ps = lobby.players.get(player.name)
        if ps is None:
            return
        if player.name not in self._saved_name_tags:
            self._saved_name_tags[player.name] = str(getattr(player, "name_tag", "") or "")
        try:
            invincible = lobby.state == STATE_BUYING or self._is_spawn_protected(player.name)
            # 冲刺或无敌时显示名牌；其它时候隐藏
            if invincible or self._player_is_sprinting(player):
                player.name_tag = self._team_name_tag(
                    player.name,
                    ps.team,
                    invincible=invincible,
                )
            elif str(getattr(player, "name_tag", "") or "") != "":
                player.name_tag = ""
        except Exception as e:
            self._safe_log("warning", f"[ARCShooterGame] set name_tag for {player.name}: {e}")

    def _restore_name_tag(self, player: Player) -> None:
        saved = self._saved_name_tags.pop(player.name, None)
        try:
            core = self.server.plugin_manager.get_plugin("arc_core")
            if core is not None and hasattr(core, "_update_player_name_tag"):
                core._update_player_name_tag(player)
                return
        except Exception as e:
            self._safe_log("warning", f"[ARCShooterGame] restore name_tag via arc_core for {player.name}: {e}")
        if saved is not None:
            try:
                player.name_tag = saved
            except Exception:
                pass

    def _apply_lobby_name_tags(self, lobby: Lobby) -> None:
        for ps in lobby.online_players():
            member = self._get_player(ps.name)
            if member is not None:
                self._apply_team_name_tag(member, lobby)

    def _refresh_lobby_menus(self, lobby: Lobby, delay: int = 5) -> None:
        if lobby.state != STATE_LOBBY:
            return
        for ps in lobby.online_players():
            member = self._get_player(ps.name)
            if member is not None:
                self._schedule_lobby_menu(member, lobby, delay=delay)

    def _reason_status_text(self, reason: str) -> str:
        key_map = {
            "reason_missing_region": "MAP_STATUS_MISSING_REGION",
            "reason_no_modes": "MAP_STATUS_NO_MODES",
            "reason_missing_spawn_a": "MAP_STATUS_MISSING_SPAWN_A",
            "reason_missing_spawn_b": "MAP_STATUS_MISSING_SPAWN_B",
            "reason_unimplemented": "MAP_STATUS_UNIMPLEMENTED",
            "reason_mode_not_found": "MAP_STATUS_MODE_NOT_FOUND",
        }
        return self._t(key_map.get(reason, "MAP_STATUS_MODE_NOT_FOUND"))

    def _map_status_label(self, map_cfg: Dict[str, Any]) -> str:
        if playable_modes(map_cfg):
            return self._t("MAP_STATUS_READY")
        reasons = map_incomplete_reasons(map_cfg)
        if not reasons:
            return self._t("MAP_STATUS_READY")
        return self._reason_status_text(reasons[0])

    def _mode_button_label(self, map_cfg: Dict[str, Any], mode: str) -> str:
        mode_cfg = get_mode_config(map_cfg, mode)
        minutes = int(mode_cfg.get("match_time_minutes") or 5) if mode_cfg else 5
        label = self._mode_label(mode)
        if mode_playable(map_cfg, mode):
            return self._t("MODE_BUTTON_READY").format(label, minutes)
        reasons = mode_incomplete_reasons(map_cfg, mode)
        issue = self._reason_status_text(reasons[0]) if reasons else self._t("MAP_STATUS_MODE_NOT_FOUND")
        return self._t("MODE_BUTTON_ISSUE").format(label, issue)

    def _format_map_pos(self, point: Any) -> str:
        if not point or not isinstance(point, dict):
            return self._t("MAP_POS_UNSET")
        try:
            return self._t("MAP_POS_FMT").format(float(point["x"]), float(point["y"]), float(point["z"]))
        except (KeyError, TypeError, ValueError):
            return self._t("MAP_POS_UNSET")

    def _map_mode_status_lines(self, map_cfg: Dict[str, Any]) -> str:
        lines: List[str] = []
        for mode_cfg in map_cfg.get("modes") or []:
            mode = str(mode_cfg.get("mode") or "")
            label = self._mode_label(mode)
            if mode_playable(map_cfg, mode):
                minutes = int(mode_cfg.get("match_time_minutes") or 5)
                lines.append(self._t("MAP_MODE_LINE_READY").format(label, minutes))
            else:
                reasons = mode_incomplete_reasons(map_cfg, mode)
                issue = self._reason_status_text(reasons[0]) if reasons else self._t("MAP_STATUS_MODE_NOT_FOUND")
                lines.append(self._t("MAP_MODE_LINE").format(label, issue))
        return "\n".join(lines) if lines else self._t("MAP_MODES_NONE")

    def _lobby_hint_text(self, lobby: Lobby) -> str:
        if lobby.prefer_random_map:
            return self._t("LOBBY_CONTENT_HINT").format(self._t("LOBBY_HINT_RANDOM"))
        if not lobby.map_id:
            return self._t("LOBBY_CONTENT_HINT").format(self._t("LOBBY_HINT_NEED_MAP"))
        if not lobby.mode:
            return self._t("LOBBY_CONTENT_HINT").format(self._t("LOBBY_HINT_NEED_MODE"))
        return self._t("LOBBY_CONTENT_HINT").format(self._t("LOBBY_HINT_READY"))

    def _map_select_button_label(self, map_cfg: Dict[str, Any]) -> str:
        name = str(map_cfg.get("display_name") or map_cfg["id"])
        modes = playable_modes(map_cfg)
        if len(modes) == 1:
            mode_cfg = get_mode_config(map_cfg, modes[0])
            minutes = int(mode_cfg.get("match_time_minutes") or 5) if mode_cfg else 5
            return self._t("MAP_SELECT_BUTTON_DETAIL").format(name, self._mode_label(modes[0]), minutes)
        if len(modes) > 1:
            return self._t("MAP_SELECT_BUTTON_MULTI").format(name, len(modes))
        return self._t("MAP_SELECT_BUTTON").format(name)

    # ---------- shop / weapon acquire ----------

    def _acquire_strategy(self, lobby: Lobby) -> WeaponAcquireStrategy:
        return resolve_acquire_strategy(lobby.map_cfg)

    def _slot_capacities(self) -> SlotCapacities:
        assert self.config_store is not None
        return SlotCapacities.from_layout(self.config_store.layout())

    def _default_weapons(self) -> Dict[str, str]:
        if self.config_store is None:
            return {}
        return self.config_store.default_weapons()

    def _player_level(self, name: str) -> int:
        if self.career_store is None or self.config_store is None:
            return 0
        stats = self.career_store.get(name)
        return level_from_xp(
            stats.xp,
            xp_per_level=self.config_store.xp_per_level(),
            max_level=self.config_store.max_level(),
        )

    def _gadget_slot_count(self) -> int:
        if self.config_store is None:
            return 2
        return max(0, self._slot_capacities().gadget)

    def _assign_match_loadout(self, ps: Any, lobby: Lobby) -> None:
        strategy = self._acquire_strategy(lobby)
        weapons = self.config_store.weapons if self.config_store else {}
        defaults = self._default_weapons()
        saved = None
        if self.loadout_store is not None:
            saved = self.loadout_store.get(ps.name, defaults=defaults)
        strategy.assign_on_match_start(
            ps,
            weapons,
            lobby.map_cfg or {},
            defaults=defaults,
            saved_loadout=saved,
            player_level=self._player_level(ps.name),
            gadget_slots=self._gadget_slot_count(),
        )

    def _reapply_active_loadout(self, player: Player, lobby: Lobby) -> None:
        """无敌窗内切换预设后立刻刷新背包。"""
        ps = lobby.players.get(player.name)
        if ps is None:
            return
        self._assign_match_loadout(ps, lobby)
        self._clear_player(player.name)
        clear_armor(player)
        self._restore_player_loadout(player, lobby, gadgets=True)
        self._give_arc_coin(player)
        name = self._player_name(player)
        lobby_id = lobby.lobby_id
        if name:
            try:
                self.server.scheduler.run_task(
                    self,
                    lambda n=name, lid=lobby_id: self._apply_owned_weapon_ammo_by_name(n, lid),
                    delay=3,
                )
            except Exception:
                if self._is_valid_player(player):
                    self._apply_owned_weapon_ammo(player, ps)

    def _apply_purchase_items(
        self,
        player: Player,
        weapon: Dict[str, Any],
        *,
        old_id: Optional[str],
        slot_index: int,
    ) -> None:
        assert self.config_store is not None
        layout = self.config_store.layout()
        wtype = str(weapon.get("type") or "")
        if wtype == "armor":
            if old_id and old_id in self.config_store.weapons:
                remove_armor_extras(player, self.config_store.weapons[old_id].get("extras") or {})
            apply_armor_extras(player, weapon.get("extras") or {}, int(weapon.get("data") or 0))
            return
        if old_id and old_id in self.config_store.weapons:
            old = self.config_store.weapons[old_id]
            for extra_id, extra_count in (old.get("extras") or {}).items():
                remove_item_count(player, extra_id, extra_count)
        start, end = slot_range(layout, wtype)
        if end <= start:
            return
        slot = start + slot_index
        if slot >= end:
            return
        set_slot_item(
            player,
            slot,
            weapon["item"],
            int(weapon.get("amount") or 1),
            int(weapon.get("data") or 0),
        )
        reserved = int(layout["reserved"])
        for extra_id, extra_count in (weapon.get("extras") or {}).items():
            give_to_end_slots(player, extra_id, extra_count, reserved, 0)
        self._apply_weapon_ammo(player, weapon)

    def _buy_weapon(self, player: Player, weapon_id: str) -> None:
        assert self.config_store is not None
        lobby = self._lobby_of(player.name)
        if lobby is None or lobby.state not in (STATE_BUYING, STATE_PLAYING):
            player.send_message(self._t("SHOP_NOT_IN_MATCH"))
            return
        if not self._can_use_purchase_ui(player):
            player.send_message(self._t("PURCHASE_ONLY_INVULN"))
            return
        strategy = self._acquire_strategy(lobby)
        if not strategy.uses_shop:
            player.send_message(self._t("SHOP_USE_ARMORY"))
            return
        weapon = self.config_store.weapons.get(weapon_id)
        if weapon is None:
            player.send_message(self._t("BUY_FAIL_UNKNOWN"))
            return
        ps = lobby.players.get(player.name)
        if ps is None:
            return
        outcome = strategy.purchase(
            ps,
            weapon,
            self.config_store.weapons,
            self._slot_capacities(),
            default_weapons=self._default_weapons(),
        )
        wtype = str(weapon.get("type") or "")
        wcat = str(weapon.get("category") or "")
        if not outcome.ok:
            if outcome.reason == REASON_ALREADY_OWNED:
                player.send_message(self._t("BUY_ALREADY_OWNED").format(weapon["display_name"]))
            elif outcome.reason == REASON_NO_SLOT:
                player.send_message(self._t("SHOP_NO_SLOT"))
            elif outcome.reason == REASON_INSUFFICIENT:
                player.send_message(self._t("BUY_FAIL_POINTS").format(outcome.pay, ps.points))
            elif outcome.reason == REASON_UNKNOWN:
                player.send_message(self._t("BUY_FAIL_UNKNOWN"))
            elif outcome.reason == REASON_DISABLED:
                player.send_message(self._t("SHOP_USE_ARMORY"))
            self._show_shop_weapons(player, wtype, wcat)
            return
        self._apply_purchase_items(
            player,
            weapon,
            old_id=outcome.old_id,
            slot_index=outcome.slot_index,
        )
        if outcome.credit > 0:
            if outcome.pay > 0:
                player.send_message(
                    self._t("BUY_OK_UPGRADE").format(weapon["display_name"], outcome.pay, outcome.points_left)
                )
            elif outcome.pay < 0:
                player.send_message(
                    self._t("BUY_OK_DOWNGRADE").format(
                        weapon["display_name"], -outcome.pay, outcome.points_left
                    )
                )
            else:
                player.send_message(
                    self._t("BUY_OK_SWAP").format(weapon["display_name"], outcome.points_left)
                )
        else:
            player.send_message(self._t("BUY_OK").format(weapon["display_name"], outcome.points_left))
        self._show_shop_weapons(player, wtype, wcat)

    # ---------- ui ----------

    def _show_root_menu_by_name(self, player_name: str) -> None:
        player = self._get_player(player_name)
        if player is None:
            return
        self._show_root_menu(player)

    def _show_lobby_menu_by_name(self, player_name: str, lobby_id: str) -> None:
        player = self._get_player(player_name)
        if player is None:
            return
        lobby = self.lobbies.get(lobby_id)
        if lobby is None:
            return
        self._show_lobby_menu(player, lobby)

    def _show_match_result_form_by_name(self, player_name: str, content: str) -> None:
        player = self._get_player(player_name)
        if player is None:
            return
        self._show_match_result_form(player, content)

    def _show_root_menu(self, player: Player) -> None:
        if not self._is_valid_player(player):
            return
        lobby = self._lobby_of(player.name)
        if lobby is not None:
            if lobby.state in (STATE_LOBBY, STATE_COUNTDOWN):
                self._show_lobby_menu(player, lobby)
            else:
                self._show_match_menu(player, lobby)
            return
        try:
            form = ActionForm(title=self._t("MENU_TITLE"), content=self._t("MENU_CONTENT"))
            form.add_button(
                "⚡ 快速开始（有房就进，没房随机开）",
                on_click=lambda sender: self._handle_quick_join(sender),
            )
            form.add_button(self._t("BTN_LOBBY_LIST"), on_click=lambda sender: self._show_lobby_list(sender))
            form.add_button(self._t("BTN_SHOOTING_RANGE"), on_click=lambda sender: self._enter_shooting_range(sender))
            form.add_button(self._t("BTN_ARMORY"), on_click=lambda sender: self._show_armory(sender))
            form.add_button(self._t("BTN_LEADERBOARD"), on_click=lambda sender: self._show_kd_leaderboard(sender))
            form.add_button(self._t("BTN_PROFILE"), on_click=lambda sender: self._show_profile(sender))
            if self._is_op(player):
                form.add_button(self._t("BTN_CONFIG_MAPS"), on_click=lambda sender: self._show_config_maps(sender))
                form.add_button(
                    self._t("BTN_SET_ARMOR_A"),
                    on_click=lambda sender: self._set_team_default_armor(sender, TEAM_A),
                )
                form.add_button(
                    self._t("BTN_SET_ARMOR_B"),
                    on_click=lambda sender: self._set_team_default_armor(sender, TEAM_B),
                )
            form.add_button(self._t("CLOSE"), on_click=lambda sender: None)
            self._send_form(player, form)
        except Exception as e:
            self._safe_log("error", f"[ARCShooterGame] root menu: {e}\n{traceback.format_exc()}")
            player.send_message(self._t("PANEL_ERROR"))

    def _set_team_default_armor(self, player: Player, team_id: str) -> None:
        """OP 一键：把身上穿戴的铠甲存为红/蓝方默认铠甲（写入 settings.yml）。"""
        if not self._is_op(player):
            player.send_message(self._t("CMD_NO_PERMISSION"))
            return
        if self.config_store is None:
            player.send_message(self._t("PANEL_ERROR"))
            return
        worn = read_player_armor(player)
        if not worn:
            player.send_message(self._t("ARMOR_SET_EMPTY"))
            self._show_root_menu(player)
            return
        team_label = self._t("TEAM_NAME_A") if team_id == TEAM_A else self._t("TEAM_NAME_B")
        try:
            self.config_store.set_default_team_armor(team_id, worn)
        except Exception as e:
            self._safe_log(
                "error",
                f"[ARCShooterGame] set team default armor ({team_id}) failed: {e}\n{traceback.format_exc()}",
            )
            player.send_message(self._t("ARMOR_SET_FAIL").format(team_label))
            self._show_root_menu(player)
            return
        parts = []
        for slot, info in worn.items():
            parts.append(f"§f{self._t('ARMOR_SLOT_' + slot.upper())} §6{info.get('type', '')}")
        player.send_message(self._t("ARMOR_SET_OK").format(team_label, "\n".join(parts)))
        self._show_root_menu(player)

    def _show_kd_leaderboard(self, player: Player, page: int = 0) -> None:
        try:
            if self.career_store is None:
                player.send_message(self._t("LEADERBOARD_UNAVAILABLE"))
                return
            ranked = self.career_store.list_ranked_by_kd()
            page_size = 12
            total = len(ranked)
            page_count = max(1, (total + page_size - 1) // page_size) if total else 1
            page = max(0, min(int(page), page_count - 1))
            if not ranked:
                body = self._t("LEADERBOARD_EMPTY")
            else:
                start = page * page_size
                chunk = ranked[start : start + page_size]
                lines = []
                for i, stats in enumerate(chunk):
                    rank = start + i + 1
                    color = self._rarity_color(stats.title_rarity)
                    lines.append(
                        self._t("LEADERBOARD_LINE").format(
                            rank,
                            stats.name,
                            f"{stats.kd:.2f}",
                            color,
                            stats.title_rarity,
                            stats.title_name,
                        )
                    )
                body = "\n".join(lines)
            form = ActionForm(
                title=self._t("LEADERBOARD_TITLE"),
                content=self._t("LEADERBOARD_CONTENT").format(
                    total, page + 1, page_count, body
                ),
            )
            if page > 0:
                form.add_button(
                    self._t("BTN_PREV_PAGE"),
                    on_click=lambda sender, p=page - 1: self._show_kd_leaderboard(sender, p),
                )
            if page + 1 < page_count:
                form.add_button(
                    self._t("BTN_NEXT_PAGE"),
                    on_click=lambda sender, p=page + 1: self._show_kd_leaderboard(sender, p),
                )
            form.add_button(self._t("BACK"), on_click=lambda sender: self._show_root_menu(sender))
            self._send_form(player, form)
        except Exception as e:
            self._safe_log("error", f"[ARCShooterGame] leaderboard: {e}\n{traceback.format_exc()}")
            player.send_message(self._t("PANEL_ERROR"))

    def _profile_content(self, stats) -> str:
        rarity = stats.title_rarity
        title = stats.title_name
        color = self._rarity_color(rarity)
        xp_per = self.config_store.xp_per_level() if self.config_store else 100
        max_lv = self.config_store.max_level() if self.config_store else 100
        level, into, per = xp_progress(stats.xp, xp_per_level=xp_per, max_level=max_lv)
        if level >= max_lv:
            level_line = self._t("PROFILE_LINE_LEVEL_MAX").format(level, stats.xp)
        else:
            level_line = self._t("PROFILE_LINE_LEVEL").format(level, into, per)
        lines = [
            self._t("PROFILE_LINE_WIN_RATE").format(f"{stats.win_rate:.1f}"),
            self._t("PROFILE_LINE_MVP_RATE").format(f"{stats.mvp_rate:.1f}"),
            self._t("PROFILE_LINE_KD_ONLY").format(f"{stats.kd:.2f}"),
            self._t("PROFILE_LINE_KILLS").format(stats.kills),
            "",
            level_line,
            self._t("PROFILE_LINE_DEATHS").format(stats.deaths),
            self._t("PROFILE_LINE_MATCHES").format(
                stats.matches, stats.wins, stats.losses, stats.draws
            ),
            self._t("PROFILE_LINE_MVP").format(
                stats.mvps, stats.win_mvps, stats.lose_mvps
            ),
            self._t("PROFILE_LINE_TITLE").format(color, rarity, title),
            "",
            self._t("PROFILE_WEAPON_HEADER"),
        ]
        if not stats.weapon_kills:
            lines.append(self._t("PROFILE_WEAPON_EMPTY"))
        else:
            for wid, kills in list(stats.weapon_kills.items())[:12]:
                lines.append(
                    self._t("PROFILE_WEAPON_LINE").format(
                        self._weapon_display_name(wid), kills
                    )
                )
        return "\n".join(lines)

    def _show_profile(self, player: Player) -> None:
        try:
            if self.career_store is None:
                player.send_message(self._t("PROFILE_UNAVAILABLE"))
                return
            stats = self.career_store.get(player.name)
            # 打开面板时同步头衔（含见习枪手）
            self._sync_kd_titles(player, stats.kd)
            form = ActionForm(
                title=self._t("PROFILE_TITLE").format(player.name),
                content=self._profile_content(stats),
            )
            form.add_button(self._t("BACK"), on_click=lambda sender: self._show_root_menu(sender))
            self._send_form(player, form)
        except Exception as e:
            self._safe_log("error", f"[ARCShooterGame] profile: {e}\n{traceback.format_exc()}")
            player.send_message(self._t("PANEL_ERROR"))

    def _show_lobby_list(self, player: Player) -> None:
        try:
            lobbies = list(self.lobbies.values())
            content = self._t("LOBBY_LIST_CONTENT") if lobbies else self._t("LOBBY_LIST_EMPTY")
            form = ActionForm(title=self._t("LOBBY_LIST_TITLE"), content=content)
            for lobby in lobbies:
                label = self._t("LOBBY_LIST_BUTTON").format(
                    lobby.admin or "-",
                    self._lobby_map_label(lobby),
                    self._lobby_mode_label(lobby),
                    lobby.player_count(),
                    self._lobby_status_label(lobby),
                )
                lid = lobby.lobby_id
                form.add_button(label, on_click=lambda sender, i=lid: self._join_lobby(sender, i))
            form.add_button(self._t("BTN_CREATE_LOBBY"), on_click=lambda sender: self._create_lobby(sender))
            form.add_button(self._t("BACK"), on_click=lambda sender: self._show_root_menu(sender))
            self._send_form(player, form)
        except Exception as e:
            self._safe_log("error", f"[ARCShooterGame] lobby list: {e}\n{traceback.format_exc()}")
            player.send_message(self._t("PANEL_ERROR"))

    def _show_lobby_menu(self, player: Player, lobby: Lobby) -> None:
        try:
            count = lobby.player_count()
            max_players = lobby.max_per_team * 2
            player_list = "、".join(ps.name for ps in lobby.online_players()) or self._t("NO_PLAYER")
            content = (
                self._t("LOBBY_PLAYER_COUNT").format(count, max_players)
                + "\n"
                + self._t("LOBBY_PLAYER_LIST").format(player_list)
                + "\n\n"
                + self._lobby_hint_text(lobby)
                + "\n\n"
                + self._lobby_rules_block(lobby)
            )
            form = ActionForm(title=self._t("LOBBY_TITLE"), content=content)
            is_admin = lobby.admin == player.name
            form.add_button(self._t("BTN_ARMORY"), on_click=lambda sender: self._show_armory(sender))
            if is_admin and lobby.state == STATE_LOBBY:
                if lobby.prefer_random_map:
                    map_mode_btn = self._t("BTN_SELECT_MAP_MODE")
                else:
                    map_mode_btn = self._t("BTN_CHANGE_MAP_MODE")
                form.add_button(
                    map_mode_btn,
                    on_click=lambda sender, lb=lobby: self._show_map_select(sender, lb),
                )
                form.add_button(self._t("BTN_START"), on_click=lambda sender, lb=lobby: self._start_match(sender, lb))
                if lobby.active_mode != "ffa":
                    # 个人死斗没有分队概念，隐藏调整分队入口
                    form.add_button(self._t("BTN_ASSIGN"), on_click=lambda sender, lb=lobby: self._show_assign_menu(sender, lb))
                form.add_button(self._t("BTN_KICK"), on_click=lambda sender, lb=lobby: self._show_kick_menu(sender, lb))
            form.add_button(self._t("BTN_LEAVE"), on_click=lambda sender: self._handle_leave(sender, confirm_match=False))
            form.add_button(self._t("CLOSE"), on_click=lambda sender: None)
            self._send_form(player, form)
        except Exception as e:
            self._safe_log("error", f"[ARCShooterGame] lobby menu: {e}\n{traceback.format_exc()}")
            player.send_message(self._t("PANEL_ERROR"))

    def _show_map_select(self, player: Player, lobby: Lobby) -> None:
        if lobby.admin != player.name or lobby.state != STATE_LOBBY:
            player.send_message(self._t("CMD_NO_PERMISSION"))
            return
        assert self.config_store is not None
        candidates: List[Dict[str, Any]] = []
        for map_cfg in self.config_store.maps.values():
            if not has_region(map_cfg):
                continue
            if not playable_modes(map_cfg):
                continue
            if self._map_in_use(map_cfg["id"], exclude_lobby_id=lobby.lobby_id):
                continue
            candidates.append(map_cfg)
        form = ActionForm(title=self._t("MAP_SELECT_TITLE"), content=self._t("MAP_SELECT_CONTENT"))
        form.add_button(
            self._t("BTN_RANDOM_MAP_MODE"),
            on_click=lambda sender, lb=lobby: self._select_random_map_mode(sender, lb),
        )
        if not candidates:
            form = ActionForm(title=self._t("MAP_SELECT_TITLE"), content=self._t("MAP_SELECT_EMPTY"))
            form.add_button(
                self._t("BTN_RANDOM_MAP_MODE"),
                on_click=lambda sender, lb=lobby: self._select_random_map_mode(sender, lb),
            )
            form.add_button(self._t("BACK"), on_click=lambda sender, lb=lobby: self._show_lobby_menu(sender, lb))
            self._send_form(player, form)
            return
        for map_cfg in candidates:
            label = self._map_select_button_label(map_cfg)
            mid = map_cfg["id"]
            form.add_button(label, on_click=lambda sender, lb=lobby, m=mid: self._select_map(sender, lb, m))
        form.add_button(self._t("BACK"), on_click=lambda sender, lb=lobby: self._show_lobby_menu(sender, lb))
        self._send_form(player, form)

    def _map_display_name(self, map_id: Optional[str]) -> str:
        if not map_id or self.config_store is None:
            return str(map_id or "?")
        map_cfg = self.config_store.maps.get(map_id)
        if map_cfg:
            return str(map_cfg.get("display_name") or map_id)
        return str(map_id)

    def _notify_map_taken_and_reselect(self, player: Player, lobby: Lobby, map_id: str) -> None:
        """选图瞬间被占用：提示并让房主重新打开选图。"""
        player.send_message(self._t("MAP_SELECT_TAKEN").format(self._map_display_name(map_id)))
        # 自己仍记着这张图、但实际已被别人占用 → 清掉脏状态
        if lobby.map_id == map_id and self._map_in_use(map_id, exclude_lobby_id=lobby.lobby_id):
            lobby.set_prefer_random(map_=True, mode=True)
        self._show_map_select(player, lobby)

    def _try_claim_map(self, lobby: Lobby, map_id: str) -> Tuple[bool, Optional[Dict[str, Any]]]:
        """点击选图时再次校验占用，通过则立刻写入 map_id 占住。"""
        assert self.config_store is not None
        map_cfg = self.config_store.maps.get(map_id)
        if map_cfg is None or not has_region(map_cfg) or not playable_modes(map_cfg):
            return False, None
        if self._map_in_use(map_id, exclude_lobby_id=lobby.lobby_id):
            return False, map_cfg
        lobby.prefer_random_map = False
        lobby.map_id = map_id
        return True, map_cfg

    def _select_random_map_mode(self, player: Player, lobby: Lobby) -> None:
        if lobby.admin != player.name or lobby.state != STATE_LOBBY:
            player.send_message(self._t("CMD_NO_PERMISSION"))
            return
        lobby.set_prefer_random(map_=True, mode=True)
        player.send_message(self._t("MAP_SELECT_RANDOM_OK"))
        self._show_lobby_menu(player, lobby)

    def _select_map(self, player: Player, lobby: Lobby, map_id: str) -> None:
        assert self.config_store is not None
        if lobby.admin != player.name or lobby.state != STATE_LOBBY:
            player.send_message(self._t("CMD_NO_PERMISSION"))
            return
        map_cfg = self.config_store.maps.get(map_id)
        if map_cfg is None or not has_region(map_cfg) or not playable_modes(map_cfg):
            player.send_message(self._t("MAP_SELECT_NOT_READY"))
            self._show_map_select(player, lobby)
            return
        # 表单生成时可能空闲，点击时再验一次（防抢选）
        if self._map_in_use(map_id, exclude_lobby_id=lobby.lobby_id):
            self._notify_map_taken_and_reselect(player, lobby, map_id)
            return
        claimed, claimed_cfg = self._try_claim_map(lobby, map_id)
        if not claimed or claimed_cfg is None:
            # 极短窗口内再次被占用
            self._notify_map_taken_and_reselect(player, lobby, map_id)
            return
        map_cfg = claimed_cfg
        modes = playable_modes(map_cfg)
        if len(modes) == 1:
            lobby.prefer_random_mode = False
            ok, _reason = lobby.set_map_and_mode(map_cfg, modes[0])
            if ok:
                player.send_message(self._t("MAP_SELECT_OK").format(map_cfg.get("display_name") or map_id))
                player.send_message(self._t("MODE_SELECT_OK").format(self._mode_label(modes[0])))
                self._show_lobby_menu(player, lobby)
                return
            # 绑定失败则释放并重选
            lobby.set_prefer_random(map_=True, mode=True)
            player.send_message(self._t("MAP_SELECT_NOT_READY"))
            self._show_map_select(player, lobby)
            return
        lobby.prefer_random_mode = True
        lobby.mode = None
        lobby.map_cfg = None
        player.send_message(self._t("MAP_SELECT_OK").format(map_cfg.get("display_name") or map_id))
        self._show_mode_select(player, lobby)

    def _show_mode_select(self, player: Player, lobby: Lobby) -> None:
        if lobby.admin != player.name or lobby.state != STATE_LOBBY:
            player.send_message(self._t("CMD_NO_PERMISSION"))
            return
        assert self.config_store is not None
        if not lobby.map_id:
            player.send_message(self._t("START_NEED_MAP"))
            self._show_lobby_menu(player, lobby)
            return
        map_cfg = self.config_store.maps.get(lobby.map_id)
        if map_cfg is None:
            player.send_message(self._t("MAP_SELECT_NOT_READY"))
            self._show_lobby_menu(player, lobby)
            return
        modes = playable_modes(map_cfg)
        if not modes:
            form = ActionForm(title=self._t("MODE_SELECT_TITLE"), content=self._t("MODE_SELECT_EMPTY"))
            form.add_button(self._t("BACK"), on_click=lambda sender, lb=lobby: self._show_lobby_menu(sender, lb))
            self._send_form(player, form)
            return
        form = ActionForm(
            title=self._t("MODE_SELECT_TITLE"),
            content=self._t("MODE_SELECT_CONTENT").format(map_cfg.get("display_name") or map_cfg["id"]),
        )
        for mode in modes:
            label = self._t("MODE_SELECT_BUTTON").format(self._mode_label(mode))
            form.add_button(label, on_click=lambda sender, lb=lobby, m=mode: self._select_mode(sender, lb, m))
        form.add_button(self._t("BACK"), on_click=lambda sender, lb=lobby: self._show_lobby_menu(sender, lb))
        self._send_form(player, form)

    def _select_mode(self, player: Player, lobby: Lobby, mode: str) -> None:
        assert self.config_store is not None
        if lobby.admin != player.name or lobby.state != STATE_LOBBY:
            player.send_message(self._t("CMD_NO_PERMISSION"))
            return
        map_id = lobby.map_id or ""
        map_cfg = self.config_store.maps.get(map_id)
        if map_cfg is None:
            player.send_message(self._t("MAP_SELECT_NOT_READY"))
            self._show_lobby_menu(player, lobby)
            return
        # 选模式前再确认该图仍由本大厅占用（防止异常状态）
        if self._map_in_use(map_id, exclude_lobby_id=lobby.lobby_id):
            self._notify_map_taken_and_reselect(player, lobby, map_id)
            return
        ok, reason = lobby.set_map_and_mode(map_cfg, mode)
        if not ok:
            player.send_message(self._t("MAP_SELECT_NOT_READY"))
            self._show_mode_select(player, lobby)
            return
        lobby.prefer_random_map = False
        lobby.prefer_random_mode = False
        player.send_message(self._t("MODE_SELECT_OK").format(self._mode_label(mode)))
        self._show_lobby_menu(player, lobby)

    def _show_assign_menu(self, player: Player, lobby: Lobby) -> None:
        if lobby.admin != player.name or lobby.state != STATE_LOBBY:
            player.send_message(self._t("CMD_NO_PERMISSION"))
            return
        form = ActionForm(title=self._t("ASSIGN_TITLE"), content=self._t("ASSIGN_CONTENT"))
        for ps in lobby.online_players():
            label = self._t("ASSIGN_BUTTON").format(ps.name, lobby.team_name(ps.team))
            form.add_button(
                label,
                on_click=lambda sender, n=ps.name, lb=lobby: self._toggle_team(sender, lb, n),
            )
        form.add_button(self._t("BACK"), on_click=lambda sender, lb=lobby: self._show_lobby_menu(sender, lb))
        self._send_form(player, form)

    def _toggle_team(self, player: Player, lobby: Lobby, target_name: str) -> None:
        ps = lobby.players.get(target_name)
        if ps is None:
            self._show_assign_menu(player, lobby)
            return
        other = TEAM_B if ps.team == TEAM_A else TEAM_A
        ok, reason = lobby.set_team(target_name, other)
        if not ok and reason == "full":
            player.send_message(self._t("ASSIGN_TEAM_FULL"))
            self._show_assign_menu(player, lobby)
        elif ok:
            player.send_message(self._t("ASSIGN_DONE").format(target_name, lobby.team_name(other)))
            target = self._get_player(target_name)
            if target is not None:
                self._apply_team_name_tag(target, lobby)
            self._refresh_lobby_menus(lobby)
        else:
            self._show_assign_menu(player, lobby)

    def _show_kick_menu(self, player: Player, lobby: Lobby) -> None:
        if lobby.admin != player.name or lobby.state != STATE_LOBBY:
            player.send_message(self._t("CMD_NO_PERMISSION"))
            return
        form = ActionForm(title=self._t("KICK_TITLE"), content=self._t("KICK_CONTENT"))
        for ps in lobby.online_players():
            form.add_button(ps.name, on_click=lambda sender, n=ps.name, lb=lobby: self._kick_player(sender, lb, n))
        form.add_button(self._t("BACK"), on_click=lambda sender, lb=lobby: self._show_lobby_menu(sender, lb))
        self._send_form(player, form)

    def _kick_player(self, admin: Player, lobby: Lobby, target_name: str) -> None:
        if target_name == admin.name:
            admin.send_message(self._t("KICK_SELF"))
            self._show_kick_menu(admin, lobby)
            return
        if not lobby.kick(target_name):
            self._show_kick_menu(admin, lobby)
            return
        self.player_to_lobby.pop(target_name, None)
        target = self._get_player(target_name)
        if target:
            self._restore_name_tag(target)
            target.send_message(self._t("KICKED"))
            self._schedule_root_menu(target)
        admin.send_message(self._t("KICK_OK").format(target_name))
        self._notify_lobby_members_left(lobby, target_name)
        self._show_kick_menu(admin, lobby)

    def _show_match_menu(self, player: Player, lobby: Lobby) -> None:
        ps = lobby.players.get(player.name)
        if ps is None:
            return
        strategy = self._acquire_strategy(lobby)
        content_key = "MATCH_CONTENT_ARMORY" if not strategy.uses_shop else "MATCH_CONTENT"
        content = self._t(content_key).format(
            lobby.team_name(TEAM_A),
            lobby.score_a,
            lobby.team_name(TEAM_B),
            lobby.score_b,
            lobby.team_name(ps.team),
            ps.points,
            ps.kills,
            ps.deaths,
            ps.assists,
        )
        form = ActionForm(title=self._t("MATCH_TITLE").format(lobby.display_name), content=content)
        if strategy.uses_shop:
            form.add_button(self._t("BTN_SHOP"), on_click=lambda sender: self._show_shop(sender))
        else:
            form.add_button(self._t("BTN_ARMORY"), on_click=lambda sender: self._show_armory(sender))
        form.add_button(self._t("BTN_LEAVE_MATCH"), on_click=lambda sender: self._show_leave_match_confirm(sender))
        form.add_button(self._t("CLOSE"), on_click=lambda sender: None)
        self._send_form(player, form)

    def _show_leave_match_confirm(self, player: Player) -> None:
        form = ActionForm(
            title=self._t("LEAVE_MATCH_CONFIRM_TITLE"),
            content=self._t("LEAVE_MATCH_CONFIRM"),
        )
        form.add_button(
            self._t("BTN_CONFIRM"),
            on_click=lambda sender: self._handle_leave(sender, confirm_match=False),
        )
        form.add_button(self._t("BTN_CANCEL"), on_click=lambda sender: None)
        self._send_form(player, form)

    def _show_shop(self, player: Player) -> None:
        lobby = self._lobby_of(player.name)
        if lobby is None or lobby.state not in (STATE_BUYING, STATE_PLAYING):
            player.send_message(self._t("SHOP_NOT_IN_MATCH"))
            return
        if not self._can_use_purchase_ui(player):
            player.send_message(self._t("PURCHASE_ONLY_INVULN"))
            return
        strategy = self._acquire_strategy(lobby)
        if not strategy.uses_shop:
            player.send_message(self._t("SHOP_USE_ARMORY"))
            self._show_armory(player)
            return
        ps = lobby.players.get(player.name)
        if ps is None:
            return
        layout = self.config_store.layout() if self.config_store else {}
        p0, p1 = slot_range(layout, "primary")
        s0, s1 = slot_range(layout, "secondary")
        m0, m1 = slot_range(layout, "melee")
        g0, g1 = slot_range(layout, "gadget")
        form = ActionForm(
            title=self._t("SHOP_TITLE"),
            content=self._t("SHOP_CONTENT").format(
                ps.points, p1 - p0, s1 - s0, m1 - m0, g1 - g0
            ),
        )
        form.add_button(self._t("SHOP_PRIMARY"), on_click=lambda sender: self._show_shop_category(sender, "primary"))
        form.add_button(self._t("SHOP_SECONDARY"), on_click=lambda sender: self._show_shop_category(sender, "secondary"))
        form.add_button(self._t("SHOP_MELEE"), on_click=lambda sender: self._show_shop_category(sender, "melee"))
        form.add_button(self._t("SHOP_ARMOR"), on_click=lambda sender: self._show_shop_category(sender, "armor"))
        form.add_button(self._t("SHOP_GADGET"), on_click=lambda sender: self._show_shop_category(sender, "gadget"))
        form.add_button(self._t("BACK"), on_click=lambda sender: self._show_root_menu(sender))
        self._send_form(player, form)

    def _show_shop_category(self, player: Player, weapon_type: str) -> None:
        lobby = self._lobby_of(player.name)
        if lobby is None or lobby.state not in (STATE_BUYING, STATE_PLAYING):
            player.send_message(self._t("SHOP_NOT_IN_MATCH"))
            return
        if not self._can_use_purchase_ui(player):
            player.send_message(self._t("PURCHASE_ONLY_INVULN"))
            return
        strategy = self._acquire_strategy(lobby)
        if not strategy.uses_shop:
            player.send_message(self._t("SHOP_USE_ARMORY"))
            return
        ps = lobby.players.get(player.name)
        if ps is None or self.config_store is None:
            return
        title_map = {
            "primary": self._t("SHOP_PRIMARY"),
            "secondary": self._t("SHOP_SECONDARY"),
            "melee": self._t("SHOP_MELEE"),
            "armor": self._t("SHOP_ARMOR"),
            "gadget": self._t("SHOP_GADGET"),
        }
        type_label = title_map.get(weapon_type, weapon_type)
        categories = self.config_store.categories_for_type(weapon_type)
        if not categories:
            self._show_shop_weapons(player, weapon_type, "")
            return
        if len(categories) == 1:
            self._show_shop_weapons(player, weapon_type, categories[0])
            return
        form = ActionForm(
            title=self._t("SHOP_FILTER_TITLE").format(type_label),
            content=self._t("SHOP_FILTER_CONTENT").format(ps.points),
        )
        for cat in categories:
            label = self._category_label(cat)
            form.add_button(
                label,
                on_click=lambda sender, t=weapon_type, c=cat: self._show_shop_weapons(sender, t, c),
            )
        form.add_button(self._t("BACK"), on_click=lambda sender: self._show_shop(sender))
        self._send_form(player, form)

    def _show_shop_weapons(self, player: Player, weapon_type: str, category: str) -> None:
        lobby = self._lobby_of(player.name)
        if lobby is None or lobby.state not in (STATE_BUYING, STATE_PLAYING):
            player.send_message(self._t("SHOP_NOT_IN_MATCH"))
            return
        if not self._can_use_purchase_ui(player):
            player.send_message(self._t("PURCHASE_ONLY_INVULN"))
            return
        strategy = self._acquire_strategy(lobby)
        if not strategy.uses_shop:
            player.send_message(self._t("SHOP_USE_ARMORY"))
            return
        ps = lobby.players.get(player.name)
        if ps is None or self.config_store is None:
            return
        title_map = {
            "primary": self._t("SHOP_PRIMARY"),
            "secondary": self._t("SHOP_SECONDARY"),
            "melee": self._t("SHOP_MELEE"),
            "armor": self._t("SHOP_ARMOR"),
            "gadget": self._t("SHOP_GADGET"),
        }
        type_label = title_map.get(weapon_type, weapon_type)
        if category:
            weapons = self.config_store.weapons_of_category(weapon_type, category)
            title = self._t("SHOP_CAT_TITLE").format(
                f"{type_label} · {self._category_label(category)}"
            )
        else:
            weapons = self.config_store.weapons_of_type(weapon_type)
            title = self._t("SHOP_CAT_TITLE").format(type_label)
        form = ActionForm(
            title=title,
            content=self._t("SHOP_CAT_CONTENT").format(ps.points),
        )
        if not weapons:
            form = ActionForm(title=title, content=self._t("SHOP_EMPTY"))
            form.add_button(
                self._t("BACK"),
                on_click=lambda sender, t=weapon_type: self._show_shop_category(sender, t),
            )
            self._send_form(player, form)
            return
        owned = owned_weapon_ids(ps)
        capacities = self._slot_capacities()
        for weapon in weapons:
            owned_mark = self._t("SHOP_OWNED") if weapon["id"] in owned else ""
            quote = strategy.quote(
                ps,
                weapon,
                self.config_store.weapons,
                capacities,
                default_weapons=self._default_weapons(),
            )
            if quote.is_upgrade:
                label = self._t("SHOP_ITEM_UPGRADE").format(
                    weapon["display_name"], quote.pay, weapon["cost"], owned_mark
                )
            elif quote.is_downgrade:
                label = self._t("SHOP_ITEM_DOWNGRADE").format(
                    weapon["display_name"], -quote.pay, weapon["cost"], owned_mark
                )
            elif quote.is_trade:
                label = self._t("SHOP_ITEM_SWAP").format(
                    weapon["display_name"], weapon["cost"], owned_mark
                )
            else:
                label = self._t("SHOP_ITEM").format(weapon["display_name"], weapon["cost"], owned_mark)
            wid = weapon["id"]
            form.add_button(label, on_click=lambda sender, w=wid: self._buy_weapon(sender, w))
        form.add_button(
            self._t("BACK"),
            on_click=lambda sender, t=weapon_type: self._show_shop_category(sender, t),
        )
        self._send_form(player, form)

    def _category_label(self, category: str) -> str:
        key = f"CATEGORY_{category}"
        text = self._t(key)
        return text if text != key else category

    def _armory_out_of_match(self, player: Player) -> bool:
        lobby = self._lobby_of(player.name)
        if lobby is None:
            return True
        return lobby.state in (STATE_LOBBY, STATE_COUNTDOWN)

    def _armory_editable(self, player: Player) -> bool:
        if self._armory_out_of_match(player):
            return True
        return self._can_use_purchase_ui(player)

    def _armory_edit_slot(self, player: Player) -> int:
        if self.loadout_store is None:
            return 0
        defaults = self._default_weapons()
        self.loadout_store.ensure_presets(player.name, defaults)
        if player.name not in self._armory_edit_preset:
            self._armory_edit_preset[player.name] = self.loadout_store.get_active_slot(player.name)
        return max(0, min(PRESET_COUNT - 1, int(self._armory_edit_preset[player.name])))

    def _set_armory_edit_slot(self, player: Player, slot: int) -> int:
        slot_i = max(0, min(PRESET_COUNT - 1, int(slot)))
        self._armory_edit_preset[player.name] = slot_i
        return slot_i

    def _armory_weapon_name(self, weapon_id: Optional[str]) -> str:
        if not weapon_id:
            return self._t("ARMORY_EMPTY")
        return self._weapon_display_name(weapon_id)

    def _armory_loadout_lines(self, loadout: Any) -> str:
        lines = [
            self._t("ARMORY_SLOT_PRIMARY").format(self._armory_weapon_name(loadout.primary_id)),
            self._t("ARMORY_SLOT_SECONDARY").format(self._armory_weapon_name(loadout.secondary_id)),
            self._t("ARMORY_SLOT_MELEE").format(self._armory_weapon_name(loadout.melee_id)),
            self._t("ARMORY_SLOT_ARMOR").format(self._armory_weapon_name(loadout.armor_id)),
        ]
        gadgets = list(loadout.gadgets or [])
        slots = self._gadget_slot_count()
        for i in range(slots):
            wid = gadgets[i] if i < len(gadgets) else None
            lines.append(
                self._t("ARMORY_SLOT_GADGET").format(i + 1, self._armory_weapon_name(wid))
            )
        return "\n".join(lines)

    def _show_armory(self, player: Player) -> None:
        """军械库首页：只显示 5 个配置按钮 + 顶部/底部导航。
        点击配置后跳到 _show_armory_preset_edit 配置该预设。
        """
        try:
            if self.loadout_store is None or self.config_store is None:
                player.send_message(self._t("ARMORY_UNAVAILABLE"))
                return
            in_match = not self._armory_out_of_match(player)
            editable = self._armory_editable(player)
            if in_match and not editable:
                player.send_message(self._t("PURCHASE_ONLY_INVULN"))
                return
            defaults = self._default_weapons()
            self.loadout_store.ensure_presets(player.name, defaults)
            active = self.loadout_store.get_active_slot(player.name)
            edit_slot = self._armory_edit_slot(player)
            level = self._player_level(player.name)
            xp = 0
            if self.career_store is not None:
                xp = self.career_store.get(player.name).xp
            xp_per = self.config_store.xp_per_level()
            max_lv = self.config_store.max_level()
            level_i, into, per = xp_progress(xp, xp_per_level=xp_per, max_level=max_lv)
            if level_i >= max_lv:
                level_line = self._t("PROFILE_LINE_LEVEL_MAX").format(level_i, xp)
            else:
                level_line = self._t("PROFILE_LINE_LEVEL").format(level_i, into, per)
            loadout = sanitize_loadout(
                self.loadout_store.get_preset(player.name, edit_slot, defaults=defaults),
                self.config_store.weapons,
                defaults,
                level,
                gadget_slots=self._gadget_slot_count(),
            )
            note = ""
            if in_match:
                remain = self._spawn_protect_remaining(player.name)
                note = "\n" + self._t("ARMORY_MATCH_WINDOW").format(remain)
            content = self._t("ARMORY_CONTENT").format(
                level_line,
                edit_slot + 1,
                active + 1,
                self._armory_loadout_lines(loadout),
            ) + note
            form = ActionForm(title=self._t("ARMORY_TITLE"), content=content)
            for i in range(PRESET_COUNT):
                mark = self._t("ARMORY_PRESET_ACTIVE") if i == active else ""
                edit_mark = self._t("ARMORY_PRESET_EDITING") if i == edit_slot else ""
                form.add_button(
                    self._t("ARMORY_BTN_PRESET").format(i + 1, mark, edit_mark),
                    on_click=lambda sender, s=i: self._armory_select_preset(sender, s),
                )
            if in_match:
                form.add_button(self._t("CLOSE"), on_click=lambda sender: None)
            else:
                form.add_button(self._t("BACK"), on_click=lambda sender: self._show_root_menu(sender))
            self._send_form(player, form)
        except Exception as e:
            self._safe_log("error", f"[ARCShooterGame] armory: {e}\n{traceback.format_exc()}")
            player.send_message(self._t("PANEL_ERROR"))

    def _armory_select_preset(self, player: Player, slot: int) -> None:
        if self.loadout_store is None or self.config_store is None:
            return
        if not self._armory_editable(player):
            player.send_message(self._t("PURCHASE_ONLY_INVULN"))
            return
        defaults = self._default_weapons()
        slot_i = self._set_armory_edit_slot(player, slot)
        self.loadout_store.set_active_slot(player.name, slot_i)
        lobby = self._lobby_of(player.name)
        if lobby is not None and lobby.state in (STATE_BUYING, STATE_PLAYING):
            if not self._can_use_purchase_ui(player):
                player.send_message(self._t("PURCHASE_ONLY_INVULN"))
                return
            self._reapply_active_loadout(player, lobby)
            player.send_message(self._t("ARMORY_PRESET_APPLIED").format(slot_i + 1))
        else:
            player.send_message(self._t("ARMORY_PRESET_SELECTED").format(slot_i + 1))
        # 进入该预设的编辑视图（显示该预设当前的武器 + 5 个槽位按钮）
        self._show_armory_preset_edit(player)

    def _show_armory_preset_edit(self, player: Player) -> None:
        """配置编辑视图：显示当前正在编辑的预设的 5 个槽位按钮。
        顶部为返回按钮（回到 5 配置列表），下方为各槽位入口。
        """
        try:
            if self.loadout_store is None or self.config_store is None:
                player.send_message(self._t("ARMORY_UNAVAILABLE"))
                return
            in_match = not self._armory_out_of_match(player)
            editable = self._armory_editable(player)
            if in_match and not editable:
                player.send_message(self._t("PURCHASE_ONLY_INVULN"))
                return
            defaults = self._default_weapons()
            self.loadout_store.ensure_presets(player.name, defaults)
            active = self.loadout_store.get_active_slot(player.name)
            edit_slot = self._armory_edit_slot(player)
            level = self._player_level(player.name)
            xp = 0
            if self.career_store is not None:
                xp = self.career_store.get(player.name).xp
            xp_per = self.config_store.xp_per_level()
            max_lv = self.config_store.max_level()
            level_i, into, per = xp_progress(xp, xp_per_level=xp_per, max_level=max_lv)
            if level_i >= max_lv:
                level_line = self._t("PROFILE_LINE_LEVEL_MAX").format(level_i, xp)
            else:
                level_line = self._t("PROFILE_LINE_LEVEL").format(level_i, into, per)
            loadout = sanitize_loadout(
                self.loadout_store.get_preset(player.name, edit_slot, defaults=defaults),
                self.config_store.weapons,
                defaults,
                level,
                gadget_slots=self._gadget_slot_count(),
            )
            note = ""
            if in_match:
                remain = self._spawn_protect_remaining(player.name)
                note = "\n" + self._t("ARMORY_MATCH_WINDOW").format(remain)
            content = (
                self._t("ARMORY_PRESET_EDIT_CONTENT").format(
                    level_line,
                    active + 1,
                    self._armory_loadout_lines(loadout),
                )
                + note
            )
            form = ActionForm(
                title=self._t("ARMORY_PRESET_EDIT_TITLE").format(edit_slot + 1),
                content=content,
            )
            # 顶部：返回按钮
            form.add_button(
                self._t("BACK"),
                on_click=lambda sender: self._show_armory(sender),
            )
            if editable:
                form.add_button(
                    self._t("ARMORY_BTN_PRIMARY"),
                    on_click=lambda sender: self._show_armory_slot(sender, "primary"),
                )
                form.add_button(
                    self._t("ARMORY_BTN_SECONDARY"),
                    on_click=lambda sender: self._show_armory_slot(sender, "secondary"),
                )
                form.add_button(
                    self._t("ARMORY_BTN_MELEE"),
                    on_click=lambda sender: self._show_armory_slot(sender, "melee"),
                )
                form.add_button(
                    self._t("ARMORY_BTN_ARMOR"),
                    on_click=lambda sender: self._show_armory_slot(sender, "armor"),
                )
                for i in range(self._gadget_slot_count()):
                    form.add_button(
                        self._t("ARMORY_BTN_GADGET").format(i + 1),
                        on_click=lambda sender, idx=i: self._show_armory_slot(
                            sender, "gadget", idx
                        ),
                    )
            self._send_form(player, form)
        except Exception as e:
            self._safe_log(
                "error",
                f"[ARCShooterGame] armory preset edit: {e}\n{traceback.format_exc()}",
            )
            player.send_message(self._t("PANEL_ERROR"))

    def _show_armory_slot(self, player: Player, slot: str, index: int = 0) -> None:
        """选择枪械分类：最上方是返回按钮（回到 preset edit），下方是分类按钮。
        即使该槽位只有一个分类（如 armor），也显示分类选择器——这样返回按钮
        永远有"上一层"可回，避免按了返回没反应。
        """
        if not self._armory_editable(player):
            player.send_message(self._t("PURCHASE_ONLY_INVULN") if not self._armory_out_of_match(player) else self._t("ARMORY_READONLY"))
            self._show_armory(player)
            return
        if self.config_store is None:
            return
        categories = self.config_store.categories_for_type(slot)
        slot_labels = {
            "primary": self._t("ARMORY_BTN_PRIMARY"),
            "secondary": self._t("ARMORY_BTN_SECONDARY"),
            "melee": self._t("ARMORY_BTN_MELEE"),
            "armor": self._t("ARMORY_BTN_ARMOR"),
            "gadget": self._t("ARMORY_BTN_GADGET").format(index + 1),
        }
        label = slot_labels.get(slot, slot)
        if not categories:
            # 防御：没有任何分类时，给一个"空"提示并提供返回
            form = ActionForm(
                title=label,
                content=self._t("ARMORY_EMPTY_CATEGORY"),
            )
            form.add_button(
                self._t("BACK"),
                on_click=lambda sender: self._show_armory_preset_edit(sender),
            )
            self._send_form(player, form)
            return
        form = ActionForm(
            title=self._t("ARMORY_PICK_CATEGORY").format(label),
            content=self._t("ARMORY_EDITING_PRESET").format(self._armory_edit_slot(player) + 1),
        )
        # 顶部：返回按钮（永远回到 preset edit，不会"没反应"）
        form.add_button(
            self._t("BACK"),
            on_click=lambda sender: self._show_armory_preset_edit(sender),
        )
        for cat in categories:
            form.add_button(
                self._category_label(cat),
                on_click=lambda sender, c=cat, s=slot, i=index: self._show_armory_weapons(
                    sender, s, c, i
                ),
            )
        self._send_form(player, form)

    def _show_armory_weapons(
        self, player: Player, slot: str, category: str, index: int = 0
    ) -> None:
        """武器选择：最上方是返回按钮（回到 slot/分类视图），下方是带解锁状态的武器列表。"""
        if not self._armory_editable(player):
            player.send_message(self._t("PURCHASE_ONLY_INVULN") if not self._armory_out_of_match(player) else self._t("ARMORY_READONLY"))
            self._show_armory(player)
            return
        if self.config_store is None or self.loadout_store is None:
            return
        level = self._player_level(player.name)
        edit_slot = self._armory_edit_slot(player)
        if category:
            weapons = self.config_store.weapons_of_category(slot, category)
            title = self._t("ARMORY_PICK_WEAPON").format(
                self._category_label(category), self._t("LEVEL_LABEL").format(level)
            )
        else:
            weapons = self.config_store.weapons_of_type(slot)
            title = self._t("ARMORY_PICK_WEAPON").format(slot, self._t("LEVEL_LABEL").format(level))
        form = ActionForm(
            title=title,
            content=self._t("ARMORY_EDITING_PRESET").format(edit_slot + 1),
        )
        # 顶部：返回按钮（回到 slot 分类选择器）
        form.add_button(
            self._t("BACK"),
            on_click=lambda sender, s=slot, i=index: self._show_armory_slot(sender, s, i),
        )
        for weapon in weapons:
            need = int(weapon.get("unlock_level") or 0)
            unlocked = weapon_unlocked(weapon, level)
            base_name = str(weapon.get("display_name") or weapon["id"])
            if unlocked:
                label = base_name + self._t("ARMORY_UNLOCKED")
            else:
                label = base_name + self._t("ARMORY_LOCKED").format(need)
            wid = weapon["id"]
            form.add_button(
                label,
                on_click=lambda sender, w=wid, s=slot, i=index, n=need, ok=unlocked: self._armory_pick(
                    sender, s, w, i, n, ok
                ),
            )
        form.add_button(
            self._t("ARMORY_BTN_CLEAR"),
            on_click=lambda sender, s=slot, i=index: self._armory_pick(
                sender, s, None, i, 0, True
            ),
        )
        self._send_form(player, form)

    def _armory_pick(
        self,
        player: Player,
        slot: str,
        weapon_id: Optional[str],
        index: int,
        need_level: int,
        unlocked: bool,
    ) -> None:
        if not self._armory_editable(player):
            player.send_message(self._t("PURCHASE_ONLY_INVULN") if not self._armory_out_of_match(player) else self._t("ARMORY_READONLY"))
            self._show_armory(player)
            return
        if self.loadout_store is None or self.config_store is None:
            return
        if weapon_id and not unlocked:
            player.send_message(self._t("UNLOCK_NEED_LEVEL").format(need_level))
            self._show_armory_weapons(
                player,
                slot,
                str((self.config_store.weapons.get(weapon_id) or {}).get("category") or ""),
                index,
            )
            return
        defaults = self._default_weapons()
        edit_slot = self._armory_edit_slot(player)
        ok, reason, _saved = self.loadout_store.set_slot(
            player.name,
            slot,
            weapon_id,
            index=index,
            preset=edit_slot,
            weapons=self.config_store.weapons,
            level=self._player_level(player.name),
            gadget_slots=self._gadget_slot_count(),
            defaults=defaults,
        )
        if not ok:
            if reason == "locked":
                player.send_message(self._t("UNLOCK_NEED_LEVEL").format(need_level))
            else:
                player.send_message(self._t("PANEL_ERROR"))
            self._show_armory_preset_edit(player)
            return
        if weapon_id:
            player.send_message(
                self._t("ARMORY_SAVED").format(self._weapon_display_name(weapon_id))
            )
        else:
            player.send_message(self._t("ARMORY_CLEARED"))
        lobby = self._lobby_of(player.name)
        if (
            lobby is not None
            and lobby.state in (STATE_BUYING, STATE_PLAYING)
            and edit_slot == self.loadout_store.get_active_slot(player.name)
            and self._can_use_purchase_ui(player)
        ):
            self._reapply_active_loadout(player, lobby)
        self._show_armory_preset_edit(player)

    # ---------- map config ui ----------

    def _show_config_maps(self, player: Player) -> None:
        if not self._is_op(player):
            player.send_message(self._t("CMD_NO_PERMISSION"))
            return
        assert self.config_store is not None
        maps = list(self.config_store.maps.values())
        content = self._t("CONFIG_MAPS_CONTENT") if maps else self._t("CONFIG_MAPS_EMPTY")
        form = ActionForm(title=self._t("CONFIG_MAPS_TITLE"), content=content)
        for map_cfg in maps:
            name = str(map_cfg.get("display_name") or map_cfg["id"])
            label = self._t("CONFIG_MAP_BUTTON_STATUS").format(name, self._map_status_label(map_cfg))
            mid = map_cfg["id"]
            form.add_button(label, on_click=lambda sender, m=mid: self._show_map_edit(sender, m))
        form.add_button(self._t("BTN_CREATE_MAP"), on_click=lambda sender: self._show_create_map_form(sender))
        form.add_button(self._t("BACK"), on_click=lambda sender: self._show_root_menu(sender))
        self._send_form(player, form)

    def _show_create_map_form(self, player: Player) -> None:
        if not self._is_op(player):
            player.send_message(self._t("CMD_NO_PERMISSION"))
            return

        def on_submit(p: Player, json_str: str) -> None:
            data = _parse_modal_form(json_str)
            name = str(data[0] or "").strip() if data else ""
            if not name:
                p.send_message(self._t("CREATE_MAP_FAIL").format("empty name"))
                self._show_config_maps(p)
                return
            assert self.config_store is not None
            x, y, z, yaw, pitch, dim = _player_location_tuple(p)
            entry = self.config_store.create_map(name, dim)
            self.config_store.update_map(
                entry["id"],
                lambda m: m.update({"dimension": dim}),
            )
            p.send_message(self._t("CREATE_MAP_OK").format(name))
            self._show_map_edit(p, entry["id"])

        form = ModalForm(
            title=self._t("CREATE_MAP_TITLE"),
            controls=[TextInput(label=self._t("CREATE_MAP_NAME"), placeholder="仓库")],
            on_submit=on_submit,
        )
        self._send_form(player, form)

    def _show_map_edit(self, player: Player, map_id: str) -> None:
        if not self._is_op(player):
            player.send_message(self._t("CMD_NO_PERMISSION"))
            return
        assert self.config_store is not None
        map_cfg = self.config_store.maps.get(map_id)
        if map_cfg is None:
            self._show_config_maps(player)
            return
        region = map_cfg.get("region") or {}
        pos1_text = self._format_map_pos(region.get("pos1"))
        pos2_text = self._format_map_pos(region.get("pos2"))
        modes_text = self._map_mode_status_lines(map_cfg)
        content = self._t("MAP_EDIT_BODY").format(
            map_cfg.get("dimension") or "overworld",
            pos1_text,
            pos2_text,
            modes_text,
        )
        form = ActionForm(title=self._t("MAP_EDIT_TITLE").format(map_cfg.get("display_name") or map_id), content=content)
        form.add_button(self._t("BTN_SET_POS1"), on_click=lambda sender, m=map_id: self._set_map_pos(sender, m, 1))
        form.add_button(self._t("BTN_SET_POS2"), on_click=lambda sender, m=map_id: self._set_map_pos(sender, m, 2))
        for mode_cfg in map_cfg.get("modes") or []:
            mode = str(mode_cfg.get("mode") or "")
            label = self._mode_button_label(map_cfg, mode)
            form.add_button(label, on_click=lambda sender, mid=map_id, md=mode: self._show_mode_edit(sender, mid, md))
        form.add_button(self._t("BTN_ADD_MODE"), on_click=lambda sender, m=map_id: self._show_add_mode_form(sender, m))
        form.add_button(self._t("BTN_NAV_BAKE"), on_click=lambda sender, m=map_id: self._nav_start_export(
            m, [str(getattr(sender, "name", "") or "")]))
        form.add_button(self._t("BTN_NAV_REPORT"), on_click=lambda sender, m=map_id: self._handle_nav_report(
            sender, m))
        form.add_button(self._t("BTN_RENAME_MAP"), on_click=lambda sender, m=map_id: self._show_rename_map_form(sender, m))
        form.add_button(self._t("BTN_DELETE_MAP"), on_click=lambda sender, m=map_id: self._show_delete_map_confirm(sender, m))
        form.add_button(self._t("BACK"), on_click=lambda sender: self._show_config_maps(sender))
        self._send_form(player, form)

    def _show_rename_map_form(self, player: Player, map_id: str) -> None:
        if not self._is_op(player):
            player.send_message(self._t("CMD_NO_PERMISSION"))
            return
        assert self.config_store is not None
        map_cfg = self.config_store.maps.get(map_id)
        if map_cfg is None:
            self._show_config_maps(player)
            return

        def on_submit(p: Player, json_str: str) -> None:
            data = _parse_modal_form(json_str)
            name = str(data[0] or "").strip() if data else ""
            if not name:
                p.send_message(self._t("RENAME_MAP_FAIL").format("empty name"))
                self._show_map_edit(p, map_id)
                return
            self.config_store.update_map(map_id, lambda entry: entry.update({"display_name": name}))
            p.send_message(self._t("RENAME_MAP_OK").format(name))
            self._show_map_edit(p, map_id)

        form = ModalForm(
            title=self._t("RENAME_MAP_TITLE"),
            controls=[
                TextInput(
                    label=self._t("CREATE_MAP_NAME"),
                    placeholder="仓库",
                    default_value=str(map_cfg.get("display_name") or map_id),
                )
            ],
            on_submit=on_submit,
        )
        self._send_form(player, form)

    def _show_delete_map_confirm(self, player: Player, map_id: str) -> None:
        if not self._is_op(player):
            player.send_message(self._t("CMD_NO_PERMISSION"))
            return
        assert self.config_store is not None
        map_cfg = self.config_store.maps.get(map_id)
        if map_cfg is None:
            self._show_config_maps(player)
            return
        display_name = str(map_cfg.get("display_name") or map_id)
        form = ActionForm(
            title=self._t("DELETE_MAP_CONFIRM_TITLE"),
            content=self._t("DELETE_MAP_CONFIRM").format(display_name),
        )
        form.add_button(
            self._t("BTN_CONFIRM"),
            on_click=lambda sender, m=map_id, n=display_name: self._delete_map(sender, m, n),
        )
        form.add_button(self._t("BTN_CANCEL"), on_click=lambda sender, m=map_id: self._show_map_edit(sender, m))
        self._send_form(player, form)

    def _delete_map(self, player: Player, map_id: str, display_name: str) -> None:
        if not self._is_op(player):
            player.send_message(self._t("CMD_NO_PERMISSION"))
            return
        if self._map_in_use(map_id):
            player.send_message(self._t("DELETE_MAP_BUSY"))
            self._show_map_edit(player, map_id)
            return
        assert self.config_store is not None
        if not self.config_store.delete_map(map_id):
            self._show_config_maps(player)
            return
        player.send_message(self._t("DELETE_MAP_OK").format(display_name))
        self._show_config_maps(player)

    def _set_map_pos(self, player: Player, map_id: str, which: int) -> None:
        assert self.config_store is not None
        x, y, z, yaw, pitch, dim = _player_location_tuple(player)
        key = "pos1" if which == 1 else "pos2"

        def updater(entry: Dict[str, Any]) -> None:
            region = entry.get("region") or {}
            region[key] = {"x": x, "y": y, "z": z}
            entry["region"] = region
            entry["dimension"] = dim

        self.config_store.update_map(map_id, updater)
        player.send_message(self._t("POS_SET_OK").format(which, x, y, z))
        self._show_map_edit(player, map_id)

    def _add_mode_to_map(self, player: Player, map_id: str, mode: str) -> None:
        assert self.config_store is not None

        def updater(entry: Dict[str, Any]) -> None:
            modes = list(entry.get("modes") or [])
            if mode == "ffa":
                # 个人死斗：全员一队只建红池；目标击杀默认 20、武器走商店
                modes.append(
                    {
                        "mode": mode,
                        "max_players_per_team": 8,
                        "target_score": 20,
                        "match_time_minutes": 5,
                        "weapon_acquire": "shop",
                        "teams": {"a": {"name": "玩家", "spawns": []}},
                    }
                )
            else:
                modes.append(
                    {
                        "mode": mode,
                        "max_players_per_team": 8,
                        "target_score": 50,
                        "match_time_minutes": 5,
                        "weapon_acquire": "armory",
                        "teams": {
                            "a": {"name": "红队", "spawns": []},
                            "b": {"name": "蓝队", "spawns": []},
                        },
                    }
                )
            entry["modes"] = modes

        self.config_store.update_map(map_id, updater)
        player.send_message(self._t("ADD_MODE_OK").format(self._mode_label(mode)))
        if mode == "ffa":
            # 只在第一次创建死斗模式时计算出生点（最大连通域采样），
            # 存进 shooter.db 后一直复用；之后可用 /gs ffaspawn 强制重算。
            ok, detail = self._generate_ffa_spawn_pool(map_id, force=True)
            display = self._map_display_name(map_id)
            if ok and detail.startswith(("ok:", "reuse:")):
                player.send_message(
                    self._t("FFA_SPAWN_GENERATED").format(detail.split(":", 1)[1], display)
                )
            elif detail.startswith("nav_fail:") or detail == "nav_missing":
                player.send_message(self._t("FFA_SPAWN_NEED_NAV").format(display, map_id))
            else:
                player.send_message(self._t("FFA_SPAWN_FAILED").format(display, detail))
        self._show_mode_edit(player, map_id, mode)

    def _show_add_mode_form(self, player: Player, map_id: str) -> None:
        assert self.config_store is not None
        map_cfg = self.config_store.maps.get(map_id)
        if map_cfg is None:
            self._show_config_maps(player)
            return
        existing = {str(m.get("mode") or "").lower() for m in map_cfg.get("modes") or []}
        available = [mode for mode in KNOWN_MODES if mode not in existing and mode in IMPLEMENTED_MODES]
        if not available:
            player.send_message(self._t("ADD_MODE_EXISTS"))
            self._show_map_edit(player, map_id)
            return
        if len(available) == 1:
            self._add_mode_to_map(player, map_id, available[0])
            return

        options = [self._mode_label(mode) for mode in available]

        def on_submit(p: Player, json_str: str) -> None:
            data = _parse_modal_form(json_str)
            try:
                idx = int(data[0]) if data and data[0] is not None else 0
            except (TypeError, ValueError):
                idx = 0
            if idx < 0 or idx >= len(available):
                p.send_message(self._t("ADD_MODE_UNIMPLEMENTED"))
                self._show_map_edit(p, map_id)
                return
            self._add_mode_to_map(p, map_id, available[idx])

        form = ModalForm(
            title=self._t("ADD_MODE_TITLE"),
            controls=[Dropdown(label=self._t("ADD_MODE_DROPDOWN"), options=options, default_index=0)],
            on_submit=on_submit,
        )
        self._send_form(player, form)

    def _show_mode_edit(self, player: Player, map_id: str, mode: str) -> None:
        assert self.config_store is not None
        map_cfg = self.config_store.maps.get(map_id)
        mode_cfg = get_mode_config(map_cfg or {}, mode) if map_cfg else None
        if map_cfg is None or mode_cfg is None:
            self._show_map_edit(player, map_id)
            return
        teams = mode_cfg.get("teams") or {}
        a_count = len((teams.get("a") or {}).get("spawns") or [])
        b_count = len((teams.get("b") or {}).get("spawns") or [])
        status = self._t("MODE_STATUS_READY") if mode_playable(map_cfg, mode) else self._reason_status_text(
            mode_incomplete_reasons(map_cfg, mode)[0]
            if mode_incomplete_reasons(map_cfg, mode)
            else "reason_mode_not_found"
        )
        content = self._t("MODE_EDIT_BODY").format(
            mode_cfg.get("target_score", 50),
            mode_cfg.get("max_players_per_team", 8),
            mode_cfg.get("match_time_minutes", 5),
            a_count,
            b_count,
            status,
        )
        form = ActionForm(title=self._t("MODE_EDIT_TITLE").format(self._mode_label(mode)), content=content)
        form.add_button(
            self._t("BTN_EDIT_RULES"),
            on_click=lambda sender, m=map_id, md=mode: self._show_mode_settings_form(sender, m, md),
        )
        # 个人死斗只有红池（全员一池随机复活），不显示蓝队出生点入口
        spawn_team_ids = MODE_SPAWN_TEAMS.get(mode, ("a", "b"))
        for team_id in spawn_team_ids:
            btn_key = "BTN_MANAGE_SPAWN_A" if team_id == TEAM_A else "BTN_MANAGE_SPAWN_B"
            form.add_button(
                self._t(btn_key),
                on_click=lambda sender, m=map_id, md=mode, t=team_id: self._show_spawn_edit(sender, m, md, t),
            )
        form.add_button(self._t("BACK"), on_click=lambda sender, m=map_id: self._show_map_edit(sender, m))
        self._send_form(player, form)

    def _show_spawn_edit(self, player: Player, map_id: str, mode: str, team_id: str) -> None:
        assert self.config_store is not None
        map_cfg = self.config_store.maps.get(map_id)
        mode_cfg = get_mode_config(map_cfg or {}, mode) if map_cfg else None
        if map_cfg is None or mode_cfg is None:
            self._show_mode_edit(player, map_id, mode)
            return
        teams = mode_cfg.get("teams") or {}
        team = teams.get(team_id) or {}
        spawns = list(team.get("spawns") or [])
        team_name = str(team.get("name") or ("红队" if team_id == TEAM_A else "蓝队"))
        lines = [
            self._t("SPAWN_EDIT_LINE").format(idx + 1, spawn.get("x", 0), spawn.get("y", 0), spawn.get("z", 0))
            for idx, spawn in enumerate(spawns)
        ]
        body_text = "\n".join(lines) if lines else self._t("SPAWN_EDIT_EMPTY")
        content = self._t("SPAWN_EDIT_BODY").format(len(spawns), body_text)
        form = ActionForm(title=self._t("SPAWN_EDIT_TITLE").format(team_name), content=content)
        form.add_button(
            self._t("BTN_ADD_SPAWN_HERE"),
            on_click=lambda sender, m=map_id, md=mode, t=team_id: self._add_spawn(sender, m, md, t),
        )
        for idx, spawn in enumerate(spawns):
            label = self._t("BTN_DELETE_SPAWN_COORD").format(
                idx + 1,
                float(spawn.get("x", 0)),
                float(spawn.get("y", 0)),
                float(spawn.get("z", 0)),
            )
            form.add_button(
                label,
                on_click=lambda sender, m=map_id, md=mode, t=team_id, i=idx: self._remove_spawn(sender, m, md, t, i),
            )
        form.add_button(self._t("BACK"), on_click=lambda sender, m=map_id, md=mode: self._show_mode_edit(sender, m, md))
        self._send_form(player, form)

    def _add_spawn(self, player: Player, map_id: str, mode: str, team_id: str) -> None:
        assert self.config_store is not None
        x, y, z, yaw, pitch, _dim = _player_location_tuple(player)
        spawn = {"x": x, "y": y, "z": z, "radius": 0, "yaw": yaw, "pitch": pitch}

        def updater(entry: Dict[str, Any]) -> None:
            for mode_cfg in entry.get("modes") or []:
                if str(mode_cfg.get("mode") or "").lower() != mode:
                    continue
                teams = mode_cfg.setdefault("teams", {})
                team = teams.setdefault(team_id, {"name": "红队" if team_id == TEAM_A else "蓝队", "spawns": []})
                team.setdefault("spawns", []).append(spawn)

        self.config_store.update_map(map_id, updater)
        team_name = "红队" if team_id == TEAM_A else "蓝队"
        player.send_message(self._t("SPAWN_ADDED").format(team_name))
        self._show_spawn_edit(player, map_id, mode, team_id)

    def _remove_spawn(self, player: Player, map_id: str, mode: str, team_id: str, index: int) -> None:
        assert self.config_store is not None

        def updater(entry: Dict[str, Any]) -> None:
            for mode_cfg in entry.get("modes") or []:
                if str(mode_cfg.get("mode") or "").lower() != mode:
                    continue
                team = (mode_cfg.get("teams") or {}).get(team_id) or {}
                spawns = list(team.get("spawns") or [])
                if 0 <= index < len(spawns):
                    spawns.pop(index)
                team["spawns"] = spawns
                mode_cfg.setdefault("teams", {})[team_id] = team

        self.config_store.update_map(map_id, updater)
        player.send_message(self._t("SPAWN_REMOVED"))
        self._show_spawn_edit(player, map_id, mode, team_id)

    # ---------- quick spawn commands (/addspawn, /rmspawn) ----------

    def _handle_quick_spawn_command(self, sender: CommandSender, command: Command, args: list[str]) -> bool:
        remove = command.name == "rmspawn"
        player = self._resolve_player_for_command_sender(sender)
        if player is None:
            sender.send_message(self._t("CMD_PLAYER_ONLY"))
            return True
        if not self._is_op(player):
            player.send_message(self._t("CMD_NO_PERMISSION"))
            return True
        assert self.config_store is not None
        args = list(args)
        # 队伍简写：/addspawn red → 缺省模式按 tdm 处理（红蓝队场景打字最少）
        if args and str(args[0]).strip().lower() not in KNOWN_MODES and normalize_team_arg(args[0]) is not None:
            args = ["tdm"] + args
        mode = str(args[0] if args else "tdm").strip().lower()
        if mode not in KNOWN_MODES:
            player.send_message(self._t("SPAWN_CMD_UNKNOWN_MODE").format(mode, "/".join(KNOWN_MODES)))
            return True
        team_ids = MODE_SPAWN_TEAMS.get(mode, ("a", "b"))
        team_id: Optional[str]
        if team_ids:
            team_id = normalize_team_arg(args[1] if len(args) > 1 else "")
            if team_id is None:
                player.send_message(self._t("SPAWN_CMD_USAGE").format(command.name))
                return True
        else:
            if len(args) > 1:
                player.send_message(self._t("SPAWN_CMD_MODE_NO_TEAMS").format(self._mode_label(mode), command.name, mode))
                return True
            team_id = "a"  # 无队伍模式：出生点统一放 a 池
        x, y, z, yaw, pitch, dim = _player_location_tuple(player)
        candidates = find_maps_at_point(self.config_store.maps, x, y, z, dim)
        if not candidates:
            player.send_message(self._t("SPAWN_CMD_NOT_IN_REGION"))
            return True
        map_cfg = candidates[0]
        map_id = str(map_cfg.get("id") or "")
        if remove:
            self._quick_remove_spawn(player, map_id, mode, team_id, x, y, z)
        else:
            self._quick_add_spawn(player, map_id, mode, team_id, x, y, z, yaw, pitch)
        return True

    def _team_display(self, team_id: str) -> str:
        name = "红队" if team_id == TEAM_A else "蓝队"
        return f"{TEAM_NAME_COLOR.get(team_id, '')}{name}"

    def _spawn_target_label(self, mode: str, team_id: Optional[str]) -> str:
        label = self._mode_label(mode)
        if team_id and team_id in MODE_SPAWN_TEAMS.get(mode, ("a", "b")):
            label = f"{label} · {self._team_display(team_id)}"
        return label

    def _quick_add_spawn(
        self,
        player: Player,
        map_id: str,
        mode: str,
        team_id: str,
        x: float,
        y: float,
        z: float,
        yaw: float,
        pitch: float,
    ) -> None:
        assert self.config_store is not None
        spawn = {"x": x, "y": y, "z": z, "radius": 0, "yaw": yaw, "pitch": pitch}

        def updater(entry: Dict[str, Any]) -> None:
            mode_cfg = get_mode_config(entry, mode)
            if mode_cfg is None:
                mode_cfg = {"mode": mode}  # 其余字段交由 normalize_map 补默认值
                entry.setdefault("modes", []).append(mode_cfg)
            teams = mode_cfg.setdefault("teams", {})
            team = teams.setdefault(team_id, {"name": "红队" if team_id == TEAM_A else "蓝队", "spawns": []})
            team.setdefault("spawns", []).append(spawn)

        self.config_store.update_map(map_id, updater)
        updated = self.config_store.maps.get(map_id) or {}
        team = ((get_mode_config(updated, mode) or {}).get("teams") or {}).get(team_id) or {}
        count = len(team.get("spawns") or [])
        player.send_message(
            self._t("SPAWN_CMD_ADDED").format(
                self._spawn_target_label(mode, team_id),
                str(updated.get("display_name") or map_id),
                x,
                y,
                z,
                count,
            )
        )
        self._sync_lobbies_for_map(map_id)

    def _quick_remove_spawn(
        self,
        player: Player,
        map_id: str,
        mode: str,
        team_id: str,
        x: float,
        y: float,
        z: float,
    ) -> None:
        assert self.config_store is not None
        map_cfg = self.config_store.maps.get(map_id) or {}
        mode_cfg = get_mode_config(map_cfg, mode) or {}
        teams = mode_cfg.get("teams") or {}
        if MODE_SPAWN_TEAMS.get(mode):
            pool_ids = [team_id]  # 红蓝队模式：只删指定队伍的点
        else:
            pool_ids = ["a", "b"]  # 无队伍模式：两个池都找，删全局最近的一个
        best = None  # (距离, 池id, 下标)
        for pool_id in pool_ids:
            found = nearest_spawn_index(list((teams.get(pool_id) or {}).get("spawns") or []), x, y, z)
            if found is not None and (best is None or found[1] < best[0]):
                best = (found[1], pool_id, found[0])
        if best is None or best[0] > SPAWN_CMD_REMOVE_RADIUS:
            nearest = f"{best[0]:.1f} 格" if best is not None else self._t("SPAWN_CMD_NEAREST_NONE")
            player.send_message(
                self._t("SPAWN_CMD_NONE_NEARBY").format(
                    SPAWN_CMD_REMOVE_RADIUS,
                    self._spawn_target_label(mode, team_id),
                    nearest,
                )
            )
            return
        dist, pool_id, index = best
        old_spawns = list((teams.get(pool_id) or {}).get("spawns") or [])
        removed = old_spawns[index] if 0 <= index < len(old_spawns) else {}
        remaining = max(0, len(old_spawns) - 1)

        def updater(entry: Dict[str, Any]) -> None:
            mode_cfg2 = get_mode_config(entry, mode)
            if mode_cfg2 is None:
                return
            team = (mode_cfg2.get("teams") or {}).get(pool_id)
            if not team:
                return
            spawns = list(team.get("spawns") or [])
            if 0 <= index < len(spawns):
                spawns.pop(index)
            team["spawns"] = spawns

        self.config_store.update_map(map_id, updater)
        player.send_message(
            self._t("SPAWN_CMD_REMOVED").format(
                self._spawn_target_label(mode, team_id),
                float(removed.get("x", 0)),
                float(removed.get("y", 0)),
                float(removed.get("z", 0)),
                remaining,
            )
        )
        self._sync_lobbies_for_map(map_id)

    # ---------- shooting range（靶场） ----------

    def _handle_setrange_command(self, sender: CommandSender, command: Command, args: list[str]) -> bool:
        player = self._resolve_player_for_command_sender(sender)
        if player is None:
            sender.send_message(self._t("CMD_PLAYER_ONLY"))
            return True
        if not self._is_op(player):
            player.send_message(self._t("CMD_NO_PERMISSION"))
            return True
        if self.config_store is None:
            player.send_message(self._t("PANEL_ERROR"))
            return True
        sub = str(args[0] if args else "").strip().lower()
        if sub in ("pos1", "pos2"):
            x, y, z, _yaw, _pitch, dim = _player_location_tuple(player)
            self.config_store.set_range_part(sub, {"x": x, "y": y, "z": z}, dim)
            player.send_message(self._t("RANGE_SET_OK").format(sub, x, y, z))
            return True
        if sub == "entry":
            x, y, z, yaw, pitch, dim = _player_location_tuple(player)
            self.config_store.set_range_part("entry", {"x": x, "y": y, "z": z, "yaw": yaw, "pitch": pitch}, dim)
            player.send_message(self._t("RANGE_SET_OK").format("entry", x, y, z))
            return True
        if sub == "show":
            cfg = self.config_store.get_range()
            if cfg is None:
                player.send_message(self._t("RANGE_SHOW_NONE"))
                return True
            pos1, pos2, entry = cfg["region"]["pos1"], cfg["region"]["pos2"], cfg["entry"]
            player.send_message(
                self._t("RANGE_SHOW").format(
                    cfg["dimension"],
                    pos1["x"], pos1["y"], pos1["z"],
                    pos2["x"], pos2["y"], pos2["z"],
                    entry["x"], entry["y"], entry["z"],
                )
            )
            return True
        if sub == "clear":
            self.config_store.clear_range()
            player.send_message(self._t("RANGE_CLEARED"))
            return True
        player.send_message(self._t("RANGE_USAGE"))
        return True

    def _range_cfg(self) -> Optional[Dict[str, Any]]:
        if self.config_store is None:
            return None
        return self.config_store.get_range()

    def _in_range(self, player: Optional[Player]) -> bool:
        name = self._player_name(player) if player is not None else ""
        return bool(name) and name in self.range_players

    def _enter_shooting_range(self, player: Player) -> None:
        cfg = self._range_cfg()
        if cfg is None:
            player.send_message(self._t("RANGE_NOT_CONFIGURED"))
            return
        # 进靶场后要靠按钮唤出靶场菜单/军械库，先关掉当前表单，
        # 否则新弹窗送不到客户端（"弹窗出不来"）
        self._close_open_form(player)
        if self._lobby_of(player.name) is not None:
            player.send_message(self._t("JOIN_FAIL_IN_GAME"))
            return
        if self._in_range(player):
            # 已在靶场：视为传回靶场入口
            entry = cfg["entry"]
            self._tp_player(
                player.name, float(entry["x"]), float(entry["y"]), float(entry["z"]),
                str(cfg["dimension"]), entry.get("yaw"), entry.get("pitch"),
            )
            player.send_message(self._t("RANGE_ALREADY_IN"))
            return
        if self._is_probably_dead(player):
            player.send_message(self._t("RANGE_ENTER_FAIL_DEAD"))
            return
        # 与对局相同的快照流程：进靶场前的背包/位置存 self.backups + 磁盘，退出/掉线自动恢复
        snap = snapshot_player(player, dimension_id_of(player.location))
        self.backups[player.name] = snap
        try:
            save_snapshot_disk(player.name, snap)
        except Exception as e:
            self._safe_log("warning", f"[ARCShooterGame] range backup disk fail for {player.name}: {e}")
        self._clear_player(player.name)
        self._set_gamemode(player.name, "0")
        try:
            if hasattr(player, "health"):
                player.health = getattr(player, "max_health", 20) or 20
        except Exception:
            pass
        self.range_players[player.name] = time.time()
        entry = cfg["entry"]
        self._tp_player(
            player.name, float(entry["x"]), float(entry["y"]), float(entry["z"]),
            str(cfg["dimension"]), entry.get("yaw"), entry.get("pitch"),
        )
        self._give_range_loadout(player, announce=False)
        player.send_message(self._t("RANGE_ENTERED"))

    def _show_range_menu(self, player: Player) -> None:
        if not self._in_range(player):
            return
        form = ActionForm(title=self._t("RANGE_MENU_TITLE"), content=self._t("RANGE_MENU_CONTENT"))
        form.add_button(self._t("RANGE_BTN_ARMORY"), on_click=lambda sender: self._show_armory(sender))
        form.add_button(
            self._t("RANGE_BTN_REGIVE"),
            on_click=lambda sender: self._give_range_loadout(sender, announce=True),
        )
        form.add_button(self._t("RANGE_BTN_ENTRY"), on_click=lambda sender: self._range_tp_to_entry(sender))
        form.add_button(self._t("RANGE_BTN_EXIT"), on_click=lambda sender: self._exit_range(sender))
        form.add_button(self._t("CLOSE"), on_click=lambda sender: None)
        self._send_form(player, form)

    def _range_tp_to_entry(self, player: Player) -> None:
        cfg = self._range_cfg()
        if cfg is None or not self._in_range(player):
            return
        entry = cfg["entry"]
        self._tp_player(
            player.name, float(entry["x"]), float(entry["y"]), float(entry["z"]),
            str(cfg["dimension"]), entry.get("yaw"), entry.get("pitch"),
        )

    def _try_open_range_menu(self, player: Player) -> bool:
        now = time.time()
        last = self._shop_open_at.get(player.name, 0.0)
        if now - last < SHOP_DEBOUNCE_SECONDS:
            return True
        self._shop_open_at[player.name] = now
        self._show_range_menu(player)
        return True

    def _give_range_loadout(self, player: Player, *, announce: bool = False) -> None:
        """按玩家当前军械库预设（经等级/槽位清洗）发放测试武器 + 弧光币。"""
        if self.config_store is None:
            return
        ps = PlayerState(name=player.name, team=TEAM_A, points=0)
        weapons = self.config_store.weapons
        defaults = self._default_weapons()
        saved = None
        if self.loadout_store is not None:
            saved = self.loadout_store.get(player.name, defaults=defaults)
        try:
            strategy = resolve_acquire_strategy(key=ACQUIRE_ARMORY)
            strategy.assign_on_match_start(
                ps,
                weapons,
                None,
                defaults=defaults,
                saved_loadout=saved,
                player_level=self._player_level(player.name),
                gadget_slots=self._gadget_slot_count(),
            )
        except Exception as e:
            self._safe_log("error", f"[ARCShooterGame] range loadout assign: {e}\n{traceback.format_exc()}")
            return
        self._clear_player(player.name)
        self._give_loadout_items(player, ps)
        name = self._player_name(player)
        try:
            self.server.scheduler.run_task(
                self, lambda p=name: self._apply_range_ammo_by_name(p, ps), delay=3,
            )
        except Exception:
            if self._is_valid_player(player):
                self._apply_owned_weapon_ammo(player, ps)
        if announce:
            player.send_message(self._t("RANGE_LOADOUT_REGIVEN"))

    def _apply_range_ammo_by_name(self, player_name: str, ps: Any) -> None:
        player = self._get_player(player_name)
        if player is None or not self._in_range(player):
            return
        self._apply_owned_weapon_ammo(player, ps)

    def _exit_range(self, player: Player) -> None:
        self.range_players.pop(player.name, None)
        # after_match=True：先清靶场物品再还原进入前快照（含传送回原位置、恢复游戏模式）
        self._restore_player(player, force=True, after_match=True)
        player.send_message(self._t("RANGE_EXITED"))

    def _enforce_shooting_range(self) -> None:
        cfg = self._range_cfg()
        if cfg is None or not self.range_players:
            return
        dim = str(cfg["dimension"] or "overworld")
        region_like = {"region": cfg["region"]}
        entry = cfg["entry"]
        for name in list(self.range_players.keys()):
            player = self._get_player(name)
            if player is None:
                continue
            loc = player.location
            if normalize_dimension_name(dimension_id_of(loc)) != normalize_dimension_name(dim) \
                    or not point_in_region(
                        region_like, float(loc.x), float(loc.y), float(loc.z)
                    ):
                self._tp_player(
                    name, float(entry["x"]), float(entry["y"]), float(entry["z"]),
                    dim, entry.get("yaw"), entry.get("pitch"),
                )
                player.send_message(self._t("RANGE_PULLBACK"))

    def _show_mode_settings_form(self, player: Player, map_id: str, mode: str) -> None:
        assert self.config_store is not None
        map_cfg = self.config_store.maps.get(map_id)
        mode_cfg = get_mode_config(map_cfg or {}, mode) if map_cfg else None
        if mode_cfg is None:
            self._show_mode_edit(player, map_id, mode)
            return

        def on_submit(p: Player, json_str: str) -> None:
            data = _parse_modal_form(json_str)
            try:
                target = max(1, int(str(data[0] or "50")))
                max_team = max(1, int(str(data[1] or "8")))
                match_minutes = max(1, int(str(data[2] or "5")))
            except ValueError:
                p.send_message(self._t("CREATE_MAP_FAIL").format("invalid number"))
                self._show_mode_edit(p, map_id, mode)
                return

            def updater(entry: Dict[str, Any]) -> None:
                for mode_item in entry.get("modes") or []:
                    if str(mode_item.get("mode") or "").lower() != mode:
                        continue
                    mode_item["target_score"] = target
                    mode_item["max_players_per_team"] = max_team
                    mode_item["match_time_minutes"] = match_minutes

            self.config_store.update_map(map_id, updater)
            p.send_message(self._t("MODE_SETTINGS_OK"))
            self._sync_lobbies_for_map(map_id)
            self._show_mode_edit(p, map_id, mode)

        form = ModalForm(
            title=self._t("MODE_SETTINGS_TITLE").format(self._mode_label(mode)),
            controls=[
                TextInput(label=self._t("MODE_SETTINGS_TARGET"), default_value=str(mode_cfg.get("target_score", 50))),
                TextInput(label=self._t("MODE_SETTINGS_MAX"), default_value=str(mode_cfg.get("max_players_per_team", 8))),
                TextInput(
                    label=self._t("MODE_SETTINGS_MATCH_TIME"),
                    default_value=str(mode_cfg.get("match_time_minutes", 5)),
                ),
            ],
            on_submit=on_submit,
        )
        self._send_form(player, form)
