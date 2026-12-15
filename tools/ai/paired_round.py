import argparse
import json
from multiprocessing import Pool
from statistics import mean

import sim_hero as sim

LANES = {
    "engine_lower": ("engine",),
    "command_lower": ("command",),
    "front_lower": ("battlefront",),
    "all_upper": (),
    "front_upper": ("command", "engine"),
    "opening_split": ("command", "engine"),
}


def play(task):
    arena, seed, side, strategy, duration, calibrated, respawn_level = task
    record, = [item for item in sim.load_maps() if arena in item["name"]]
    params = dict(sim.DEFAULT_PARAMS, respawn_level=respawn_level)
    if strategy == "safe_retreat":
        params.update(model_retreat_pickup=True, low_health_rate=0.5, pickup_max_vert=2.0)
    if strategy == "short_jump":
        params.update(model_retreat_pickup=True, safe_retreat=True, low_health_rate=0.5,
                      pickup_max_vert=2.0, pickup_arc=True)
    if strategy in ("share_pickups", "stall_guard", "cooperate", "local_sp", "shared_local", "nearby"):
        params.update(model_retreat_pickup=True, safe_retreat=True, low_health_rate=0.5,
                      pickup_max_vert=2.0, pickup_arc=True, short_jump=True, precise_pickup=True)
    if strategy in LANES:
        params.update(dual_lane=True, model_retreat_pickup=True, safe_retreat=True,
                      low_health_rate=0.5, pickup_max_vert=2.0, pickup_arc=True,
                      short_jump=True, precise_pickup=True, sp_detour=12, share_pickups=True)
    if calibrated:
        params.update(soldier_cover=True, retreat_recover=0.7, retreat_max_time=7,
                      siege_min_allies=2, siege_min_hp=0.6, siege_danger_allies=2,
                      tower_threat_range=11)
    world = sim.World(record, params, seed, duration)
    assert sim.DEFAULT_PARAMS["lane_crowd"] == 3
    for hero in world.heroes:
        if strategy in LANES:
            assignment = LANES[strategy] if hero.h.team == side else LANES["engine_lower"]
            hero.h.lane = int(hero.kind in assignment)
            if strategy == "opening_split" and hero.h.team == side:
                hero.p = dict(hero.p, respawn_lane=int(hero.kind in LANES["engine_lower"]))
            continue
        if hero.h.team == side:
            hero.p = dict(hero.p, **{strategy: 2 if strategy == "lane_crowd" else True})
            if strategy == "cooperate":
                hero.p.update(share_pickups=True, stall_guard=True)
            if strategy in ("local_sp", "shared_local"):
                hero.p.update(sp_detour=12, share_pickups=strategy == "shared_local")
            if strategy == "nearby":
                hero.p.update(sp_detour=12, share_pickups=True, claim_bypass=3)
    result = world.run()
    row = dict(arena=arena, seed=seed, candidate=side, winner=result["winner"],
               strategy=strategy, calibrated=calibrated, duration=result["duration"],
               respawn_level=respawn_level)
    for team in ("ant", "bee"):
        members = [hero for hero in world.heroes if hero.h.team == team]
        assert len(members) == 3
        stats = {key: sum(hero.stats[key] for hero in members)
                 for key in ("deaths", "siege_hits", "stuck", "pickup_giveup", "pack_hp", "pack_sp", "skills")}
        stats["push"] = result["push_" + team]
        stats["lower_post_damage"] = sum(
            building.hp_max - max(0, building.hp) for building in world.buildings
            if building.kind == "tower" and building.team and building.team != team and building.y < 10)
        for field in ("pickup_seconds", "pickup_overlap", "pickup_stalls"):
            stats[field] = round(sum(getattr(hero, field) for hero in members), 2)
        stats["building_damage"] = sum(
            building.hp_max - max(0, building.hp) for building in world.buildings
            if building.team and building.team != team)
        stats["posts_destroyed"] = sum(
            1 for building in world.buildings if building.kind == "tower"
            and building.team and building.team != team and not building.alive)
        stats["base_damage"] = sum(
            building.hp_max - max(0, building.hp) for building in world.buildings
            if building.kind == "base" and building.team != team)
        row["new" if team == side else "old"] = stats
    return row


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--strategy", choices=["group_push", "hold_formation", "lane_crowd", "targeted_pickup", "safe_retreat", "short_jump", "share_pickups", "stall_guard", "cooperate", "local_sp", "shared_local", "nearby", *LANES], default="local_sp")
    parser.add_argument("--seed", type=int, default=16100)
    parser.add_argument("--duration", type=int, default=360)
    parser.add_argument("--map", action="append")
    parser.add_argument("--calibrated", action="store_true")
    parser.add_argument("--respawn-level", type=int, choices=range(1, 26), default=6,
                        help="固定复活计时等级，其他属性不变，默认 6 以复现历史实验")
    args = parser.parse_args()
    for arena in args.map or [sim.DEFAULT_MAP]:
        tasks = [(arena, seed, team, args.strategy, args.duration, args.calibrated, args.respawn_level)
                 for seed in range(args.seed, args.seed + 32)
                 for team in ("ant", "bee")]
        with Pool(32) as pool:
            rows = pool.map(play, tasks)
        for row in rows:
            print(json.dumps(row))
        for key in rows[0]["old"]:
            values = [mean(row[group][key] for row in rows) for group in ("old", "new")]
            delta = [row["new"][key] - row["old"][key] for row in rows]
            paired = [mean(delta[index:index+2]) for index in range(0, len(rows), 2)]
            print(json.dumps(dict(summary=arena, metric=key, means=values,
                                  positive=sum(value > 0 for value in paired),
                                  negative=sum(value < 0 for value in paired))))
