#!/usr/bin/env python3
"""同刻相位修复核验：实测「新帧到达恰逢旧帧可开传」与「略微错开的到达」。

覆盖两种模式（cut 直通 / saf 收齐再发）与两种满槽策略（drop_new / evict_old），
并打印精确到 Fraction 的事件时间线，用来核对：

  同刻固定相位：发完释槽 → 收齐判 CRC（坏帧未开传立即释槽）
              → 出口空闲按原就绪顺序开传 → 新帧再按满槽策略准入。

另含两类“错开”对照：
  * 错开 0.1 ns（0.0000001 ms）：6 位小数序列化读数与同刻用例相同，但 Fraction
    精确时刻不同（网页应判为“舍入后同读、并非真同刻”）；
  * 错开 1 µs（0.001 ms）且早于旧帧收齐：旧帧当时尚不可开传，抢占策略下
    新帧合法抢占旧帧——与“真正同刻先开传”形成边界对照。

用法（系统 Python 3，仅标准库）：
    python3 -I scripts/verify_timing_order.py
退出码 0 表示全部断言通过。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import simcore as s  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" —— {detail}" if detail else ""))


def fid_rows(result: dict) -> dict[str, dict]:
    return {f["fid"]: f for f in result["frames"]}


def print_timeline(result: dict, title: str) -> None:
    print(f"\n  ── 时间线：{title}")
    for e in result["timeline"]:
        flag = "同刻组" if False else ""
        print(
            f"    #{e['seq']:>2} {e['time_text']:<13} ms "
            f"({e['time_frac']:<9}) {e['kind_label']:<10} "
            f"{(e['fid'] or '-'):<4} 槽后={e['slots_after']}  {e['detail']}"
        )


def payload_cut_coincide(new_t: str = "0.00112", policy: str = s.POLICY_EVICT_OLD,
                         slots: int = 1, a1_crc: bool = True) -> dict:
    # A1：A 口 t0=0、1500B@100M → 直通帧头收齐（可开传）恰为 0.00112 ms。
    # B1：B 口到达时刻由 new_t 给出（跨口，不受同口不重叠限制），64B 好帧。
    return {
        "rates": {"a": "100", "b": "100", "e": "100"},
        "slots": slots,
        "policy": policy,
        "frames": [
            {"port": "A", "t_ms": "0", "length": 1500, "crc": a1_crc},
            {"port": "B", "t_ms": new_t, "length": 64, "crc": True},
        ],
    }


def payload_saf_coincide(new_t: str = "0.12", policy: str = s.POLICY_EVICT_OLD,
                         slots: int = 1, a1_crc: bool = True) -> dict:
    # A1：A 口 t0=0、1500B@100M → 存储转发整帧收齐（CRC 可知、可开传）恰为 0.12 ms。
    return {
        "rates": {"a": "100", "b": "100", "e": "100"},
        "slots": slots,
        "policy": policy,
        "frames": [
            {"port": "A", "t_ms": "0", "length": 1500, "crc": a1_crc},
            {"port": "B", "t_ms": new_t, "length": 64, "crc": True},
        ],
    }


def group_kinds(result: dict, group: str) -> list[tuple[int, str, str | None]]:
    return [(e["seq"], e["kind"], e["fid"]) for e in result["timeline"] if e["group"] == group]


def scenario_true_coincidence() -> None:
    print("\n" + "=" * 96)
    print("场景 A：真正同刻 —— 新帧到达 == 旧帧可开传时刻（Fraction 严格相等）")
    print("=" * 96)

    # A1 直通可开传时刻 = 7/6250 = 0.00112；SAF 可开传时刻 = 3/25 = 0.12
    for mode, builder, group, t_show in (
        (s.MODE_CUT, payload_cut_coincide, "7/6250", "0.00112"),
        (s.MODE_SAF, payload_saf_coincide, "3/25", "0.12"),
    ):
        for policy in (s.POLICY_EVICT_OLD, s.POLICY_DROP_NEW):
            out = s.run_payload(builder(policy=policy))
            res = out["results"][mode]
            rows = fid_rows(res)
            print_timeline(res, f"{mode} / {policy} / 同刻 {t_show}")
            a1, b1 = rows["A1"], rows["B1"]
            tag = f"{mode}+{policy}"
            check(f"[{tag}] 旧帧 A1 在同刻 {t_show} 先开传并送达",
                  a1["status"] == s.ST_DELIVERED and a1["tx_start_ms"] == float(t_show),
                  f"A1 status={a1['status']} tx_start={a1['tx_start_ms']}")
            check(f"[{tag}] 同刻新帧 B1 准入排在开传之后，槽满且 A1 已开传 → 丢新",
                  b1["status"] == s.ST_FULL_NEW and b1["tx_start_ms"] is None,
                  f"B1 status={b1['status']}")
            g = group_kinds(res, group)
            start_seq = next(seq for seq, k, f in g if k == s.TL_TX_START and f == "A1")
            arr_seq = next(seq for seq, k, f in g if k == s.TL_ARRIVE and f == "B1")
            check(f"[{tag}] 时间线同刻组内 开传(A1) #{start_seq} 早于 到达(B1) #{arr_seq}",
                  start_seq < arr_seq, f"组内顺序 {g}")

    # 坏帧旧帧同刻收齐（SAF）：CRC 判坏 → 未开传立即释槽 → 同刻新帧准入送达
    out = s.run_payload(payload_saf_coincide(policy=s.POLICY_DROP_NEW, a1_crc=False))
    res = out["results"][s.MODE_SAF]
    rows = fid_rows(res)
    print_timeline(res, "saf / drop_new / 旧帧 A1 为坏帧，同刻收齐判 CRC")
    check("[saf+坏帧同刻] A1 收齐即弃、未开传",
          rows["A1"]["status"] == s.ST_BAD_PRE_DROP and rows["A1"]["tx_start_ms"] is None,
          f"A1={rows['A1']['status']} drop@{rows['A1']['drop_time_ms']}")
    check("[saf+坏帧同刻] A1 释槽后 B1 同刻准入并送达（0.12512 开传）",
          rows["B1"]["status"] == s.ST_DELIVERED and rows["B1"]["tx_start_ms"] == 0.12512,
          f"B1 tx={rows['B1']['tx_start_ms']}")
    g = group_kinds(res, "3/25")
    drop_seq = next(seq for seq, k, f in g if k == s.TL_DROP and f == "A1")
    arr_seq = next(seq for seq, k, f in g if k == s.TL_ARRIVE and f == "B1")
    check("[saf+坏帧同刻] 时间线 A1 丢弃释槽 早于 B1 到达准入", drop_seq < arr_seq, str(g))


def scenario_staggered() -> None:
    print("\n" + "=" * 96)
    print("场景 B：略微错开的到达 —— 0.1 ns 间隔（0.0000001 ms，6 位小数读数相同）")
    print("=" * 96)

    # 直通：A1 可开传 T=0.00112；B1 晚 0.0000001 ms（=0.1 ns）到达 → 0.0011201。
    # 该时刻在 API 的 6 位小数序列化（1 ns 分辨率）下仍读成 0.00112，
    # 但 Fraction 精确分组不同——网页必须据此区分“舍入同读”与“真同刻”。
    out = s.run_payload(payload_cut_coincide(new_t="0.0011201", policy=s.POLICY_EVICT_OLD))
    cut = out["results"]["cut"]
    rows = fid_rows(cut)
    print_timeline(cut, "cut / evict_old / B1 于 0.0011201 到达（比 A1 帧头齐晚 0.1 ns）")
    b1_arrive = next(e for e in cut["timeline"] if e["kind"] == s.TL_ARRIVE and e["fid"] == "B1")
    a1_start = next(e for e in cut["timeline"] if e["kind"] == s.TL_TX_START and e["fid"] == "A1")
    check("错开 0.1ns：A1 仍在 0.00112 开传送达",
          rows["A1"]["status"] == s.ST_DELIVERED and a1_start["time_frac"] == "7/6250",
          f"A1 tx={rows['A1']['tx_start_ms']}")
    check("错开 0.1ns：B1 的 6 位序列化读数与同刻相同(0.00112)，高精度读数 0.0011201、精确分组不同",
          b1_arrive["time_ms"] == 0.00112 and b1_arrive["time_text"] == "0.0011201"
          and b1_arrive["group"] != "7/6250",
          f"time_ms={b1_arrive['time_ms']} text={b1_arrive['time_text']} group={b1_arrive['group']}")
    check("错开 0.1ns：两个精确时刻各自成组，时间线按时刻先后排列",
          a1_start["seq"] < b1_arrive["seq"] and len({e["group"] for e in cut["timeline"]}) >= 3)
    check("错开 0.1ns：A1 已开传占槽，B1 到达时无可抢占旧帧 → 丢新",
          rows["B1"]["status"] == s.ST_FULL_NEW, f"B1={rows['B1']['status']}")

    print("\n" + "=" * 96)
    print("场景 C：错开 1 µs 且新帧早于旧帧收齐 —— 旧帧尚不可开传，抢占策略合法生效")
    print("=" * 96)
    # SAF：A1 整帧收齐/可开传 T=0.12；B1 提前 0.001 ms（1 µs）于 0.119 到达。
    # 此刻 A1 仍在接收、tx_start is None → evict_old 可抢占 A1（策略本意）。
    out = s.run_payload(payload_saf_coincide(new_t="0.119", policy=s.POLICY_EVICT_OLD))
    saf = out["results"]["saf"]
    rows = fid_rows(saf)
    print_timeline(saf, "saf / evict_old / B1 于 0.119 到达（比 A1 收齐 0.12 早 1 µs）")
    check("提前 1µs：A1 尚未收齐/不可开传，被 B1 抢占（evicted, victim_of=B1）",
          rows["A1"]["status"] == s.ST_EVICTED and rows["A1"]["victim_of"] == "B1"
          and rows["A1"]["tx_start_ms"] is None,
          f"A1={rows['A1']['status']} victim_of={rows['A1']['victim_of']}")
    check("提前 1µs：B1 准入后于自身收齐 0.12412 开传并送达",
          rows["B1"]["status"] == s.ST_DELIVERED and rows["B1"]["tx_start_ms"] == 0.12412,
          f"B1 tx={rows['B1']['tx_start_ms']}")
    # 对照：把 B1 改到真正同刻 0.12，修复后 A1 先开传、B1 丢新（场景 A 已断言）
    out2 = s.run_payload(payload_saf_coincide(new_t="0.12", policy=s.POLICY_EVICT_OLD))
    rows2 = fid_rows(out2["results"]["saf"])
    check("对照·真正同刻 0.12：结果反转 —— A1 送达、B1 槽满丢新（修复后的相位顺序）",
          rows2["A1"]["status"] == s.ST_DELIVERED and rows2["B1"]["status"] == s.ST_FULL_NEW,
          f"A1={rows2['A1']['status']} B1={rows2['B1']['status']}")

    print("\n" + "=" * 96)
    print("场景 D：明显错开 0.01 ms 的常规到达（无同刻竞争，顺序自然）")
    print("=" * 96)
    out = s.run_payload(payload_cut_coincide(new_t="0.01112", policy=s.POLICY_DROP_NEW))
    cut = out["results"]["cut"]
    rows = fid_rows(cut)
    print_timeline(cut, "cut / drop_new / B1 于 0.01112 到达（A1 0.00112 已开传）")
    check("明显错开：A1 0.00112 开传送达；B1 到达时槽满（1 槽、A1 在发）被尾丢弃",
          rows["A1"]["status"] == s.ST_DELIVERED and rows["A1"]["tx_start_ms"] == 0.00112
          and rows["B1"]["status"] == s.ST_FULL_NEW,
          f"A1={rows['A1']['status']} B1={rows['B1']['status']}")


def main() -> int:
    scenario_true_coincidence()
    scenario_staggered()
    print(f"\n{'#' * 96}")
    passed = sum(1 for _, ok, _ in CHECKS if ok)
    print(f"同刻相位核验断言汇总：{passed}/{len(CHECKS)} 通过")
    print("#" * 96)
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
