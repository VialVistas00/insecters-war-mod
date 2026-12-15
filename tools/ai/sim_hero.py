#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sim_hero —— 《微观战争》HeroAI 的 headless 仿真器（服务器侧批量跑用）。

为什么要有它：
  真实对局一局 100 秒、还要点 UI 开局，一天跑不了几局；参数组合有几十种，
  本地根本扫不完。这里把 HeroAI 的状态机 + 地图地形 + 单位数值复刻成纯 Python，
  一局 180 秒的仿真是毫秒级，128 核可以几小时扫完所有参数组合。

保真度边界（重要，别当成真机）：
  * 地形用真实 map.tile.iw 的 ground 矩形，站立面/落差/卡位都是真的
  * 兵线用真实 map.path.iw 的路点
  * 单位数值/护甲克制用 iw_units.json（源自地图 obc）
  * 决策优先级、模式、阈值与 iw-opensource/src/HeroAI.cs 同名同义
  * 不模拟：动画、Spine、碰撞体形状、物理惯性、网络同步、连招抬手时间

用法：
  python3 sim_hero.py --map 据点战 --seed 1 --duration 180
  python3 sim_hero.py --tune '{"pickupHealthRate":0.6}' --map 据点战
  python3 sim_hero.py --json        # 只输出一行 JSON（给 sweep.py 用）
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

# ---------------------------------------------------------------- 数值表
ARMOR_NAMES = ["轻甲", "重甲", "建筑", "英雄", "特殊防御"]
ATK_NAMES = ["子弹", "爆破", "技能", "火焰", "近战", "穿甲"]
RATE = [
    [1.0, 0.9, 0.8, 0.9],
    [0.7, 1.1, 1.1],
    [1.0, 1.0, 0.2, 1.1],
    [1.0, 1.1, 0.9],
    [1.0, 0.8, 1.1, 0.8],
    [1.0, 1.2, 1.1],
]

UNITS = {
    # proto: hp, armor, atk, atk_type, range, interval, speed, award
    "AntMarch":     (120, 0, 2, 5, 1.2, 0.5, 2.6, 35),
    "AntShrapnel":  (80, 0, 18, 1, 4.0, 1.2, 2.4, 50),
    "AntArmoure":   (520, 1, 14, 4, 1.2, 0.9, 1.8, 160),
    "AntShield":    (550, 1, 10, 4, 1.2, 1.0, 1.6, 180),
    "AntFirebat":   (360, 1, 10, 3, 2.0, 1.0, 2.0, 140),
    "BeeInfantry":  (100, 0, 3, 0, 2.0, 0.5, 2.8, 35),
    "BeeFirepower": (80, 0, 12, 5, 4.0, 0.8, 2.2, 50),
    "BeeMedic":     (150, 0, 0, 0, 2.0, 1.0, 2.4, 45),
    "BeeVariation": (620, 1, 50, 4, 1.5, 1.4, 2.0, 200),
    "AntBase":      (3000, 2, 0, 0, 0, 1.0, 0, 0),
    "BeeBase":      (3000, 2, 0, 0, 0, 1.0, 0, 0),
    "AntFactory":   (1200, 2, 0, 0, 0, 1.0, 0, 0),
    "BeeFactory":   (1200, 2, 0, 0, 0, 1.0, 0, 0),
    "Stronghold":   (1500, 2, 8, 0, 6.0, 1.0, 0, 0),
    "AntHero":      (550, 3, 12, 0, 7.0, 0.25, 4.2, 200),
    "BeeHero":      (550, 3, 12, 0, 7.0, 0.25, 4.2, 200),
}
ANT_ROSTER = ["AntMarch", "AntShrapnel", "AntArmoure", "AntShield", "AntFirebat"]
BEE_ROSTER = ["BeeInfantry", "BeeFirepower", "BeeMedic", "BeeVariation"]

# 每阵营三个英雄位的类型（对应原版 GameScene.CreateAiPlayer 的补位顺序 2/1/0）：
#   battlefront = 光剑战士（技能直接放，canDo 就出手）
#   command     = 战术指挥官（技能 needClick，要点目标）
#   engine      = 工程师（技能 needClick）
KINDS = ("command", "engine", "battlefront")

SP_MAX = 40.0
SP_REGEN_IDLE = 4.0
SP_REGEN_FIGHT = 2.4


def apply_damage(u, dmg):
    """先扣护盾再扣血（原版 Life.injure 的护盾优先规则）。"""
    if u.shield > 0 and dmg > 0:
        absorbed = min(u.shield, dmg)
        u.shield -= absorbed
        dmg -= absorbed
    if dmg > 0:
        u.hp -= dmg
        if u.ai is not None:
            u.ai.last_dmg_time = u.ai.w.t


def rate_of(atk_type, armor):
    if atk_type < 0 or atk_type >= len(RATE):
        return 1.0
    row = RATE[atk_type]
    if armor < 0 or armor >= len(row):
        return 1.0
    return row[armor]


# ---------------------------------------------------------------- 地形
class Terrain(object):
    def __init__(self, rec):
        self.w = int(rec["width"])
        self.h = int(rec["height"])
        self.solid = [[False] * self.w for _ in range(self.h)]
        for q in rec.get("ground", []):
            x0, y0, x1, y1 = q
            for y in range(max(0, y0), min(self.h, y1 + 1)):
                row = self.solid[y]
                for x in range(max(0, x0), min(self.w, x1 + 1)):
                    row[x] = True
        # 每列的可站立高度：从 y=0 **连续堆叠**到哪一格为止。
        # 不能用"该列最高实心格"——地图上方的悬空平台/天花板会把整列顶面
        # 抬到天上，AI 于是在平地上被判成"8 格台阶跳不上去"，兵线直接堵死
        # （b1 批次里双方都停在中路的根因）。
        self.col_top = [0] * self.w
        for x in range(self.w):
            top = 0
            for y in range(self.h):
                if self.solid[y][x]:
                    top = y + 1
                else:
                    break
            self.col_top[x] = top
        self.board = [[int(v) for v in q] for q in rec.get("board", [])]

    def top_at(self, x):
        xi = int(x)
        if xi < 0:
            xi = 0
        elif xi >= self.w:
            xi = self.w - 1
        return self.col_top[xi]

    def inside_ground(self, x, y):
        xi, yi = int(x), int(y)
        if xi < 0 or yi < 0 or xi >= self.w or yi >= self.h:
            return False
        return self.solid[yi][xi]


# ---------------------------------------------------------------- 单位
class Unit(object):
    __slots__ = ("team", "x", "y", "hp", "hp_max", "armor", "atk", "atk_type",
                 "shield", "shield_max",
                 "rng", "icd", "speed", "kind", "proto", "alive", "next_shot",
                 "path_idx", "lane", "ai", "hp_frac")

    def __init__(self, proto, team, x, y, hp=None, armor=None):
        d = UNITS.get(proto, (100, 0, 5, 0, 2.0, 0.6, 2.5, 0))
        self.proto = proto
        self.team = team
        self.x = float(x)
        self.y = float(y)
        self.hp = float(hp if hp is not None else d[0])
        self.hp_max = self.hp
        self.armor = armor if armor is not None else d[1]
        self.atk = d[2]
        self.atk_type = d[3]
        self.rng = d[4]
        self.icd = d[5]
        self.speed = d[6]
        self.kind = "soldier"
        self.alive = True
        self.next_shot = 0.0
        self.path_idx = 0
        self.lane = 0
        self.ai = None
        self.hp_frac = 1.0
        # 英雄护盾（原版 obc 里 AntHero/BeeHero 的 guard=200）：
        # 先吸伤害再掉血，是英雄能站住的关键。仿真早先没有护盾，
        # 6 个英雄在中场互殴 10 秒就倒一个，死亡 15 次/局，永远推不到塔下。
        self.shield_max = 200.0 if proto in ("AntHero", "BeeHero") else 0.0
        self.shield = self.shield_max

    @property
    def rate(self):
        return self.hp / self.hp_max if self.hp_max > 0 else 0.0


# ---------------------------------------------------------------- HeroAI 参数
DEFAULT_PARAMS = dict(
    # 技能
    skill_check_interval=0.25,
    skill_rotate_interval=0.8,
    skill_search_scale=1.6,
    skill_teamfight=2,
    skill_cost=(4, 6, 8),
    skill_cd=(3.0, 5.0, 8.0),
    skill_dmg=(120, 150, 260),
    skill_range=(7.0, 6.0, 8.0),
    # SP 高于这个比例且技能打不到人时，主动前压到射程内（像真人贴上去换血）
    approach_sp=0.55,
    # 战术指挥官 / 工程师的技能是 needClick 型（要点到目标），只在近距离才敢点
    needclick_range=6.0,
    # 战斗
    shoot_range=9.0,
    gank_target_hp=0.45,
    gank_max_dist=14.0,
    combat_memory=3.5,
    # 撤退
    low_health_rate=0.45,
    retreat_recover=0.62,
    retreat_max_time=4.0,
    home_radius=9.0,
    # 补给
    low_sp_rate=0.2,
    pickup_health_rate=0.7,
    pickup_search_dist=45.0,
    pickup_min_from_home=12.0,
    pickup_max_vert=3.0,
    pickup_giveup=6.0,
    pickup_block=25.0,
    # 清兵
    lane_crowd=3,
    lane_radius=12.0,
    lane_interval=0.6,
    # 拆塔
    siege_search=26.0,
    siege_min_allies=1,
    siege_min_hp=0.5,
    siege_danger_range=7.0,
    siege_danger_allies=1,
    siege_attack_interval=0.65,
    siege_damage_rate=2.5,
    # 塔威胁
    tower_threat_range=13.0,
    tower_threat_interval=0.5,
    # 卡位
    stuck_check=0.6,
    stuck_dist=0.35,
    stuck_retry_limit=2,
    stuck_hot_radius=3.0,
    # 游走
    roam_interval=18.0,
    home_stay_limit=4.0,
)


class HeroAI(object):
    """对应 HeroAI.cs 的决策部分：模式优先级 + 技能 + 补给 + 卡位。"""

    def __init__(self, hero, world, params, kind="battlefront"):
        self.kind = kind          # battlefront / command / engine（后两者技能是 needClick 型）
        self.h = hero
        self.w = world
        self.p = params
        self.mode = "pushLane"
        self.sp = SP_MAX * 0.5
        self.cd = [0.0, 0.0, 0.0]
        self.front = None
        self.next_skill = 0.0
        self.next_siege = 0.0
        self.last_slot = 0
        self.next_lane_scan = 0.0
        self.lane_crowd = 0
        self.pickup = None
        self.pickup_start = 0.0
        self.pickup_best = math.inf
        self.pickup_progress = 0.0
        self.pickup_overlap = 0.0
        self.pickup_seconds = 0.0
        self.pickup_stalls = 0
        self.pickup_block = {}
        self.retreat_time = 0.0
        self.retreat_cooldown = 0.0
        self.home_stay = 0.0
        self.last_dmg_time = -99.0
        self.last_combat = -99.0
        self.stuck_cnt = 0
        self.stuck_retry = 0
        self.stuck_hot = (0.0, 0.0)
        self.stuck_hot_n = 0
        self.next_stuck_check = 0.0
        self.last_pos = (hero.x, hero.y)
        self.stats = dict(skills=0, casts_by_slot=[0, 0, 0], gank=0, siege_hits=0,
                          stuck=0, tower_flee=0, gank_blocked=0, pack_hp=0, pack_sp=0,
                          pickup_giveup=0, deaths=0, tower_deaths=0, home_samples=0,
                          modes={}, by_kind={})
        # "像真人"用：活跃度与 SP 利用率
        self.travel = 0.0
        self.sp_sum = 0.0
        self.sp_ticks = 0
        self.damage_dealt = 0.0
        self.skill_damage = 0.0
        self.lifetime = 0.0
        self.pickup_jump_start = -1.0
        self.dead_until = None
        self.respawn_time = 2.0 * params.get("respawn_level", 6)
        self.slot_rotate_time = 0.0

    # ---------- 工具 ----------
    def allies_in(self, r):
        n = 0
        for u in self.w.units:
            if u.alive and u.team == self.h.team and u is not self.h:
                if self.p.get("soldier_cover"):
                    if u.kind == "soldier" and math.hypot(u.x - self.h.x, u.y - self.h.y) <= r:
                        n += 1
                elif abs(u.x - self.h.x) <= r and abs(u.y - self.h.y) <= r + 2:
                    n += 1
        return n

    def enemies_in(self, r):
        out = []
        for u in self.w.units:
            if u.alive and u.team != self.h.team:
                if abs(u.x - self.h.x) <= r and abs(u.y - self.h.y) <= r + 2:
                    out.append(u)
        return out

    def nearest_enemy(self, r):
        best = None
        bd = 1e9
        for u in self.w.units:
            if not u.alive or u.team == self.h.team:
                continue
            d = math.hypot(u.x - self.h.x, u.y - self.h.y)
            if d <= r and d < bd:
                bd = d
                best = u
        return best

    def nearest_enemy_building(self, r):
        """附近的敌方建筑（基地/工厂/对方据点）。

        中立的 Stronghold（team=None）不算：原版里中立据点要先占领才成为
        可攻击目标，把它算成敌人会让 AI 100% 停在 siege 模式。
        """
        best = None
        bd = 1e9
        for b in self.w.buildings:
            if not b.alive or b.team is None or b.team == self.h.team:
                continue
            d = math.hypot(b.x - self.h.x, b.y - self.h.y)
            if d <= r and d < bd:
                bd = d
                best = b
        return best

    def nearest_home(self):
        return self.w.home_pos[self.h.team]

    def dist_home(self):
        hx, hy = self.nearest_home()
        return math.hypot(self.h.x - hx, self.h.y - hy)

    def at_home(self):
        return self.dist_home() < self.p["home_radius"]

    # ---------- 决策 ----------
    def update_mode(self, t):
        p = self.p
        # 1) 塔下危险（任何模式都打断）
        tb = self.nearest_enemy_building(p["tower_threat_range"])
        if tb is not None and not self.at_home():
            allies = self.allies_in(p["tower_threat_range"] + 3)
            if allies < p["siege_danger_allies"]:
                # 本轮同步 C# 改动：删掉"siege 且血健康就豁免"，
                # 那正是送塔主因——AI 顶着敌方塔硬拆，几秒被打死。
                if (t - self.last_dmg_time) < 1.5 or self.h.rate < 0.85:
                    if self.mode != "retreat":
                        self.stats["tower_flee"] += 1
                    self.mode = "retreat"
                    return

        hp = self.h.rate
        hurt = (t - self.last_dmg_time) < 2.0
        cover = self.allies_in(9.0)
        # 有掩护时更敢打。原来 0.45*0.7=31.5% 就撤，混战里几乎一直在撤
        # （b8 撤退占比 29%），现在封顶 0.32、有掩护再乘 0.85。
        retreat_hp = min(p["low_health_rate"], 0.42) * (0.85 if cover >= 2 else 1.0)
        # 2) 濒死 / 挨打半血
        # 撤退冷却：刚撤过一次 6 秒内不再因同样条件撤，否则血没回满就来回横跳
        if t < self.retreat_cooldown:
            retreat_hp *= 0.5
        # 被 2 人以上围攻且血量过半 → 也该退（真人不会 1v2 硬顶，
        # 仿真里这是死亡 15 次/局的主要来源）
        outnumbered = len(self.enemies_in(9.0)) >= 2
        if hp <= 0.18 or (hp < retreat_hp and hurt) or (outnumbered and hp < 0.55):
            if not self.at_home():
                # b4：还有 1/4 血、身边有队友 → 不跑，改成清兵（边打边退）。
                # 真人残血时也是"退半步继续输出"，一路跑回家等于退出战斗。
                if hp > 0.25 and cover >= 1:
                    if self.mode != "farmLane":
                        self.mode = "farmLane"
                        return
                if self.mode != "retreat":
                    self.retreat_cooldown = t + 6.0
                self.mode = "retreat"
                return

        if p.get("group_push") and hp >= 0.6 and cover >= 2:
            nearby = self.enemies_in(12.0)
            if len(nearby) < cover and not any(unit.kind == "hero" for unit in nearby):
                building = self.nearest_enemy_building(p["siege_search"])
                self.mode = "siege" if building and abs(building.y - self.h.y) <= 5 else "groupPush"
                return

        # 3) 兵线聚集
        if t >= self.next_lane_scan:
            self.next_lane_scan = t + p["lane_interval"]
            self.lane_crowd = sum(
                unit.kind == "soldier" and
                math.hypot(unit.x - self.h.x, unit.y - self.h.y) <= p["lane_radius"]
                for unit in self.enemies_in(p["lane_radius"]))
        if self.lane_crowd >= p["lane_crowd"]:
            self.mode = "farmLane"
            return

        # 4) 补给：能量低或血量低
        hold = (p.get("hold_formation") and not hurt and hp >= p["siege_min_hp"]
                and cover >= max(2, p["siege_min_allies"])
                and self.nearest_enemy_building(p["siege_search"]) is not None)
        if not hold and (self.sp / SP_MAX < p["low_sp_rate"] or hp < p["pickup_health_rate"]):
            pk = self.find_pickup(t)
            if pk is not None:
                self.mode = "contestPickup"
                return

        # 5) 残血敌人
        gt = self.find_gank(t)
        if gt is not None:
            self.mode = "gank"
            return

        # 5.5) 能量攒着却打不到人 → 主动前压到技能射程内。
        # 真人不会手里握着 80% 能量站在技能射程外；b1 批次里 SP 均值 34/40
        # 就是这个缺口的直接证据。
        # 但只对**同一层**的目标前压：跨 4 格以上高差是走不过去的（实测
        # approach 追高处目标会让 AI 顶着墙走，卡位从 0 爆到 750 次/局）。
        if self.sp / SP_MAX >= p["approach_sp"]:
            tgt = self.nearest_enemy(p["shoot_range"] * p["skill_search_scale"])
            if tgt is not None and abs(tgt.y - self.h.y) <= 3.0:
                d = math.hypot(tgt.x - self.h.x, tgt.y - self.h.y)
                if d > min(p["skill_range"]) + 1.0:
                    self.mode = "approach"
                    return

        # 6) 拆塔
        sb = self.nearest_enemy_building(p["siege_search"])
        if sb is not None:
            # 建筑必须"够得着"（同层或只高 3 格以内），否则 AI 会顶着墙走
            # （b16 里 siege 占 67.8%、卡位 860 次/局、死亡 0 全部源于此）
            reachable = abs(sb.y - self.h.y) <= 5.0
            if reachable and self.h.rate >= p["siege_min_hp"] \
                    and self.allies_in(p["siege_search"]) >= p["siege_min_allies"]:
                self.mode = "siege"
                return

        # 7) 脱战抢点
        if (t - self.last_combat) > p["combat_memory"]:
            pk = self.find_pickup(t)
            if pk is not None:
                hx, hy = self.nearest_home()
                if math.hypot(pk[1] - hx, pk[2] - hy) >= p["pickup_min_from_home"]:
                    self.mode = "contestPickup"
                    return

        self.mode = "pushLane"

    def find_gank(self, t):
        p = self.p
        best = None
        bd = p["gank_max_dist"]
        for u in self.w.units:
            if not u.alive or u.team == self.h.team or u.kind != "hero":
                continue
            if u.rate > p["gank_target_hp"]:
                continue
            d = math.hypot(u.x - self.h.x, u.y - self.h.y)
            if d >= bd:
                continue
            tb = self.w.nearest_enemy_building_to(u, p["tower_threat_range"], self.h.team)
            if tb is not None and self.allies_in(p["tower_threat_range"]) < p["siege_danger_allies"]:
                self.stats["gank_blocked"] += 1
                continue
            bd = d
            best = u
        return best

    def find_pickup(self, t, retreating=False):
        p = self.p
        prefer_hp = self.h.rate < p["pickup_health_rate"]
        if p.get("targeted_pickup"):
            if not prefer_hp and (self.mode == "retreat" or self.sp / SP_MAX >= p["low_sp_rate"]):
                return None
        best = None
        bs = 1e9
        for i, pk in enumerate(self.w.pickups):
            if retreating and (pk["kind"] != "health" or
                               abs(pk["x"] - self.nearest_home()[0]) > abs(self.h.x - self.nearest_home()[0])):
                continue
            if p.get("targeted_pickup") and (pk["kind"] == "health") != prefer_hp:
                continue
            if not pk["alive"]:
                continue
            if self.pickup_block.get(i, -1) > t:
                continue
            if (not retreating and p.get("share_pickups") and self.teammate_heading_to(i)
                    and abs(pk["x"] - self.h.x) > p.get("claim_bypass", -1)):
                continue
            delta_y = pk["y"] - self.h.y
            short_jump = (p.get("short_jump") and not retreating and
                          abs(pk["x"] - self.h.x) <= 5 and 0 < delta_y <= 3.25)
            if not short_jump and abs(delta_y) > p["pickup_max_vert"]:
                continue
            d = math.hypot(pk["x"] - self.h.x, pk["y"] - self.h.y)
            if d > p["pickup_search_dist"]:
                continue
            if pk["kind"] == "sp" and d > p.get("sp_detour", p["pickup_search_dist"]):
                continue
            score = d * (0.6 if (prefer_hp and pk["kind"] == "health")
                         or ((not prefer_hp) and pk["kind"] == "sp") else 1.0)
            if score < bs:
                bs = score
                best = (i, pk["x"], pk["y"])
        return best

    def teammate_heading_to(self, index):
        return any(other is not self and other.h.team == self.h.team and other.h.alive
                   and other.pickup == index and other.mode in ("contestPickup", "retreat")
                   for other in self.w.heroes)

    def cast_skill(self, t):
        """本轮改动：能放就放（canDo 已保证能量/CD）。"""
        p = self.p
        if t < self.next_skill:
            return
        self.next_skill = t + p["skill_check_interval"]
        tgt = self.nearest_enemy(self.p["shoot_range"] * p["skill_search_scale"])
        if tgt is None:
            return
        start = self.last_slot + 1 if (t - self.slot_rotate_time) >= p["skill_rotate_interval"] else self.last_slot
        if start < 1:
            start = 1
        for k in range(3):
            idx = ((start - 1 + k) % 3)
            cost = p["skill_cost"][idx]
            if self.cd[idx] > 0 or self.sp < cost:
                continue
            # b7：目标太远就先别放（空放既浪费 SP 也浪费 CD）。
            # 距离超过"最远技能射程 + 1.5"时不交技能，交给 approach 模式先贴近。
            d_now = math.hypot(tgt.x - self.h.x, tgt.y - self.h.y)
            if d_now > max(p["skill_range"]) + 1.5:
                continue
            # 射程校验（本轮同步 C# 改动）：
            # 1) 所有英雄都要目标真的在普攻射程(9)内才出手 —— 之前 14.4 格也放，
            #    就是真机上"对着空气放光剑/回旋镖"，SP 白烧还进 CD；
            # 2) 战术指挥官 / 工程师的技能是 needClick 型（要点到目标），
            #    只有 6 格内才敢点。
            if d_now > p["shoot_range"]:
                continue
            if self.kind != "battlefront" and d_now > p["needclick_range"]:
                continue
            self.sp -= cost
            self.cd[idx] = p["skill_cd"][idx]
            self.last_slot = idx + 1
            self.slot_rotate_time = t
            self.stats["skills"] += 1
            self.stats["by_kind"][self.kind] = self.stats["by_kind"].get(self.kind, 0) + 1
            self.stats["casts_by_slot"][idx] += 1
            self.hit(tgt, p["skill_dmg"][idx], 2)
            self.last_combat = t
            return

    def hit(self, tgt, dmg, atk_type):
        real = dmg * rate_of(atk_type, tgt.armor) * self.w.rng.uniform(0.88, 1.12)
        apply_damage(tgt, real)
        self.skill_damage += real
        self.damage_dealt += real
        if tgt.hp <= 0:
            tgt.alive = False

    # ---------- 每 tick ----------
    def tick(self, t, dt):
        p = self.p
        h = self.h
        if not h.alive:
            return
        self.lifetime += dt
        self.sp_sum += self.sp
        self.sp_ticks += 1
        self.update_mode(t)
        # 冷却
        for i in range(3):
            if self.cd[i] > 0:
                self.cd[i] = max(0.0, self.cd[i] - dt)
        # SP 回复
        in_fight = (t - self.last_combat) < 1.5
        self.sp = min(SP_MAX, self.sp + (SP_REGEN_FIGHT if in_fight else SP_REGEN_IDLE) * dt)
        # 生命回复：原版英雄带"血量回速"属性（config.cfg 的 points 里就有这一项），
        # 脱战后会持续回血。仿真早先没有这条，英雄血只降不升，一旦掉到撤退线
        # 就只能一直撤（retreat 占比长期 26%）。
        idle = (t - self.last_dmg_time) > 3.0
        regen = 0.030 if idle else 0.006
        if self.h.hp < self.h.hp_max:
            self.h.hp = min(self.h.hp_max, self.h.hp + self.h.hp_max * regen * dt)
        # 技能（"能放就放"）
        self.cast_skill(t)
        # 统计
        self.stats["modes"][self.mode] = self.stats["modes"].get(self.mode, 0) + 1
        if self.at_home():
            self.stats["home_samples"] += 1
            self.home_stay += dt
        else:
            self.home_stay = 0.0
        if self.mode == "retreat":
            self.retreat_time += dt
            if self.h.rate >= p["retreat_recover"] or self.retreat_time >= p["retreat_max_time"]:
                self.retreat_time = 0.0
                self.mode = "pushLane"
        # 移动目标
        tx, ty = self.move_target(t)
        self.step_toward(tx, dt, t)
        # 普攻
        self.do_attack(t)
        if self.mode == "siege" and t >= self.next_siege:
            target = self.nearest_enemy_building(p["siege_search"])
            if target is not None:
                self.next_siege = t + p["siege_attack_interval"]
                power = max(5, int(max(5, self.h.atk) * p["siege_damage_rate"]))
                apply_damage(target, power * rate_of(self.h.atk_type, target.armor))
                target.alive = target.hp > 0
                self.stats["siege_hits"] += 1
        # 补给拾取
        self.try_pickup(t, dt)

    def move_target(self, t):
        h = self.h
        if self.mode == "groupPush":
            return self.w.home_pos["bee" if h.team == "ant" else "ant"]
        if self.mode == "retreat":
            if self.p.get("model_retreat_pickup") and h.rate < self.p["low_health_rate"]:
                medical = self.find_pickup(t, retreating=self.p.get("safe_retreat"))
                if medical is not None:
                    return medical[1], medical[2]
            # 后撤 6 格（"边打边退"）。
            # 试过"撤到最近的己方建筑"，实测反而更差：己方建筑含工厂（x=2，贴地图
            # 边缘），AI 一路缩到工厂角落反复撞墙 —— 卡位 731 次/局、死亡 0（都不参战）。
            hx, _ = self.nearest_home()
            sign = 1.0 if hx >= h.x else -1.0
            return (h.x + sign * 6.0, self.w.walk_y(h.team, h.x + sign * 6.0, h.y, h.lane))
        if self.mode == "contestPickup":
            pk = self.find_pickup(t)
            if pk is not None:
                return (pk[1], pk[2])
            hx, hy = self.nearest_home()
            return (hx, hy)
        if self.mode == "gank":
            gt = self.find_gank(t)
            if gt is not None:
                return (gt.x, gt.y)
        if self.mode == "approach":
            tg = self.nearest_enemy(self.p["shoot_range"] * self.p["skill_search_scale"])
            if tg is not None and abs(tg.y - self.h.y) <= 3.0:
                return (tg.x, tg.y)
        if self.mode == "siege":
            eb = self.nearest_enemy_building(self.p["siege_search"])
            if eb is not None and abs(eb.y - self.h.y) <= 5.0:
                return (eb.x, eb.y)
        # push/farm/roam
        # b11：兵线占优就直接压敌方建筑（真人看到对面清不动兵就上塔）；
        # 否则去"兵线交汇点"（真人在中路打）；再否则跟己方最前小兵。
        if self.w.team_advantage(h.team, h.lane) >= 1:
            eb = self.nearest_enemy_building(self.p["siege_search"] * 3.0)
            if eb is not None and abs(eb.y - h.y) <= 5.0:
                return (eb.x, eb.y)
        mp = self.w.meet_point(h.team, h.lane)
        if mp is not None and abs(mp[0] - h.x) > 4.0:
            return mp
        if (t - self.last_combat) > 4.0:
            eb = self.nearest_enemy_building(self.p["siege_search"])
            if eb is not None:
                return (eb.x, eb.y)
            other = "bee" if self.h.team == "ant" else "ant"
            if other in self.w.home_pos:
                return self.w.home_pos[other]
        pt = self.w.front_point(h.team, h.lane)
        return pt

    def step_toward(self, tx, dt, t, free=False):
        p = self.p
        h = self.h
        dx = tx - h.x
        adx = abs(dx)
        stop_distance = 0.25 if self.p.get("precise_pickup") and self.mode == "contestPickup" else 0.6
        if adx < stop_distance:
            self.settle_height()
            return
        step = min(h.speed * dt, adx)
        nx = h.x + (step if dx > 0 else -step)
        nt = self.w.climb_y(nx, h.y) if free else self.w.walk_y(h.team, nx, h.y, h.lane)
        if nt - h.y > 3.0:
            # 台阶太高：模拟"跳不上去"
            self.on_blocked(t)
            return
        h.x = nx
        h.y = nt
        self.travel += step
        if t >= self.next_stuck_check:
            self.next_stuck_check = t + p["stuck_check"]
            moved = math.hypot(h.x - self.last_pos[0], h.y - self.last_pos[1])
            self.last_pos = (h.x, h.y)
            if moved >= p["stuck_dist"]:
                self.stuck_cnt = 0
                self.stuck_retry = 0

    def settle_height(self):
        h = self.h
        h.y = self.w.walk_y(h.team, h.x, h.y, h.lane)

    def on_blocked(self, t):
        """对应 C# CheckStuck：撞墙先累积，连续撞才计入一次自救（跳→横移→放弃目标）。"""
        p = self.p
        h = self.h
        self.stuck_cnt += 1
        # 只有连续 stuck_check 时长都推进不了，才算一次真正的卡位
        if self.stuck_cnt < 3:
            return
        self.stuck_cnt = 0
        self.stats["stuck"] += 1
        self.stuck_retry += 1
        if self.stuck_retry == 1:
            # 尝试跳（放宽台阶限制一次，模拟 Jump）
            side = 1 if h.x < self.w.width * 0.5 else -1
            nt = self.w.terrain.top_at(h.x + side)
            if nt - h.y <= 3.0:
                h.x += side
                h.y = nt
            return
        if self.stuck_retry >= p["stuck_retry_limit"]:
            d_hot = math.hypot(h.x - self.stuck_hot[0], h.y - self.stuck_hot[1])
            if d_hot <= p["stuck_hot_radius"]:
                self.stuck_hot_n += 1
            else:
                self.stuck_hot = (h.x, h.y)
                self.stuck_hot_n = 1
            # 放弃当前目标（pushLane 时等价于重新找最前线）
            self.front = None
            self.pickup = None
            self.stuck_retry = 0
            if self.stuck_hot_n >= 2:
                # 强制朝家里退一段，脱离死角
                hx, _ = self.nearest_home()
                sign = 1.0 if hx >= h.x else -1.0
                h.x += sign * 3.0
                h.y = self.w.terrain.top_at(h.x)
                self.stuck_hot_n = 0

    def do_attack(self, t):
        h = self.h
        if t < h.next_shot:
            return
        tgt = self.nearest_enemy(h.rng)
        if tgt is None:
            return
        h.next_shot = t + h.icd
        self.last_combat = t
        dmg = h.atk * rate_of(h.atk_type, tgt.armor) * self.w.rng.uniform(0.88, 1.12)
        apply_damage(tgt, dmg)
        if tgt.hp <= 0:
            tgt.alive = False

    def try_pickup(self, t, dt):
        if self.mode not in ("contestPickup", "retreat"):
            self.pickup = None
            return
        pk = self.find_pickup(t, retreating=self.mode == "retreat" and self.p.get("safe_retreat"))
        if pk is None:
            self.pickup = None
            return
        i, px, py = pk
        if self.mode == "contestPickup":
            self.pickup_seconds += dt
            if self.teammate_heading_to(i):
                self.pickup_overlap += dt
        d = math.hypot(px - self.h.x, py - self.h.y)
        # 拾取判定：原版补给点是带触发器的碰撞体，站在附近就能吃到。
        # 早先按"1.6 / 2.0"卡，实测 AI 走到位却永远差 0.3~0.8 格吃不到，
        # 于是 6 秒超时放弃，全场血包/蓝包都是 0。
        reached = d <= 2.4 and abs(py - self.h.y) <= 3.5
        if self.p.get("pickup_arc"):
            elapsed = t - self.pickup_jump_start
            height = max(0.0, 28 * elapsed - 45 * elapsed * elapsed)
            horizontal = abs(px - self.h.x)
            if height == 0 and horizontal <= 1.6 and 0.6 < py - self.h.y <= 3.25:
                self.pickup_jump_start = t
            reached = horizontal <= 0.499 and abs(py - self.h.y - height) <= 1
        if reached:
            p = self.w.pickups[i]
            p["alive"] = False
            # 修：吃掉后必须写回刷新计时，否则下一 tick 立刻复活，
            # 一局能"吃"上千次，指标彻底失真
            p["t_respawn"] = 30.0
            if p["kind"] == "health":
                fraction = 0.13 if self.p.get("pickup_arc") else 0.45
                self.h.hp = min(self.h.hp_max, self.h.hp + int(self.h.hp_max * fraction))
                self.stats["pack_hp"] += 1
            else:
                self.sp = min(SP_MAX, self.sp + (SP_MAX * 0.13 if self.p.get("pickup_arc") else 18))
                self.stats["pack_sp"] += 1
            self.pickup = None
            return
        if self.pickup != i:
            self.pickup = i
            self.pickup_start = t
            self.pickup_progress = t
            self.pickup_best = d
        elif self.p.get("stall_guard") and self.mode == "contestPickup" and t - self.pickup_progress >= 2:
            self.pickup_block[i] = t + self.p["pickup_block"]
            self.pickup = None
            self.pickup_stalls += 1
            self.stats["pickup_giveup"] += 1
        elif (t - self.pickup_start) > self.p["pickup_giveup"]:
            self.pickup_block[i] = t + self.p["pickup_block"]
            self.pickup = None
            self.stats["pickup_giveup"] += 1
        elif d < self.pickup_best - 0.5:
            self.pickup_best = d
            self.pickup_progress = t


# ---------------------------------------------------------------- 世界
class World(object):
    def __init__(self, rec, params, seed=0, duration=180.0):
        self.rng = random.Random(seed)
        self.terrain = Terrain(rec)
        self.width = self.terrain.w
        self.height = self.terrain.h
        self.params = params
        self.duration = duration
        self.t = 0.0
        self.dt = 0.1
        self.units = []
        self.buildings = []
        self.pickups = []
        self.heroes = []
        self.home_pos = {}
        self.paths = {"ant": [], "bee": []}
        self.factories = {"ant": [], "bee": []}
        self.spawn_timer = {"ant": 0.0, "bee": 0.0}
        self.soldier_idx = {"ant": 0, "bee": 0}
        # 推进深度（英雄到达的最远 x）：量 "AI 到底有没有在往前打"
        self.max_x = {"ant": 0.0, "bee": float(self.width)}
        self._load(rec)

    def _team_of(self, proto):
        if proto.startswith("Ant"):
            return "ant"
        if proto.startswith("Bee"):
            return "bee"
        return None

    def _load(self, rec):
        T = self.terrain
        # 兵线
        for pi, path in enumerate(rec["paths"]):
            pts = [(float(x), float(y)) for x, y in path["points"]]
            if not pts:
                continue
            # 用首点高度判断归属：蚁方基地在左
            team = "ant" if pts[0][0] < self.width * 0.5 else "bee"
            self.paths[team].append(pts)
        # 对象
        for o in rec["objects"]:
            p = o["p"]
            x, y = o["x"], o["y"]
            team = self._team_of(p)
            if p in ("AntBase", "BeeBase"):
                b = Unit(p, team, x, y, hp=o.get("hp") or UNITS[p][0], armor=2)
                b.kind = "base"
                b.rng = 0
                b.atk = 0
                self.buildings.append(b)
                self.home_pos[team] = (x, y)
            elif p in ("AntFactory", "BeeFactory"):
                b = Unit(p, team, x, y, hp=UNITS[p][0], armor=2)
                b.kind = "factory"
                b.rng = 0
                b.atk = 0
                self.buildings.append(b)
                self.factories[team].append(b)
            elif p == "Stronghold":
                owner = o.get("race")
                if owner not in ("ant", "bee"):
                    owner = None
                default_hp = 700 if rec["name"] == DEFAULT_MAP else UNITS[p][0]
                b = Unit(p, owner, x, y, hp=o.get("hp") or default_hp, armor=2)
                b.kind = "tower"
                self.buildings.append(b)
            elif p in ("healthBuff", "spBuff"):
                self.pickups.append({"x": x, "y": y, "alive": True,
                                     "kind": "health" if p == "healthBuff" else "sp",
                                     "refresh": 30.0, "t_respawn": 0.0})
        # 补默认家
        for team, x in (("ant", 10.0), ("bee", self.width - 10.0)):
            if team not in self.home_pos:
                self.home_pos[team] = (x, T.top_at(x))
        # 路径缺失时补一条横穿线
        for team, x0, x1 in (("ant", 6.0, self.width - 6.0), ("bee", self.width - 6.0, 6.0)):
            if not self.paths[team]:
                pts = []
                step = 12.0
                x = x0
                while (x0 < x1 and x <= x1) or (x0 > x1 and x >= x1):
                    pts.append((x, T.top_at(x) + 1.9))
                    x += step if x1 > x0 else -step
                self.paths[team].append(pts)
        if self.params.get("dual_lane"):
            if rec["name"] != DEFAULT_MAP or any(len(self.paths[team]) != 2 or
                    len(self.factories[team]) != 2 for team in self.paths):
                raise ValueError("Dual-lane experiment requires the Mecha map with two routes per team")
        # 英雄（双方各 3）
        for team, hero_proto in (("ant", "AntHero"), ("bee", "BeeHero")):
            hp = self.home_pos[team]
            for i in range(3):
                # 随机抖动：让每局的开场站位不同（否则同 seed 与不同 seed 结果完全一致）
                jx = self.rng.uniform(-1.8, 1.8)
                hx = hp[0] + (2.0 + i * 2.5) * (1 if team == "ant" else -1) + jx
                h = Unit(hero_proto, team, hx, T.top_at(hx))
                h.kind = "hero"
                self.units.append(h)
                ai = HeroAI(h, self, self.params, kind=KINDS[i])
                ai.next_skill = self.rng.uniform(0.0, 0.3)
                ai.next_lane_scan = self.rng.uniform(0.0, 0.6)
                ai.next_stuck_check = self.rng.uniform(0.0, 0.6)
                h.ai = ai
                self.heroes.append(ai)

    def nearest_own_building(self, team, x, y):
        """最近的己方建筑（基地/工厂/己方据点），撤退落点用。"""
        best = None
        bd = 1e9
        for b in self.buildings:
            if not b.alive or b.team != team:
                continue
            d = math.hypot(b.x - x, b.y - y)
            if d < bd:
                bd = d
                best = b
        return best

    def nearest_health_pickup(self, x, y, maxd=34.0):
        best = None
        bd = maxd
        for p in self.pickups:
            if not p["alive"] or p["kind"] != "health":
                continue
            d = math.hypot(p["x"] - x, p["y"] - y)
            if d < bd:
                bd = d
                best = (p["x"], p["y"])
        return best

    def nearest_enemy_building_to(self, u, r, my_team):
        best = None
        bd = r
        for b in self.buildings:
            if not b.alive or b.team == my_team or b.team is None:
                continue
            d = math.hypot(b.x - u.x, b.y - u.y)
            if d <= bd:
                bd = d
                best = b
        return best

    def team_advantage(self, team, lane=0):
        """兵线优势：我方推进到敌方半场的小兵数 − 敌方推进到我方半场的小兵数。

        b11 之前 AI 永远在中场拉锯（塔下三个指标全 0）：它只会跟"两军最接近处"，
        兵线一占优也不往前压。真人看到对面清不动兵就直接压塔。
        """
        mid = self.width * 0.5
        ant_lead = sum(1 for unit in self.units if unit.alive and unit.kind == "soldier"
                       and unit.lane == lane and unit.team == "ant" and unit.x > mid)
        bee_lead = sum(1 for unit in self.units if unit.alive and unit.kind == "soldier"
                       and unit.lane == lane and unit.team == "bee" and unit.x < mid)
        return ant_lead - bee_lead if team == "ant" else bee_lead - ant_lead

    def meet_point(self, team, lane=0):
        """两军小兵最接近处的坐标 —— 英雄应该在这里打，而不是各推各的。

        b7 的教训：6 个英雄各推一条线，双方几乎不碰面（死亡 0.02/局），
        对局变成两条平行线。真人在"兵线交汇点"打架，所以英雄的推进目标
        取"最接近的一对敌我小兵的中间点"。
        """
        enemy = "bee" if team == "ant" else "ant"
        mine = [u.x for u in self.units if u.alive and u.team == team and u.kind == "soldier" and u.lane == lane]
        theirs = [u.x for u in self.units if u.alive and u.team == enemy and u.kind == "soldier" and u.lane == lane]
        if not mine or not theirs:
            return None
        best = None
        bd = 1e9
        for x in mine:
            for y in theirs:
                d = abs(x - y)
                if d < bd:
                    bd = d
                    best = (x + y) * 0.5
        if best is None or bd > 40.0:
            return None
        return (best, self.walk_y(team, best, lane=lane))

    def front_point(self, team, lane=0):
        """己方兵线方向上的推进目标：线上最靠前的己方小兵，没有就用对方基地。"""
        pts = self.paths[team]
        best = None
        bestx = None
        for u in self.units:
            if not u.alive or u.team != team or u.kind != "soldier" or u.lane != lane:
                continue
            if bestx is None or (team == "ant" and u.x > bestx) or (team == "bee" and u.x < bestx):
                bestx = u.x
                best = u
        if best is not None:
            return (best.x, best.y)
        other = "bee" if team == "ant" else "ant"
        if other in self.home_pos:
            return self.home_pos[other]
        return pts[lane][-1]

    def walk_y(self, team, x, ref_y=None, lane=0):
        """可站立高度：沿**主路**插值。

        为什么锁定主路而不做逐帧选择：一张图的同阵营往往有多条路径
        （主路 + 斜向下的地下捷径），逐帧"选最接近当前高度"会每帧下移
        0.2~0.3 格。使用和小兵相同的首条路径，避免两队因起点微小高差走到不同层。
        """
        paths = self.paths[team]
        if not paths:
            return self.terrain.top_at(x)
        main = paths[lane]
        return self.interp_path(main, x)

    def climb_y(self, x, ref_y):
        """允许"爬上高台"的高度查询（只有去拿补给点时才用）。

        取该 x 处所有可站高度（地形顶面 + 各条路径的插值）里，
        不超过 ref_y+3 的最高点 —— 也就是"能跳上去的最上一层"。
        真人为了吃高台上的血包会一路跳着爬上去，这是仿真里补齐的同一件事。
        """
        cands = [self.terrain.top_at(x)]
        for team in ("ant", "bee"):
            for p in self.paths[team]:
                cands.append(self.interp_path(p, x))
        ok = [c for c in cands if c <= ref_y + 3.0]
        return max(ok) if ok else self.terrain.top_at(x)

    def interp_path(self, path, x):
        if not path:
            return self.terrain.top_at(x)
        for i in range(len(path) - 1):
            x0, y0 = path[i]
            x1, y1 = path[i + 1]
            lo, hi = (x0, x1) if x0 <= x1 else (x1, x0)
            if lo <= x <= hi:
                if abs(x1 - x0) < 1e-6:
                    return y0
                r = (x - x0) / (x1 - x0)
                return y0 + (y1 - y0) * r
        return min((path[0], path[-1]), key=lambda point: abs(point[0] - x))[1]

    def path_y_at(self, team, x, ref_y=None):
        """该队兵线在 x 处的可走高度（按路径点线性插值）。

        ref_y 为空时取最高的那条路径（主路）；给了 ref_y 就取高度最接近的，
        这样多路径地图（上下两层）不会串线。
        """
        cands = []
        for path in self.paths[team]:
            for i in range(len(path) - 1):
                x0, y0 = path[i]
                x1, y1 = path[i + 1]
                lo, hi = (x0, x1) if x0 <= x1 else (x1, x0)
                if lo - 0.5 <= x <= hi + 0.5:
                    if abs(x1 - x0) < 1e-6:
                        y = y0
                    else:
                        r = (x - x0) / (x1 - x0)
                        y = y0 + (y1 - y0) * r
                    cands.append(y)
                    break
        if cands:
            if ref_y is None:
                return max(cands)
            # 只接受"与当前高度几乎相同"的那条路径（1 格容差）。
            # 容差给大了会逐帧向低层路径漂移：沙漠小镇的 path1 是一条斜向下的
            # 地下捷径，英雄一开始在 y≈24，每帧选"更接近"的插值，几秒内就滑到
            # y=5.9 的地下通道并再也回不来（b5~b8 的 0 补给根因）。
            cand = min(cands, key=lambda y: abs(y - ref_y))
            if abs(cand - ref_y) <= 1.0:
                return cand
            return max(cands)
        # 段之间有空隙（路点 x 不连续 / 回头弯）→ 退化为最近的路径点
        near = None
        nd = 1e9
        for path in self.paths[team]:
            for px, py in path:
                if ref_y is not None:
                    d = abs(px - x) + abs(py - ref_y)
                else:
                    d = abs(px - x)
                if d < nd:
                    nd = d
                    near = py
        return near

    def spawn_soldiers(self, team, dt):
        self.spawn_timer[team] += dt
        if self.spawn_timer[team] < 2.2:
            return
        self.spawn_timer[team] = 0.0
        soldiers = sum(1 for u in self.units if u.alive and u.team == team and u.kind == "soldier")
        if soldiers >= 40:
            return
        roster = ANT_ROSTER if team == "ant" else BEE_ROSTER
        factories = self.factories[team]
        if not factories or not self.paths[team]:
            return
        if self.params.get("dual_lane"):
            lane = self.soldier_idx[team] % len(factories)
            self.soldier_idx[team] += 1
            fac = factories[lane]
            if not fac.alive:
                return
        else:
            lane = 0
            fac = next((factory for factory in factories if factory.alive), None)
            if fac is None:
                return
            self.soldier_idx[team] += 1
        # 随机出兵：兵种在三选一里抖动，间隔也带 ±20% 抖动（否则每局完全一样）
        proto = roster[self.rng.randrange(len(roster))]
        self.spawn_timer[team] = -self.rng.uniform(0.0, 1.2)
        s = Unit(proto, team, fac.x, self.walk_y(team, fac.x, lane=lane))
        s.lane = lane
        s.kind = "soldier"
        s.hp *= self.rng.uniform(0.95, 1.05)
        s.hp_max = s.hp
        self.units.append(s)

    def tick_soldiers(self, dt):
        for u in self.units:
            if not u.alive or u.kind != "soldier":
                continue
            # 找最近敌人
            best = None
            bd = u.rng + 2.0
            for o in self.units:
                if not o.alive or o.team == u.team:
                    continue
                d = math.hypot(o.x - u.x, o.y - u.y)
                if d <= bd:
                    bd = d
                    best = o
            if best is None:
                best = self.nearest_enemy_building_to(u, bd, u.team)
            if best is not None:
                if self.t >= u.next_shot:
                    u.next_shot = self.t + u.icd
                    apply_damage(best, u.atk * rate_of(u.atk_type, best.armor))
                    if best.hp <= 0:
                        best.alive = False
                continue
            # 沿路径推进
            pts = self.paths[u.team]
            if not pts:
                continue
            path = pts[u.lane]
            tgt = path[min(u.path_idx, len(path) - 1)]
            dx = tgt[0] - u.x
            if abs(dx) < 1.2:
                if u.path_idx < len(path) - 1:
                    u.path_idx += 1
                continue
            step = min(u.speed * dt, abs(dx))
            nx = u.x + (step if dx > 0 else -step)
            nt = self.walk_y(u.team, nx, u.y, u.lane)
            if nt - u.y > 3.0:
                continue
            u.x = nx
            u.y = nt

    def tick_buildings(self, dt):
        for b in self.buildings:
            if not b.alive:
                continue
            if b.team is None or b.kind not in ("tower", "base"):
                continue
            if b.atk <= 0:
                continue
            if self.t < b.next_shot:
                continue
            best = None
            bd = b.rng
            for u in self.units:
                if not u.alive or u.team == b.team:
                    continue
                if b.team is None and u.team is None:
                    continue
                d = math.hypot(u.x - b.x, u.y - b.y)
                if d <= bd:
                    bd = d
                    best = u
            if best is None:
                continue
            b.next_shot = self.t + b.icd
            dmg = (b.atk if b.kind == "tower" else 25) * rate_of(b.atk_type, best.armor)
            apply_damage(best, dmg)
            if best.hp <= 0:
                best.alive = False

    def tick_pickups(self, dt):
        for p in self.pickups:
            if not p["alive"]:
                p["t_respawn"] -= dt
                if p["t_respawn"] <= 0:
                    p["alive"] = True
                    p["t_respawn"] = 0.0

    def run(self):
        while self.t < self.duration:
            self.t += self.dt
            for team in ("ant", "bee"):
                self.spawn_soldiers(team, self.dt)
            for ai in self.heroes:
                ai.tick(self.t, self.dt)
            self.tick_soldiers(self.dt)
            self.tick_buildings(self.dt)
            self.tick_pickups(self.dt)
            self.units = [unit for unit in self.units if unit.alive or unit.kind == "hero"]
            for ai in self.heroes:
                if ai.h.team == "ant":
                    if ai.h.x > self.max_x["ant"]:
                        self.max_x["ant"] = ai.h.x
                else:
                    if ai.h.x < self.max_x["bee"]:
                        self.max_x["bee"] = ai.h.x
            for ai in self.heroes:
                u = ai.h
                if not u.alive:
                    if ai.dead_until is None:
                        ai.dead_until = self.t + ai.respawn_time
                        ai.stats["deaths"] += 1
                        # 记录死在敌塔附近 = 送塔
                        tb = self.nearest_enemy_building_to(u, self.params["tower_threat_range"], u.team)
                        if tb is not None:
                            ai.stats["tower_deaths"] += 1
                    elif self.t >= ai.dead_until:
                        hx, hy = self.home_pos[u.team]
                        u.lane = ai.p.get("respawn_lane", u.lane)
                        u.x, u.y = hx, self.terrain.top_at(hx)
                        u.hp = u.hp_max
                        u.alive = True
                        ai.sp = SP_MAX * 0.3
                        ai.dead_until = None
                        ai.next_skill = self.t
                        ai.last_pos = (u.x, u.y)
            # 结束判断
            for b in self.buildings:
                if b.kind == "base" and not b.alive:
                    self.duration = self.t
                    break
        return self.summary()

    def summary(self):
        n = len(self.heroes)
        dur = max(1.0, self.t)
        agg = dict(skills=0, gank=0, siege_hits=0, stuck=0, tower_flee=0,
                   gank_blocked=0, pack_hp=0, pack_sp=0, pickup_giveup=0,
                   deaths=0, tower_deaths=0, home_samples=0)
        modes = {}
        by_kind = {}
        travel = 0.0
        sp_sum = 0.0
        sp_ticks = 0
        for ai in self.heroes:
            for k in agg:
                if k in ai.stats:
                    agg[k] += ai.stats[k]
            for k, v in ai.stats["modes"].items():
                modes[k] = modes.get(k, 0) + v
            for k, v in ai.stats.get("by_kind", {}).items():
                by_kind[k] = by_kind.get(k, 0) + v
            travel += ai.travel
            sp_sum += ai.sp_sum
            sp_ticks += ai.sp_ticks
        total_mode = sum(modes.values()) or 1
        fallen = {building.team for building in self.buildings
                  if building.kind == "base" and not building.alive}
        return {
            "winner": ("timeout" if not fallen else "draw" if len(fallen) > 1
                       else "bee" if "ant" in fallen else "ant"),
            "siege_hits": agg["siege_hits"],
            "duration": round(dur, 1),
            "heroes": n,
            "skills": agg["skills"],
            "skill_rate": round(agg["skills"] / dur / max(1, n), 4),
            "pack_hp": agg["pack_hp"],
            "pack_sp": agg["pack_sp"],
            "stuck": agg["stuck"],
            "stuck_rate": round(agg["stuck"] / dur / max(1, n), 4),
            "tower_deaths": agg["tower_deaths"],
            "deaths": agg["deaths"],
            "tower_flee": agg["tower_flee"],
            "gank_blocked": agg["gank_blocked"],
            "pickup_giveup": agg["pickup_giveup"],
            "home_rate": round(agg["home_samples"] / total_mode, 4),
            # 活跃度：每秒走多少格（真人在同一兵线上一般 2~5 格/秒）
            "travel_rate": round(travel / dur / max(1, n), 3),
            # SP 利用率：平均每秒有多少 SP 在手上（0~40）
            "sp_avg": round(sp_sum / max(1, sp_ticks), 2),
            "skills_by_kind": by_kind,
            "push_ant": round(self.max_x["ant"] / max(1, self.width), 3),
            "push_bee": round(1.0 - self.max_x["bee"] / max(1, self.width), 3),
            "modes": {k: round(v / total_mode, 3) for k, v in
                      sorted(modes.items(), key=lambda kv: -kv[1])},
        }


DEFAULT_MAP = "沙漠小镇机甲版@Map_0"


def load_maps():
    with open(os.path.join(HERE, "map_pack.json"), "r", encoding="utf-8") as f:
        return json.load(f)


def run_one(map_name, params, seed=0, duration=180.0):
    maps = load_maps()
    matches = [item for item in maps if map_name in item["name"]]
    if len(matches) != 1:
        raise ValueError("Missing or ambiguous map: " + map_name)
    rec = matches[0]
    w = World(rec, params, seed=seed, duration=duration)
    s = w.run()
    s["map"] = rec["name"]
    s["seed"] = seed
    return s


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--map", default=DEFAULT_MAP)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--duration", type=float, default=180.0)
    ap.add_argument("--tune", default="{}", help='JSON 覆盖参数, 如 {"pickupHealthRate":0.6}')
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()

    params = dict(DEFAULT_PARAMS)
    try:
        raw = json.loads(a.tune)
    except Exception:
        raw = {}
    # 接受 C# 驼峰名
    alias = {
        "pickupHealthRate": "pickup_health_rate",
        "lowHealthRate": "low_health_rate",
        "lowSpRate": "low_sp_rate",
        "towerThreatRange": "tower_threat_range",
        "siegeDangerAllies": "siege_danger_allies",
        "siegeDamageRate": "siege_damage_rate",
        "stuckRetryLimit": "stuck_retry_limit",
        "skillCheckInterval": "skill_check_interval",
        "gankMaxDistance": "gank_max_dist",
        "gankTargetHealthRate": "gank_target_hp",
        "laneCrowdCount": "lane_crowd",
        "pickupSearchDistance": "pickup_search_dist",
        "homeRadius": "home_radius",
    }
    for k, v in raw.items():
        params[alias.get(k, k)] = v

    s = run_one(a.map, params, a.seed, a.duration)
    if a.json:
        print(json.dumps(s, ensure_ascii=False))
    else:
        print("地图:", s["map"], " seed:", s["seed"], " 时长:", s["duration"])
        print("技能释放: %d (%.3f 次/AI·秒)" % (s["skills"], s["skill_rate"]))
        print("血包/蓝包: %d / %d" % (s["pack_hp"], s["pack_sp"]))
        print("卡位自救: %d (%.3f 次/AI·秒)" % (s["stuck"], s["stuck_rate"]))
        print("死亡: %d  其中塔下: %d" % (s["deaths"], s["tower_deaths"]))
        print("塔下撤退: %d  gank塔下拦截: %d  放弃补给: %d" % (
            s["tower_flee"], s["gank_blocked"], s["pickup_giveup"]))
        print("贴家比例: %.3f" % s["home_rate"])
        print("模式:", s["modes"])


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
