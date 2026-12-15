# -*- coding: utf-8 -*-
"""iw_mapio —— 《微观战争 / Insecters War》地图读写的**单一可信实现**。

来源与合并策略（三个历史目录各有一份，互不一致）：
  * 地图编辑器/_work/iwread.py        → .iwm 解包、tile 解析、path Q12 解析（**格式正确**）
  * 地图编辑器/iw-map-generator/       → references/format.md 的权威规格 + pack/unpack/validate/preview
  * godot移植/tools/export_map.py     → 只借它的 JSON 导出思路；它的 path 解析与真实格式**不符**（见 NOTE-1）

本模块只依赖标准库，CLI：
    python iw_mapio.py info     <地图目录|.iwm>
    python iw_mapio.py dump     <地图目录|.iwm> -o out.json
    python iw_mapio.py validate <地图目录|.iwm>
    python iw_mapio.py pack     <地图目录> -o out.iwm
    python iw_mapio.py unpack   <x.iwm> -o outdir

规格备忘（以 format.md 为准）：
  map.map.iw  JSON {"objects":[{prototype,id,position,component,attachment,...}]}
  map.tile.iw 文本 4 行：版本 / "w,h,show" / ground 四元组 / board 四元组（坐标为格子整数，含两端）
  map.path.iw 二进制：byte ver=1, int32 pathCount,
              每路径 { int32 pointCount, byte loop, pointCount*(int32 x,int32 y) }，x/y = 世界坐标*4096
  map.obc.iw  JSON 原型参数覆盖（可选）
  *.iwm       容器：int32 ver=1, int16 fileCount,
              fileCount*( int32 size, int16 nameLen, name utf8 ), 之后按**文件名升序**连续 payload
"""
from __future__ import annotations

import io
import json
import os
import struct
import sys
import zipfile

Q = 4096.0  # ifloat Q12 定点缩放

TILE_MAGIC_KEYS = ("map.map.iw", "map.tile.iw", "map.path.iw", "map.obc.iw")


# ---------------------------------------------------------------- .iwm 容器
def unpack_iwm(raw: bytes):
    """返回 (version, {name: bytes})。表在头、数据在表后，按文件名升序。"""
    if len(raw) < 6:
        raise ValueError("iwm too short")
    ver, count = struct.unpack_from("<ih", raw, 0)
    pos = 6
    table = []
    for _ in range(count):
        size, nlen = struct.unpack_from("<ih", raw, pos)
        pos += 6
        name = raw[pos:pos + nlen].decode("utf-8")
        pos += nlen
        table.append((name, size))
    files = {}
    for name, size in table:
        files[name] = raw[pos:pos + size]
        pos += size
    if pos != len(raw):
        raise ValueError("iwm trailer mismatch: consumed %d / %d" % (pos, len(raw)))
    return ver, files


def pack_iwm(files: dict, version: int = 1) -> bytes:
    """按 ResourcePacker.Pack 的规则打包（文件名 string.CompareTo 升序 = ASCII 字典序）。"""
    names = sorted(files.keys())
    head = struct.pack("<ih", version, len(names))
    body = b""
    for n in names:
        payload = files[n]
        nb = n.encode("utf-8")
        head += struct.pack("<ih", len(payload), len(nb)) + nb
        body += payload
    return head + body


# ---------------------------------------------------------------- 子文件解析
def _dec_text(raw: bytes) -> str:
    return raw.decode("utf-8-sig", "ignore")


def load_json(raw: bytes):
    txt = _dec_text(raw).strip()
    if not txt:
        return None
    return json.loads(txt)


def parse_tile(raw: bytes) -> dict:
    lines = _dec_text(raw).replace("\r\n", "\n").split("\n")
    out = {"version": 0, "width": 0, "height": 0, "show": 0, "ground": [], "board": [], "lines": len(lines)}
    if lines and lines[0].strip():
        try:
            out["version"] = int(lines[0].strip().split(",")[0])
        except ValueError:
            pass
    if len(lines) >= 2 and "," in lines[1]:
        p = [x for x in lines[1].split(",") if x.strip() != ""]
        if len(p) >= 2:
            out["width"], out["height"] = int(p[0]), int(p[1])
            out["show"] = int(p[2]) if len(p) > 2 else 0

    def quads(line: str):
        if not line.strip():
            return []
        v = [int(x) for x in line.split(",") if x.strip() != ""]
        return [v[i:i + 4] for i in range(0, len(v) - 3, 4)]

    if len(lines) >= 3:
        out["ground"] = quads(lines[2])
    if len(lines) >= 4:
        out["board"] = quads(lines[3])
    return out


def dump_tile(t: dict) -> bytes:
    def q(arr):
        return ",".join(str(int(v)) for r in arr for v in r)
    txt = "%d\n%d,%d,%d\n%s\n%s\n" % (
        int(t.get("version", 1)), int(t["width"]), int(t["height"]), int(t.get("show", 0)),
        q(t.get("ground", [])), q(t.get("board", [])),
    )
    return txt.encode("utf-8")


def parse_path(raw: bytes) -> dict:
    """按 format.md 的定点格式解析（godot 版 export_map.py 用的是错的 int16 版本，勿用）。"""
    if not raw:
        return {"version": 0, "paths": [], "consumed": 0}
    ver = raw[0]
    n = struct.unpack_from("<i", raw, 1)[0]
    pos = 5
    paths = []
    for _ in range(n):
        cnt = struct.unpack_from("<i", raw, pos)[0]
        loop = raw[pos + 4]
        pos += 5
        pts = []
        for _ in range(cnt):
            x, y = struct.unpack_from("<ii", raw, pos)
            pos += 8
            pts.append([x / Q, y / Q])
        paths.append({"loop": bool(loop), "points": pts, "count": cnt})
    return {"version": ver, "paths": paths, "consumed": pos}


def dump_path(p: dict) -> bytes:
    paths = p.get("paths", [])
    out = bytearray()
    out.append(int(p.get("version", 1)))
    out += struct.pack("<i", len(paths))
    for path in paths:
        pts = path.get("points", [])
        out += struct.pack("<i", len(pts))
        out.append(1 if path.get("loop") else 0)
        for x, y in pts:
            out += struct.pack("<ii", int(round(x * Q)), int(round(y * Q)))
    return bytes(out)


# ---------------------------------------------------------------- 统一入口
def read_map_files(path: str):
    """path = 地图文件夹 或 .iwm 文件（也容忍 zip 形式的包）。返回 (files, kind, source)。"""
    if os.path.isdir(path):
        files = {}
        for name in TILE_MAGIC_KEYS:
            p = os.path.join(path, name)
            if os.path.exists(p):
                files[name] = open(p, "rb").read()
        for name in os.listdir(path):
            if name.lower().endswith(".png"):
                files[name] = None  # 只登记，不读大图
        real = {k: v for k, v in files.items() if v is not None}
        return real, "folder", os.path.basename(os.path.normpath(path))

    raw = open(path, "rb").read()
    if raw[:2] == b"PK":
        z = zipfile.ZipFile(io.BytesIO(raw))
        return {n: z.read(n) for n in z.namelist()}, "zip", os.path.basename(path)
    ver, files = unpack_iwm(raw)
    return files, "iwm", os.path.basename(path)


def load_map(path: str) -> dict:
    files, kind, src = read_map_files(path)
    m = {"source": src, "kind": kind, "files": sorted(files)}
    m["map"] = load_json(files["map.map.iw"]) if "map.map.iw" in files else None
    m["obc"] = load_json(files["map.obc.iw"]) if "map.obc.iw" in files else None
    m["tile"] = parse_tile(files["map.tile.iw"]) if "map.tile.iw" in files else None
    m["path"] = parse_path(files.get("map.path.iw", b""))
    m["png"] = sorted(n for n in files if n.lower().endswith(".png"))
    return m


def validate(m: dict) -> tuple:
    err, warn = [], []

    def E(s):
        err.append(s)

    def W(s):
        warn.append(s)

    if not m.get("map") or "objects" not in (m["map"] or {}):
        E("缺少 map.map.iw 或其中没有 objects")
        return err, warn
    objs = m["map"]["objects"]
    t = m.get("tile")
    if not t:
        E("缺少 map.tile.iw（没有它无法建立碰撞）")
        return err, warn
    W_ = t["width"] or 0
    H = t["height"] or 0
    if W_ <= 0 or H <= 0:
        E("map.tile.iw 第 2 行尺寸非法")
    for q in t["ground"] + t["board"]:
        if len(q) != 4:
            E("地形四元组不完整: %r" % (q,))
            continue
        if q[2] < q[0] or q[3] < q[1]:
            E("地形矩形反向: %r" % (q,))
        if q[0] < 0 or q[1] < 0:
            E("地形矩形越界: %r" % (q,))

    protos = {}
    for i, o in enumerate(objs):
        p = o.get("prototype")
        if not p:
            E("object[%d] 缺 prototype" % i)
            continue
        protos[p] = protos.get(p, 0) + 1
        oid = o.get("id", o.get("ID"))
        if oid is not None and oid != i:
            W("object[%d] id=%s 与下标不一致（旧图允许，生成器建议一致）" % (i, oid))
        pos = o.get("position") or o.get("at")
        # Scenery 是背景/前景贴图，故意摆在地图外，不做范围检查（否则噪声刷屏）
        if p != "Scenery" and pos and (pos[0] < 0 or pos[0] > W_ or pos[1] < 0 or pos[1] > H):
            W("%s position=%s 超出一格宽高范围" % (p, pos))
        comp = o.get("component") or {}
        if p in ("AntFactory", "BeeFactory"):
            pt = ((comp.get("path") or {}).get("point"))
            if not pt:
                # 原版有 10 张社区图就是空绑定点（靠预置单位 / 其他出兵组件），故只报 WARN
                W("object[%d] %s 的 path.point 为空，不会沿路径出兵" % (i, p))
            else:
                try:
                    pi, pj = [int(x) for x in str(pt).split(",")]
                    if pi >= len(m["path"]["paths"]):
                        E("object[%d] 工厂引用路径 %d 越界（共 %d 条）" % (i, pi, len(m["path"]["paths"])))
                    elif pj >= m["path"]["paths"][pi]["count"]:
                        E("object[%d] 工厂引用路径点 %d 越界" % (i, pj))
                except ValueError:
                    E("object[%d] path.point=%r 不是 \"路径,点\"" % (i, pt))
        if p == "Stronghold":
            zr = (comp.get("stronghold") or {}).get("zoneRadius")
            if zr is not None and not (5 <= zr <= 30):
                W("object[%d] Stronghold zoneRadius=%s 超出 5~30" % (i, zr))

    for need in ("AntPlayerSpawn", "BeePlayerSpawn"):
        if protos.get(need, 0) == 0:
            W("缺少 %s（单人局可能无法出生）" % need)
    area = max(1, W_ * H)
    solid = 0
    for x0, y0, x1, y1 in t["ground"]:
        solid += max(0, x1 - x0 + 1) * max(0, y1 - y0 + 1)
    cov = solid / float(area)
    if cov > 0.75:
        W("ground 覆盖率 %.1f%%（>75%% 大概率把地图铺成一堵墙）" % (cov * 100))
    if m.get("map") and "objects" in m["map"] and len(objs) == 0:
        E("objects 为空")
    return err, warn


def summary(m: dict) -> str:
    t = m.get("tile") or {}
    objs = (m.get("map") or {}).get("objects", [])
    protos = {}
    for o in objs:
        protos[o.get("prototype")] = protos.get(o.get("prototype"), 0) + 1
    paths = m["path"]["paths"]
    lines = [
        "地图: %s  (%s)" % (m["source"], m["kind"]),
        "包内文件: %s" % ", ".join(m["files"]),
        "尺寸: %sx%s  show=%s  ground=%d  board=%d" % (
            t.get("width"), t.get("height"), t.get("show"), len(t.get("ground", [])), len(t.get("board", []))),
        "对象: %d  原型种类: %d" % (len(objs), len(protos)),
        "路径: %d 条  点: %d  loop: %s" % (
            len(paths), sum(p["count"] for p in paths), [p["loop"] for p in paths]),
        "原型分布: " + " ".join("%s=%d" % (k, v) for k, v in sorted(protos.items(), key=lambda kv: -kv[1])[:12]),
    ]
    if paths:
        p0 = paths[0]["points"]
        lines.append("首条路径点(y=贴地高度应≈顶格+1.9): %s" % (["%.1f,%.1f" % (x, y) for x, y in p0[:6]]))
    return "\n".join(lines)


# ---------------------------------------------------------------- CLI
def _cmd_info(a):
    print(summary(load_map(a.path)))


def _cmd_dump(a):
    m = load_map(a.path)
    data = {
        "source": m["source"], "kind": m["kind"],
        "objects": (m["map"] or {}).get("objects", []),
        "prototypes": (m["obc"] or {}).get("objects", []),
        "tile": m["tile"], "path": m["path"], "png": m["png"],
    }
    out = a.out or (os.path.splitext(m["source"])[0] + ".dump.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    print("已写出", out, "objects=%d tile_pairs=%d paths=%d" % (
        len(data["objects"]), len(m["tile"]["ground"]) if m["tile"] else 0, len(m["path"]["paths"])))


def _cmd_validate(a):
    m = load_map(a.path)
    err, warn = validate(m)
    for e in err:
        print("ERROR  ", e)
    for w in warn:
        print("WARN   ", w)
    print("\n%s: %d ERROR / %d WARN" % (m["source"], len(err), len(warn)))
    return 1 if err else 0


def _cmd_pack(a):
    m = load_map(a.path)
    files = {}
    for name in TILE_MAGIC_KEYS:
        p = os.path.join(a.path, name)
        if os.path.exists(p):
            files[name] = open(p, "rb").read()
    out = a.out or (os.path.basename(os.path.normpath(a.path)) + ".iwm")
    raw = pack_iwm(files)
    with open(out, "wb") as f:
        f.write(raw)
    # 回读自检
    ver, back = unpack_iwm(open(out, "rb").read())
    ok = all(back[k] == files[k] for k in files)
    print("打包 %s -> %s  files=%d  size=%d  roundtrip=%s" % (
        m["source"], out, len(files), len(raw), "OK" if ok else "MISMATCH"))
    return 0 if ok else 1


def _cmd_unpack(a):
    files, kind, src = read_map_files(a.path)
    out = a.out or os.path.splitext(src)[0]
    os.makedirs(out, exist_ok=True)
    for name, payload in files.items():
        with open(os.path.join(out, name), "wb") as f:
            f.write(payload)
    print("解包 %s(%s) -> %s  files=%d" % (src, kind, out, len(files)))


def main(argv=None):
    import argparse
    p = argparse.ArgumentParser(description="Insecters War map I/O (canonical)")
    sp = p.add_subparsers(dest="cmd", required=True)
    for name, fn in (("info", _cmd_info), ("dump", _cmd_dump), ("validate", _cmd_validate),
                     ("pack", _cmd_pack), ("unpack", _cmd_unpack)):
        q = sp.add_parser(name)
        q.add_argument("path")
        q.add_argument("-o", "--out", default=None)
        q.set_defaults(func=fn)
    a = p.parse_args(argv)
    return a.func(a) or 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
