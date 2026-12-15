# -*- coding: utf-8 -*-
"""gen_map_pack —— 把几张真实地图压成一个 JSON，供远程 Linux 上的 AI 仿真器直接读。

输出结构（每张图）：
{
  "name": "...", "width": 250, "height": 55,
  "ground": [[x0,y0,x1,y1], ...],      # 实心地形（格子整数，含两端）
  "board":  [[x0,y0,x1,y1], ...],      # 薄平台
  "paths":  [{"loop": false, "points": [[x,y], ...]}],   # 世界坐标
  "objects": [{"p": "Stronghold", "x": 30.0, "y": 30.0, "race": "none"}, ...]
}
对象只保留仿真需要的：基地 / 出生点 / 工厂 / 据点 / 补给 / 商店。
"""
from __future__ import annotations

import json
import os
import sys

import iw_mapio as M   # noqa: E402
from sim_hero import DEFAULT_MAP

SCENE = os.path.join(os.environ["IW_GAME_ROOT"], "Scene")
TARGETS = [
    "据点战",
    "沙漠小镇（近战模式）",
    "InsectersWAR.比赛专用图Hunter.iwm",
    "外星空间站1.1.iwm",
    "蜂族崛起1(单兵深入）.iwm",
    DEFAULT_MAP,
]
KEEP = {"AntBase", "BeeBase", "AntPlayerSpawn", "BeePlayerSpawn", "AntFactory", "BeeFactory",
        "Stronghold", "Shop", "healthBuff", "spBuff", "CheckPoint"}


def pick(o):
    p = o.get("prototype")
    if p not in KEEP:
        return None
    pos = o.get("position") or o.get("at") or [0, 0]
    d = {"p": p, "x": round(float(pos[0]), 3), "y": round(float(pos[1]), 3)}
    comp = o.get("component") or {}
    race = (comp.get("race") or {}).get("race")
    if race:
        d["race"] = race
    sh = comp.get("stronghold") or {}
    if sh:
        d["energy"] = sh.get("energy")
        d["zoneRadius"] = sh.get("zoneRadius")
        d["antSoldier"] = sh.get("antSoldier")
        d["beeSoldier"] = sh.get("beeSoldier")
    lf = comp.get("life") or {}
    if lf.get("life"):
        d["hp"] = lf.get("life")
    return d


def load_mecha():
    import struct
    import UnityPy
    assets = UnityPy.load(os.path.join(os.path.dirname(SCENE), "InsectersWar_Data", "sharedassets0.assets"))
    asset, = [obj for obj in assets.objects
              if obj.type.name == "TextAsset" and obj.read().m_Name == DEFAULT_MAP]
    raw = asset.get_raw_data()
    offset = (4 + struct.unpack_from("<I", raw)[0] + 3) & ~3
    size = struct.unpack_from("<I", raw, offset)[0]
    _, files = M.unpack_iwm(raw[offset + 4:offset + 4 + size])
    return {"map": M.load_json(files["map.map.iw"]), "tile": M.parse_tile(files["map.tile.iw"]),
            "path": M.parse_path(files["map.path.iw"])}


def main():
    out = []
    for name in TARGETS:
        path = os.path.join(SCENE, name)
        if name == DEFAULT_MAP:
            m = load_mecha()
        elif not os.path.exists(path):
            print("跳过（不存在）:", name)
            continue
        else:
            m = M.load_map(path)
        t = m["tile"]
        objs = [x for x in (pick(o) for o in (m["map"] or {}).get("objects", [])) if x]
        rec = {
            "name": name,
            "width": t["width"], "height": t["height"],
            "ground": t["ground"], "board": t["board"],
            "paths": m["path"]["paths"],
            "objects": objs,
        }
        out.append(rec)
        print("%-34s %4dx%-4d ground=%3d board=%3d paths=%d objs=%d" % (
            rec["name"][:34], rec["width"], rec["height"], len(rec["ground"]),
            len(rec["board"]), len(rec["paths"]), len(objs)))
    dst = os.path.join(os.path.dirname(os.path.abspath(__file__)), "map_pack.json")
    with open(dst, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    print("\n输出:", dst, os.path.getsize(dst), "bytes")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
