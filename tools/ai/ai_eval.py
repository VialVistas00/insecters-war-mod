#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ai_eval —— Insecters War AI 量化评测 / 迭代对比工具.

三个子命令：

    python ai_eval.py parse  <log> --tag baseline [--duration 100]
    python ai_eval.py run    --wait 100 --tag iter1
    python ai_eval.py compare baseline iter1 iter2
    python ai_eval.py report --tag baseline        # 打印已存报告

设计目标：把"人眼看日志"变成可重复、可对比的数字。
指标全部来自游戏内已有的 [IWVERIFY] / [AI] 日志，不需要改游戏代码。

流程（run）：
    1. build.py        编译 src/
    2. verify.py       校验公共面与原版一致（防止破坏地图序列化）
    3. 备份当前部署 DLL
    4. ai_test.py      杀进程 → 部署 → 开局 → 跑 --wait 秒
    5. 解析 output_log.txt → runs/<tag>.json + runs/<tag>.md
    6. 与上一个 tag 对比（若存在）
"""
from __future__ import annotations

import argparse
import collections
import datetime
import json
import os
import re
import shutil
import subprocess
import sys

sys.stdout.reconfigure(encoding="utf-8")

# ---------------------------------------------------------------- 路径配置
ROOT = os.environ.get("IW_GAME_ROOT", os.getcwd())
BUILD_DIR = os.path.join(ROOT, "iw-opensource")
SRC_DLL = os.path.join(BUILD_DIR, "build", "Assembly-CSharp.dll")
GAME_DLL = os.path.join(ROOT, "InsectersWar_Data", "Managed", "Assembly-CSharp.dll")
GAME_LOG = os.path.join(ROOT, "InsectersWar_Data", "output_log.txt")
AI_TEST = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ai_test.py")
HERE = os.path.dirname(os.path.abspath(__file__))
WORKSPACE = os.path.dirname(HERE)
RUNS_DIR = os.path.join(WORKSPACE, "runs")
BACKUP_DIR = os.path.join(WORKSPACE, "runs", "_dll_backup")

# ---------------------------------------------------------------- 指标正则
RE_TOTAL = re.compile(
    r"累计:\s*技能释放=(\d+)\s+进入追击=(\d+)\s+拆塔出手=(\d+)\s+脱困自救=(\d+)"
    r"(?:\s+塔下撤退=(\d+)\s+gank塔下拦截=(\d+))?")
RE_HOME = re.compile(r"离家距离:\s*([\d\s]*)\|\s*贴家\(<9\)=(\d+)/(\d+)")
RE_AIS = re.compile(r"HeroAI\s*数量:\s*(\d+)")
RE_MODE = re.compile(r"\[AI\]\s*state\s+mode=(\w+)")
RE_ACTION_BLOCK = re.compile(r"\[AI\]\s*action(\d)\s+blocked")
RE_PICKUP_GIVEUP = re.compile(r"\[AI\]\s*pickup\s+give\s+up")
RE_PICKUP = re.compile(r"\[AI\] pickup kind=(Health|SP) targeted=(True|False)")
RE_LANE = re.compile(r"\[AI\] lane (assigned|exit) team=(\w+) role=(\w+) (?:upper=|y=\S+ aligned=)(True|False)")
RE_HERO_DEATH = re.compile(r"^Hero Dead (\w+)\.(\w+)", re.MULTILINE)
RE_MATCH_TIME = re.compile(r"lastServerTimeInMilliSeconds:\d+, time:(\d+(?:\.\d+)?)")
RE_STUCK_SKILL = re.compile(r"\[AI\]\s*stuck\s+skill\s+released")
RE_SKILL_PROBE = re.compile(r"\[AI\]\s*skill\s+probe")
RE_SIEGE_NONE = re.compile(r"\[AI\]\s*siege\s+none")
RE_SIEGE_BLOCKED = re.compile(r"\[AI\]\s*siege\s+blocked")
RE_BEE_HIT = re.compile(r"\[Bee\]\s*HIT")
RE_AIRDROP = re.compile(r"\[AirDrop\]\s*blast")
RE_EXCEPTION = re.compile(r"Exception")
RE_SERIAL_MISMATCH = re.compile(r"different serialization layout")


def read_log(path: str) -> str:
    with open(path, "rb") as f:
        data = f.read()
    return data.decode("utf-8", errors="replace")


def _last_int(pattern: re.Pattern, text: str, group: int = 1, default: int = 0) -> int:
    found = pattern.findall(text)
    return int(found[-1][group - 1] if isinstance(found[-1], tuple) else found[-1]) if found else default


def lane_metrics(text: str) -> dict:
    deaths = collections.Counter()
    assignments = {}
    for line in text.splitlines():
        death = RE_HERO_DEATH.match(line)
        if death:
            deaths[death.groups()] += 1
            continue
        event = RE_LANE.search(line)
        if not event:
            continue
        action, team, role, flag = event.groups()
        key = (team, role, deaths[team, role])
        if action == "assigned":
            assignments[key] = None
        elif key in assignments:
            assignments[key] = flag == "True"
    if not assignments:
        return {}
    return {
        "opening_assigned": sum(key[2] == 0 for key in assignments),
        "opening_aligned": sum(key[2] == 0 and value is True for key, value in assignments.items()),
        "respawn_assigned": sum(key[2] > 0 for key in assignments),
        "respawn_aligned": sum(key[2] > 0 and value is True for key, value in assignments.items()),
        "lane_missed": sum(value is False for value in assignments.values()),
        "lane_unconfirmed": sum(value is None for value in assignments.values()),
    }


def parse_log(path: str, tag: str, duration: float | None = None, until: float | None = None) -> dict:
    """把一份 output_log.txt 解析成结构化指标字典."""
    text = read_log(path)
    if until is not None:
        if until <= 0 or text.count("Load Game:") != 1:
            raise ValueError("Expected one match and a positive cutoff")
        boundary = next((event for event in RE_MATCH_TIME.finditer(text)
                         if float(event.group(1)) >= until), None)
        if boundary is None:
            raise ValueError("Match has not reached the requested cutoff")
        text = text[:text.rfind("\n", 0, boundary.start()) + 1]
        duration = until
    awards = collections.Counter(RE_PICKUP.findall(text))
    stationary = re.findall(r"\[AI\] stationary .*?arrived=(True|False)", text)
    farm_vertical = re.findall(r"\[AI\] stationary [^\n]*?mode=farmLane [^\n]*?delta=\([^,]+, (-?[\d.]+)\)", text)
    backoffs = [float(value.replace(",", ".")) for value in
                re.findall(r"\[AI\] backoff progress=(-?\d+[.,]\d+)", text)]
    totals = RE_TOTAL.findall(text)
    if totals:
        # 正则有可选分组：旧日志只有 4 个数字，新日志有 6 个
        last_total = tuple(int(x) if x != "" else 0 for x in totals[-1])
        if len(last_total) == 4:
            last_total = last_total + (0, 0)
    else:
        last_total = (0, 0, 0, 0, 0, 0)

    homes = RE_HOME.findall(text)
    if homes:
        dists = [int(x) for x in homes[-1][0].split()]
        home_stuck = int(homes[-1][1])
        ai_from_home = int(homes[-1][2])
    else:
        dists, home_stuck, ai_from_home = [], 0, 0

    modes = collections.Counter(m.lower() for m in RE_MODE.findall(text))
    n_ai = max(map(int, RE_AIS.findall(text)), default=ai_from_home)
    exc = len(RE_EXCEPTION.findall(text))
    serial = len(RE_SERIAL_MISMATCH.findall(text))
    skill_casts, ganks, siege_hits, stuck, tower_flee, gank_blocked = last_total

    report = {
        "tag": tag,
        "source": os.path.abspath(path),
        "parsed_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "duration_s": duration,
        "ai_count": n_ai,
        "raw": {
            **lane_metrics(text),
            "hotspot_retries": text.count("[AI] stuck hotspot"),
            **({"stationary_arrived": stationary.count("True"),
                "stationary_unreached": stationary.count("False"),
                "farm_wrong_layer": sum(abs(float(value)) > 8 for value in farm_vertical),
                "lane_redirect_logs": text.count("[AI] lane redirect id=")} if stationary else {}),
            **({"backoff_samples": len(backoffs),
                "backoff_moved": sum(value >= 0.5 for value in backoffs)} if backoffs else {}),
            "skill_casts": skill_casts,
            "gank_entries": ganks,
            "siege_hits": siege_hits,
            "stuck_recoveries": stuck,
            "tower_flee": tower_flee,
            "gank_blocked_by_tower": gank_blocked,
            "home_stuck": home_stuck,
            "home_dists": dists,
            "action_blocked": len(RE_ACTION_BLOCK.findall(text)),
            "pickup_giveup": len(RE_PICKUP_GIVEUP.findall(text)),
            "targeted_health": awards["Health", "True"],
            "targeted_sp": awards["SP", "True"],
            "incidental": awards["Health", "False"] + awards["SP", "False"],
            "hero_deaths": len(RE_HERO_DEATH.findall(text)),
            "stuck_skill_released": len(RE_STUCK_SKILL.findall(text)),
            "skill_probe": len(RE_SKILL_PROBE.findall(text)),
            "siege_none": len(RE_SIEGE_NONE.findall(text)),
            "siege_blocked": len(RE_SIEGE_BLOCKED.findall(text)),
            "bee_hits": len(RE_BEE_HIT.findall(text)),
            "airdrop_blasts": len(RE_AIRDROP.findall(text)),
            "exceptions": exc,
            "serialization_mismatch": serial,
            "log_lines": text.count("\n"),
        },
        "modes": dict(modes),
        "modes_total": sum(modes.values()),
        "log_bytes": len(text.encode("utf-8", errors="replace")),
    }
    report["norm"] = normalize(report)
    return report


def normalize(r: dict) -> dict:
    """按 每 AI 每秒 归一化，消除样本量差异."""
    dur = r.get("duration_s") or 0
    n = r.get("ai_count") or 0
    denom = dur * n if dur > 0 and n > 0 else 0
    raw = r["raw"]
    out = {}
    if denom:
        for k in ("skill_casts", "gank_entries", "siege_hits", "stuck_recoveries",
                  "pickup_giveup", "stuck_skill_released", "tower_flee",
                  "gank_blocked_by_tower", "exceptions"):
            out[k] = round(raw.get(k, 0) / denom, 4)
    else:
        for k in ("skill_casts", "gank_entries", "siege_hits", "stuck_recoveries",
                  "pickup_giveup", "stuck_skill_released", "tower_flee",
                  "gank_blocked_by_tower", "exceptions"):
            out[k] = None
    sample_size = len(raw.get("home_dists", []))
    out["home_stuck_rate"] = round(raw["home_stuck"] / sample_size, 3) if sample_size else None
    modes_total = r.get("modes_total") or 0
    out["mode_share"] = {k: round(v / modes_total, 3) for k, v in r["modes"].items()} if modes_total else {}
    return out


def save_report(r: dict) -> str:
    os.makedirs(RUNS_DIR, exist_ok=True)
    jp = os.path.join(RUNS_DIR, r["tag"] + ".json")
    with open(jp, "w", encoding="utf-8") as f:
        json.dump(r, f, ensure_ascii=False, indent=2)
    mp = os.path.join(RUNS_DIR, r["tag"] + ".md")
    with open(mp, "w", encoding="utf-8") as f:
        f.write(render_report(r))
    return jp


def render_report(r: dict) -> str:
    raw = r["raw"]
    norm = r["norm"]
    lines = [
        "# AI 评测报告: %s" % r["tag"],
        "",
        "- 解析时间: %s" % r["parsed_at"],
        "- 日志: `%s`" % r["source"],
        "- 时长: %s s | AI 数量: %d | 日志行数: %d" % (
            r["duration_s"] if r["duration_s"] else "未知", r["ai_count"], raw["log_lines"]),
        "",
        "## 原始指标",
        "",
        "| 指标 | 值 |",
        "|---|---:|",
    ]
    labels = {
        "farm_wrong_layer": "清兵停步且目标高差超过8格", "lane_redirect_logs": "改选同层目标日志（限频）",
        "stationary_arrived": "停步且已到达", "stationary_unreached": "停步但未到达",
        "hotspot_retries": "反复卡点后退", "backoff_samples": "后退完成采样",
        "backoff_moved": "向己方移动至少半格",
        "opening_assigned": "开局分路指令", "opening_aligned": "开局到达目标层",
        "respawn_assigned": "复活分路指令", "respawn_aligned": "复活到达目标层",
        "lane_missed": "未到目标层就退出引导", "lane_unconfirmed": "无到达或退出记录",
        "targeted_health": "主动回血", "targeted_sp": "主动补能",
        "incidental": "路过拾取", "hero_deaths": "英雄死亡",
        "skill_casts": "技能释放", "gank_entries": "进入追击", "siege_hits": "拆塔出手",
        "stuck_recoveries": "脱困自救", "tower_flee": "塔下撤退",
        "gank_blocked_by_tower": "gank塔下拦截",
        "home_stuck": "贴家(<9)", "action_blocked": "技能被拉黑",
        "pickup_giveup": "补给点放弃", "stuck_skill_released": "技能动作卡死解锁",
        "skill_probe": "技能诊断探针", "siege_none": "无拆塔目标", "siege_blocked": "拆塔条件不满足",
        "bee_hits": "生化蜂命中", "airdrop_blasts": "轰炸爆炸", "exceptions": "异常(Exception)",
        "serialization_mismatch": "序列化布局不匹配", "log_lines": "日志行数",
    }
    for k, v in raw.items():
        if k == "home_dists":
            continue
        lines.append("| %s | %s |" % (labels.get(k, k), v))
    if raw.get("home_dists"):
        lines.append("| 离家距离 | %s |" % " ".join(str(x) for x in raw["home_dists"]))

    lines += ["", "## 归一化（每 AI 每秒）", "", "| 指标 | 值 |", "|---|---:|"]
    nlabels = {
        "skill_casts": "技能释放", "gank_entries": "进入追击", "siege_hits": "拆塔出手",
        "stuck_recoveries": "脱困自救", "tower_flee": "塔下撤退",
        "gank_blocked_by_tower": "gank塔下拦截",
        "pickup_giveup": "补给点放弃",
        "stuck_skill_released": "技能卡死解锁", "exceptions": "异常",
        "home_stuck_rate": "贴家比例",
    }
    for k, v in norm.items():
        if k == "mode_share":
            continue
        lines.append("| %s | %s |" % (nlabels.get(k, k), "-" if v is None else v))

    lines += ["", "## 模式分布（[AI] state 采样）", "", "| 模式 | 次数 | 占比 |", "|---|---:|---:|"]
    share = norm.get("mode_share", {})
    for m, c in sorted(r["modes"].items(), key=lambda kv: -kv[1]):
        lines.append("| %s | %d | %.1f%% |" % (m, c, share.get(m, 0) * 100))
    if not r["modes"]:
        lines.append("| (无采样) | 0 | - |")
    return "\n".join(lines) + "\n"


def load_report(tag: str) -> dict | None:
    p = os.path.join(RUNS_DIR, tag + ".json")
    if not os.path.exists(p):
        return None
    with open(p, "r", encoding="utf-8") as f:
        return json.load(f)


def compare(tags: list[str]) -> str:
    reports = [(t, load_report(t)) for t in tags]
    missing = [t for t, r in reports if r is None]
    if missing:
        print("[FAIL] 未找到报告: " + ", ".join(missing))
        return ""
    lines = ["# AI 迭代对比", "", "| 指标 | " + " | ".join(t for t, _ in reports) + " |",
             "|---|" + "---:|" * len(reports)]
    keys = [
        ("farm_wrong_layer", "跨层清兵停步"), ("lane_redirect_logs", "同层改选日志（限频）"),
        ("stationary_arrived", "停步且已到达"), ("stationary_unreached", "停步但未到达"),
        ("hotspot_retries", "反复卡点后退"), ("backoff_samples", "后退完成采样"),
        ("backoff_moved", "向己方移动至少半格"),
        ("opening_assigned", "开局分路指令"), ("opening_aligned", "开局到达目标层"),
        ("respawn_assigned", "复活分路指令"), ("respawn_aligned", "复活到达目标层"),
        ("lane_missed", "提前退出引导"), ("lane_unconfirmed", "无到达或退出记录"),
        ("targeted_health", "主动回血"), ("targeted_sp", "主动补能"),
        ("incidental", "路过拾取"), ("hero_deaths", "英雄死亡"),
        ("skill_casts", "技能释放"), ("gank_entries", "进入追击"),
        ("siege_hits", "拆塔出手"), ("stuck_recoveries", "脱困自救"),
        ("tower_flee", "塔下撤退"), ("gank_blocked_by_tower", "gank塔下拦截"),
        ("home_stuck", "贴家数"), ("exceptions", "异常"),
        ("serialization_mismatch", "序列化错误"), ("pickup_giveup", "补给点放弃"),
    ]
    for k, label in keys:
        if not any(k in r["raw"] for _, r in reports):
            continue
        vals = [str(r["raw"].get(k, "—")) for _, r in reports]
        lines.append("| %s | %s |" % (label, " | ".join(vals)))
    lines += ["", "| 归一化指标 | " + " | ".join(t for t, _ in reports) + " |",
              "|---|" + "---:|" * len(reports)]
    for k, label in [("skill_casts", "技能/秒/AI"), ("stuck_recoveries", "脱困/秒/AI"),
                     ("gank_entries", "追击/秒/AI"), ("exceptions", "异常/秒/AI")]:
        vals = []
        for _, r in reports:
            v = r["norm"].get(k)
            vals.append("-" if v is None else str(v))
        lines.append("| %s | %s |" % (label, " | ".join(vals)))
    lines += ["", "## 模式占比", "", "| 模式 | " + " | ".join(t for t, _ in reports) + " |",
              "|---|" + "---:|" * len(reports)]
    all_modes = sorted({m for _, r in reports for m in r.get("modes", {})})
    for m in all_modes:
        vals = ["%.1f%%" % (r["norm"]["mode_share"].get(m, 0) * 100) for _, r in reports]
        lines.append("| %s | %s |" % (m, " | ".join(vals)))
    return "\n".join(lines) + "\n"


def run_match(wait: int, tag: str, skip_build: bool, skip_deploy: bool) -> int:
    if not skip_build:
        print("== [1/5] 编译 ==")
        r = subprocess.run([sys.executable, "build.py"], cwd=BUILD_DIR)
        if r.returncode:
            print("[FAIL] 编译失败")
            return 1
        print("== [2/5] 公共面校验 ==")
        r = subprocess.run([sys.executable, "verify.py"], cwd=BUILD_DIR)
        if r.returncode:
            print("[FAIL] 公共面校验失败，禁止部署")
            return 1
    else:
        print("== [1-2/5] 跳过编译/校验 ==")

    if not skip_deploy:
        os.makedirs(BACKUP_DIR, exist_ok=True)
        if os.path.exists(GAME_DLL):
            bak = os.path.join(BACKUP_DIR,
                               "Assembly-CSharp.pre-%s-%s.dll" % (
                                   tag, datetime.datetime.now().strftime("%H%M%S")))
            shutil.copy2(GAME_DLL, bak)
            print("== [3/5] 备份已部署 DLL -> %s ==" % os.path.basename(bak))
    else:
        print("== [3/5] 跳过备份 ==")

    print("== [4/5] 开局跑 %d 秒 ==" % wait)
    r = subprocess.run([sys.executable, AI_TEST, str(wait), tag])
    if r.returncode:
        print("[FAIL] ai_test.py 退出码 %d" % r.returncode)
        return 1

    print("== [5/5] 解析日志 ==")
    if not os.path.exists(GAME_LOG):
        print("[FAIL] 没有生成日志: %s" % GAME_LOG)
        return 1
    snap = os.path.join(RUNS_DIR, tag + ".log")
    os.makedirs(RUNS_DIR, exist_ok=True)
    shutil.copy2(GAME_LOG, snap)
    rep = parse_log(GAME_LOG, tag, duration=wait)
    rep["source_snapshot"] = os.path.abspath(snap)
    save_report(rep)
    print("[OK] 报告: runs/%s.json / runs/%s.md" % (tag, tag))
    print(render_report(rep))
    return 0


def cmd_parse(a) -> int:
    rep = parse_log(a.log, a.tag, duration=a.duration, until=a.until)
    path = save_report(rep)
    print("[OK] 已保存 %s" % path)
    print(render_report(rep))
    return 0


def cmd_compare(a) -> int:
    out = compare(a.tags)
    if not out:
        return 1
    print(out)
    p = os.path.join(RUNS_DIR, "compare-" + "-".join(a.tags) + ".md")
    with open(p, "w", encoding="utf-8") as f:
        f.write(out)
    print("[OK] 已保存 %s" % p)
    return 0


def cmd_report(a) -> int:
    r = load_report(a.tag)
    if not r:
        print("[FAIL] 未找到报告: %s" % a.tag)
        return 1
    print(render_report(r))
    return 0


def cmd_list(a) -> int:
    if not os.path.isdir(RUNS_DIR):
        print("(空) 还没有任何评测记录")
        return 0
    for name in sorted(os.listdir(RUNS_DIR)):
        if name.endswith(".json"):
            r = load_report(name[:-5])
            print("%-20s %s  skills=%s stuck=%s exc=%s" % (
                name[:-5], r.get("parsed_at", "?"),
                r["raw"].get("skill_casts"), r["raw"].get("stuck_recoveries"),
                r["raw"].get("exceptions")))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Insecters War AI 评测工具")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("parse", help="解析已有 output_log.txt")
    p.add_argument("log")
    p.add_argument("--tag", required=True)
    p.add_argument("--duration", type=float, default=None)
    p.add_argument("--until", type=float, help="按单局游戏时钟截取前 N 秒")
    p.set_defaults(func=cmd_parse)

    p = sub.add_parser("run", help="编译+部署+开局+评测完整流程")
    p.add_argument("--wait", type=int, default=100)
    p.add_argument("--tag", required=True)
    p.add_argument("--skip-build", action="store_true")
    p.add_argument("--skip-deploy", action="store_true")
    p.set_defaults(func=lambda a: run_match(a.wait, a.tag, a.skip_build, a.skip_deploy))

    p = sub.add_parser("compare", help="对比多轮报告")
    p.add_argument("tags", nargs="+")
    p.set_defaults(func=cmd_compare)

    p = sub.add_parser("report", help="打印已存报告")
    p.add_argument("tag")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("list", help="列出所有评测记录")
    p.set_defaults(func=cmd_list)

    a = ap.parse_args()
    if not hasattr(a, "func"):
        ap.print_help()
        return 0
    return a.func(a)


if __name__ == "__main__":
    sys.exit(main())
