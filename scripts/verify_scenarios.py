#!/usr/bin/env python3
"""完工核验脚本：跑默认样例、快出口场景、坏帧占槽/挤好帧场景，打印实测数据并断言。

用法（系统 Python 3 即可，仅用标准库）：
    python3 scripts/verify_scenarios.py
退出码 0 表示全部断言通过。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import simcore as s  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" —— {detail}" if detail else ""))


def ms(v):
    return "—" if v is None else f"{v:g} ms"


def print_mode_report(title: str, result: dict) -> dict:
    print(f"\n{'=' * 92}\n{title}\n{'=' * 92}")
    for mode_key, mode_name in (("cut", "边收边发（直通）"), ("saf", "收齐再发（存储转发）")):
        r = result["results"][mode_key]
        sm = r["summary"]
        print(f"\n● {mode_name}")
        print(f"  好帧送达 {sm['delivered_good']} | 坏帧上线后接收端丢弃 "
              f"{sm['bad_after_tx_receiver_drop']}（{sm['bad_after_tx_ids']}）"
              f" | 坏帧未开传即丢 {sm['bad_pre_tx_dropped']}（{sm['bad_pre_ids']}）")
        print(f"  槽满丢新 {sm['dropped_full_new']}（{sm['full_new_ids']}）"
              f" | 抢占丢旧 {sm['evicted_old']}（被抢 {sm['evicted_ids']}）"
              f" | 好帧被挤掉 {sm['good_squeezed']}（{sm['good_squeezed_ids']}）")
        print(f"  坏帧出口累计占线 {ms(sm['bad_egress_occupy_ms'])}，"
              f"单帧最长 {ms(sm['bad_egress_max_ms'])}；出口累计忙时 {ms(sm['egress_busy_ms'])}；"
              f"峰值槽位 {sm['peak_slots']}/{sm['slots']}")
        print(f"  好帧首字节→开传平均延迟 {ms(sm['avg_start_delay_ms'])}")
        print("  逐帧：")
        for f in r["frames"]:
            crc = "坏" if not f["crc_ok"] else "好"
            print(f"    {f['fid']:>3} [{f['port']}·{crc}] 到达 {ms(f['t0_ms']):>10} "
                  f"帧头齐 {ms(f['hdr_end_ms']):>10} 收齐 {ms(f['rx_end_ms']):>10} "
                  f"开传 {ms(f['tx_start_ms']):>10} 发完 {ms(f['tx_end_ms']):>10} "
                  f"占线 {ms(f['tx_duration_ms']):>9}  {f['status_label']}")
            if f["drop_reason"]:
                print(f"          原因：{f['drop_reason']}")
    return result


def scenario_sample() -> None:
    sample = json.loads((ROOT / "sample_data.json").read_text(encoding="utf-8"))
    out = s.run_payload(sample)
    print_mode_report("场景 0：内置样例（A/B 各 100M → 出口 100M，4 槽，尾丢弃，13 帧含 2 坏帧）", out)
    cut, saf = out["results"]["cut"]["summary"], out["results"]["saf"]["summary"]
    check("样例可跑通且两模式各 13 帧",
          all(len(out["results"][m]["frames"]) == 13 for m in ("cut", "saf")))
    check("直通下坏帧 A2 上线占线 0.12ms",
          cut["bad_after_tx_receiver_drop"] == 1 and cut["bad_after_tx_ids"] == ["A2"]
          and abs(cut["bad_egress_occupy_ms"] - 0.12) < 1e-9,
          f"实测累计 {cut['bad_egress_occupy_ms']} ms")
    saf_rows = {f["fid"]: f for f in out["results"]["saf"]["frames"]}
    check("存储转发下坏帧无一占用出口（A2 收齐即弃；B4 到达时槽满被拒），占线 0",
          saf["bad_after_tx_receiver_drop"] == 0 and saf["bad_egress_occupy_ms"] == 0.0
          and saf["bad_pre_ids"] == ["A2"]
          and saf_rows["A2"]["status"] == s.ST_BAD_PRE_DROP
          and saf_rows["B4"]["status"] == s.ST_FULL_NEW,
          f"bad_pre={saf['bad_pre_ids']} full_new={saf['full_new_ids']}")
    check("样例中好帧 B5/B6 在两模式下均被槽满挤掉",
          set(cut["good_squeezed_ids"]) == {"B5", "B6"}
          and set(saf["good_squeezed_ids"]) == {"B5", "B6"},
          f"cut={cut['good_squeezed_ids']} saf={saf['good_squeezed_ids']}")


FAST_EGRESS = {
    "rates": {"a": "100", "b": "100", "e": "1000"},
    "slots": 8,
    "policy": "drop_new",
    "frames": [
        {"port": "A", "t_ms": "0.000", "length": 1500, "crc": True},
        {"port": "B", "t_ms": "0.100", "length": 1500, "crc": True},
        {"port": "A", "t_ms": "0.200", "length": 1500, "crc": False},
    ],
}


def scenario_fast_egress() -> None:
    out = s.run_payload(FAST_EGRESS)
    print_mode_report("场景 1：快出口（入 100/100 Mbps，出 1000 Mbps，8 槽）—— 直通发完早于入口收齐", out)
    cut_frames = {f["fid"]: f for f in out["results"]["cut"]["frames"]}
    saf_frames = {f["fid"]: f for f in out["results"]["saf"]["frames"]}
    a2c = cut_frames["A2"]
    check("快出口直通：坏帧 A2 开传于帧头收齐 0.20112ms",
          abs(a2c["tx_start_ms"] - 0.20112) < 1e-6, f"tx_start={a2c['tx_start_ms']}")
    check("快出口直通：1500B 出口占线仅 0.012ms，且发完(0.21312)早于整帧收齐(0.32)",
          abs(a2c["tx_duration_ms"] - 0.012) < 1e-9
          and abs(a2c["tx_end_ms"] - 0.21312) < 1e-6
          and a2c["tx_end_ms"] < a2c["rx_end_ms"],
          f"tx_end={a2c['tx_end_ms']} rx_end={a2c['rx_end_ms']}")
    check("快出口直通：CRC 后知，坏帧仍记为「已发完·接收端丢弃」",
          a2c["status"] == s.ST_BAD_RX_DROP)
    check("快出口存储转发：坏帧 A2 在收齐 0.32ms 时未开传即丢",
          saf_frames["A2"]["status"] == s.ST_BAD_PRE_DROP
          and saf_frames["A2"]["tx_start_ms"] is None)


BAD_SLOT = {
    "rates": {"a": "100", "b": "100", "e": "10"},
    "slots": 2,
    "policy": "drop_new",
    "frames": [
        {"port": "A", "t_ms": "0.000", "length": 1500, "crc": False},   # 坏帧，直通先占出口 1.2ms
        {"port": "B", "t_ms": "0.050", "length": 1500, "crc": True},    # 占第 2 槽排队
        {"port": "A", "t_ms": "0.130", "length": 1500, "crc": True},    # 槽满 → 好帧 A2 被丢
        {"port": "B", "t_ms": "0.200", "length": 1500, "crc": True},    # 槽满 → 好帧 B2 被丢
        {"port": "A", "t_ms": "1.20112", "length": 64, "crc": True},    # 恰在坏帧发完释槽同刻到达
    ],
}


def scenario_bad_slot() -> None:
    out = s.run_payload(BAD_SLOT)
    print_mode_report("场景 2：坏帧占槽（入 100/100，出仅 10 Mbps，2 槽，尾丢弃）—— 坏帧占线 1.2ms，好帧被挤", out)
    cut = out["results"]["cut"]
    cf = {f["fid"]: f for f in cut["frames"]}
    a1 = cf["A1"]
    check("坏帧 A1 直通开传并连续占出口 1.2ms（0.00112 → 1.20112）",
          a1["status"] == s.ST_BAD_RX_DROP
          and abs(a1["tx_duration_ms"] - 1.2) < 1e-9
          and abs(a1["tx_start_ms"] - 0.00112) < 1e-6
          and abs(a1["tx_end_ms"] - 1.20112) < 1e-6,
          f"实测 {a1['tx_start_ms']} → {a1['tx_end_ms']}")
    check("坏帧槽位持有到发完时刻 1.20112ms 才释放",
          abs(a1["release_time_ms"] - 1.20112) < 1e-6, f"release={a1['release_time_ms']}")
    check("坏帧占线期间到达的好帧 A2、B2 因 2 槽全满被丢",
          cf["A2"]["status"] == s.ST_FULL_NEW and cf["B2"]["status"] == s.ST_FULL_NEW
          and cut["summary"]["good_squeezed_ids"] == ["A2", "B2"],
          f"good_squeezed={cut['summary']['good_squeezed_ids']}")
    check("同刻（1.20112）坏帧发完释槽，新帧 A3 到达即复用该槽并最终送达",
          cf["A3"]["status"] == s.ST_DELIVERED,
          f"A3 tx={cf['A3']['tx_start_ms']}→{cf['A3']['tx_end_ms']}")
    check("槽位曲线在 1.20112 同刻先释放(A1 槽 2→1)再被 A3 占用(1→2)",
          [p[1] for p in cut["occupancy"] if p[0] == 1.20112] == [1, 2],
          str([p for p in cut["occupancy"] if p[0] == 1.20112]))

    # 抢占策略对照：同样批次改为 evict_old
    payload_evict = json.loads(json.dumps(BAD_SLOT))
    payload_evict["policy"] = "evict_old"
    out2 = s.run_payload(payload_evict)
    print_mode_report("场景 2b：同批次改用「抢占最旧未开传帧」策略", out2)
    ce = {f["fid"]: f for f in out2["results"]["cut"]["frames"]}
    check("抢占连锁：A2 到达抢 B1（B1.victim_of=A2），B2 到达再抢 A2（A2.victim_of=B2），B2 最终送达",
          ce["B1"]["status"] == s.ST_EVICTED and ce["B1"]["victim_of"] == "A2"
          and ce["A2"]["status"] == s.ST_EVICTED and ce["A2"]["victim_of"] == "B2"
          and ce["B2"]["status"] == s.ST_DELIVERED,
          f"B1={ce['B1']['status']}(被{ce['B1']['victim_of']})，"
          f"A2={ce['A2']['status']}(被{ce['A2']['victim_of']})，B2={ce['B2']['status']}")


def main() -> int:
    scenario_sample()
    scenario_fast_egress()
    scenario_bad_slot()
    print(f"\n{'#' * 92}\n核验断言汇总：{sum(1 for _, ok, _ in CHECKS if ok)}/{len(CHECKS)} 通过\n{'#' * 92}")
    failed = [name for name, ok, _ in CHECKS if not ok]
    if failed:
        print("失败项：")
        for name in failed:
            print("  -", name)
        return 1
    print("全部核验通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
