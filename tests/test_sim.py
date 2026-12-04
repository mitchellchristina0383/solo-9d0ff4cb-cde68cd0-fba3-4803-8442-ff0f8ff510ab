"""simcore 语义测试：用 Fraction 精确核对时序、CRC、槽位与调度规则。

运行：python -m unittest discover -s tests -v
（仅依赖标准库；Flask 相关测试见 test_api.py）
"""
import sys
import unittest
from fractions import Fraction as F
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import simcore as s


def cfg(a=100, b=100, e=100, slots=4, policy=s.POLICY_DROP_NEW):
    return s.Config(F(a), F(b), F(e), slots, policy)


def spec(fid, port, t, length=1500, crc=True, row=None):
    p = 0 if port == 'A' else 1
    return s.FrameSpec(fid, p, row if row is not None else int(fid[1:]), F(str(t)), length, crc)


def run(specs, c, mode):
    s.check_overlap_with_rates(specs, c)
    sim = s.simulate(specs, c, mode)
    return s.serialize_result(sim, c)


def row(res, fid):
    return next(f for f in res['frames'] if f['fid'] == fid)


class TestBasicTiming(unittest.TestCase):
    def test_single_good_frame_two_modes(self):
        c = cfg()
        specs = [spec('A1', 'A', 0, 1500, True)]
        saf = run(specs, c, s.MODE_SAF)
        cut = run(specs, c, s.MODE_CUT)

        a = row(saf, 'A1')
        self.assertEqual(a['hdr_end_ms'], 0.00112)          # 14*8/(100*1000)
        self.assertEqual(a['rx_end_ms'], 0.12)             # 1500*8/(100*1000)
        self.assertEqual(a['tx_start_ms'], 0.12)            # SAF 收齐才发
        self.assertEqual(a['tx_end_ms'], 0.24)
        self.assertEqual(a['status'], s.ST_DELIVERED)

        b = row(cut, 'A1')
        self.assertEqual(b['tx_start_ms'], 0.00112)       # CT 帧头收齐即发
        self.assertEqual(b['tx_end_ms'], 0.12112)          # 整帧按出口线速发完
        self.assertEqual(b['tx_duration_ms'], 0.12)
        self.assertEqual(b['status'], s.ST_DELIVERED)

    def test_fast_egress_cut_finishes_tx_before_rx(self):
        # 快出口 1000M：1500B 出口仅 0.012ms，直通发完时整帧尚未从入口收齐
        c = cfg(e=1000, slots=8)
        specs = [spec('A1', 'A', 0, 1500, False)]
        cut = run(specs, c, s.MODE_CUT)
        f = row(cut, 'A1')
        self.assertEqual(f['tx_duration_ms'], 0.012)
        self.assertLess(f['tx_end_ms'], f['rx_end_ms'])
        # CRC 后知，但已开传 → 坏帧占满出口，接收端丢弃
        self.assertEqual(f['status'], s.ST_BAD_RX_DROP)
        self.assertEqual(f['release_time_ms'], f['tx_end_ms'])  # 发完才释槽

    def test_slow_egress_bad_frame_holds_line_and_slot(self):
        # 慢出口 10M：坏帧直通开传后占线 1.2ms，CRC 在 0.12ms 已知但不能中止
        c = cfg(e=10, slots=2)
        specs = [spec('A1', 'A', 0, 1500, False)]
        cut = run(specs, c, s.MODE_CUT)
        f = row(cut, 'A1')
        self.assertEqual(f['tx_start_ms'], 0.00112)
        self.assertEqual(f['tx_duration_ms'], 1.2)
        self.assertEqual(f['tx_end_ms'], 1.20112)
        self.assertLess(f['rx_end_ms'], f['tx_end_ms'])
        self.assertEqual(f['status'], s.ST_BAD_RX_DROP)
        self.assertEqual(cut['summary']['bad_egress_occupy_ms'], 1.2)


class TestCrcRules(unittest.TestCase):
    def test_saf_bad_always_dropped_before_tx(self):
        c = cfg(slots=2)
        specs = [spec('A1', 'A', 0, 1500, False),
                 spec('B1', 'B', 0.05, 1500, True)]
        saf = run(specs, c, s.MODE_SAF)
        a1 = row(saf, 'A1')
        self.assertEqual(a1['status'], s.ST_BAD_PRE_DROP)
        self.assertIsNone(a1['tx_start_ms'])
        self.assertEqual(a1['drop_time_ms'], a1['rx_end_ms'])
        self.assertEqual(saf['summary']['bad_egress_occupy_ms'], 0.0)
        # 坏帧释槽后 B1 正常送达
        self.assertEqual(row(saf, 'B1')['status'], s.ST_DELIVERED)

    def test_cut_bad_queued_until_crc_then_dropped(self):
        # 出口被长帧占住，坏帧在队列里等到 CRC 收齐 → 未开传即丢
        c = cfg(e=10, slots=8)
        specs = [
            spec('A1', 'A', 0, 1500, True),    # 长发送 1.2ms
            spec('A2', 'A', 0.13, 1500, False),  # 帧头 0.13112 就绪但出口忙
        ]
        cut = run(specs, c, s.MODE_CUT)
        a2 = row(cut, 'A2')
        self.assertEqual(a2['status'], s.ST_BAD_PRE_DROP)
        self.assertIsNone(a2['tx_start_ms'])
        self.assertEqual(a2['drop_time_ms'], 0.25)  # 整帧收齐时刻
        self.assertEqual(cut['summary']['bad_after_tx_receiver_drop'], 0)


class TestSchedulingAndSlots(unittest.TestCase):
    def test_egress_follows_ready_order(self):
        c = cfg(e=10, slots=8)
        specs = [
            spec('A1', 'A', 0.0, 1500, True),
            spec('B1', 'B', 0.05, 1500, True),
            spec('A2', 'A', 0.13, 1500, True),
        ]
        cut = run(specs, c, s.MODE_CUT)
        self.assertEqual(row(cut, 'A1')['tx_start_ms'], 0.00112)
        self.assertEqual(row(cut, 'B1')['tx_start_ms'], 1.20112)   # 帧头就绪更早
        self.assertEqual(row(cut, 'A2')['tx_start_ms'], 2.40112)

    def test_same_instant_released_slot_reused(self):
        # A1 直通发完时刻恰为 0.12112；A2 恰在该刻首字节到达（同口不重叠：
        # A1 整帧收齐于 0.12 <= 0.12112），应能立即用刚腾出的槽
        c = cfg(slots=1, policy=s.POLICY_DROP_NEW)
        specs = [spec('A1', 'A', 0, 1500, True),
                 spec('A2', 'A', '0.12112', 64, True)]
        cut = run(specs, c, s.MODE_CUT)
        a2 = row(cut, 'A2')
        self.assertEqual(a2['status'], s.ST_DELIVERED)
        occ_t = [p[0] for p in cut['occupancy']]
        self.assertIn(0.12112, occ_t)
        # 同刻先释后占：曲线在该时刻出现 0 与 1 两个计数点
        counts_at_t = [p[1] for p in cut['occupancy'] if p[0] == 0.12112]
        self.assertEqual(counts_at_t, [0, 1])

    def test_arrival_before_release_with_one_slot_drops_new(self):
        c = cfg(slots=1, policy=s.POLICY_DROP_NEW)
        specs = [spec('A1', 'A', 0, 1500, True),
                 spec('A2', 'A', '0.12', 64, True)]  # 0.12 < A1 发完 0.12112
        cut = run(specs, c, s.MODE_CUT)
        self.assertEqual(row(cut, 'A2')['status'], s.ST_FULL_NEW)
        self.assertEqual(cut['summary']['good_squeezed_ids'], ['A2'])

    def test_evict_old_picks_oldest_unstarted(self):
        c = cfg(e=10, slots=2, policy=s.POLICY_EVICT_OLD)
        specs = [
            spec('A1', 'A', 0.0, 1500, False),     # 坏帧，已开传，不可抢占
            spec('B1', 'B', 0.05, 1500, True),     # 最旧未开传 → 被 A2  arrival 抢占
            spec('A2', 'A', 0.13, 1500, True),
        ]
        cut = run(specs, c, s.MODE_CUT)
        self.assertEqual(row(cut, 'B1')['status'], s.ST_EVICTED)
        self.assertIn('A2', row(cut, 'B1')['drop_reason'])
        self.assertEqual(row(cut, 'A2')['status'], s.ST_DELIVERED)
        self.assertEqual(cut['summary']['evicted_old'], 1)

    def test_evict_policy_falls_back_to_drop_when_all_transmitting(self):
        c = cfg(e=10, slots=1, policy=s.POLICY_EVICT_OLD)
        specs = [spec('A1', 'A', 0, 1500, True),
                 spec('A2', 'A', 0.13, 1500, True)]
        cut = run(specs, c, s.MODE_CUT)
        self.assertEqual(row(cut, 'A2')['status'], s.ST_FULL_NEW)
        self.assertIn('没有可抢占', row(cut, 'A2')['drop_reason'])

    def test_two_ports_share_one_slot_pool(self):
        c = cfg(slots=1)
        specs = [spec('A1', 'A', 0, 1500, True),
                 spec('B1', 'B', 0.0, 1500, True)]  # 跨口同刻
        cut = run(specs, c, s.MODE_CUT)
        statuses = sorted(f['status'] for f in cut['frames'])
        self.assertIn(s.ST_DELIVERED, statuses)
        self.assertIn(s.ST_FULL_NEW, statuses)
        self.assertEqual(cut['summary']['peak_slots'], 1)


class TestSameInstantOrdering(unittest.TestCase):
    """同刻到达恰逢旧帧可开传：固定相位 释槽→CRC→开传→到达准入。"""

    def _coincidence_payload(self, mode_t, policy=s.POLICY_EVICT_OLD,
                             new_t=None, slots=1, old_len=1500, new_len=64,
                             old_crc=True, new_crc=True):
        # 旧帧 A1 首字节于 0 到达；其“可发时刻”恰好等于新帧 B1 的到达时刻。
        if mode_t == s.MODE_CUT:
            coincide = "0.00112"   # 14 字节帧头 @100Mbps
        else:
            coincide = "0.12"      # 1500 字节整帧收齐 @100Mbps
        return {
            "rates": {"a": "100", "b": "100", "e": "100"},
            "slots": slots,
            "policy": policy,
            "frames": [
                {"port": "A", "t_ms": "0", "length": old_len, "crc": old_crc},
                {"port": "B", "t_ms": new_t or coincide, "length": new_len, "crc": new_crc},
            ],
        }, coincide

    def test_cut_same_instant_new_arrival_cannot_evict_ready_old(self):
        payload, t = self._coincidence_payload(s.MODE_CUT)
        out = s.run_payload(payload)
        cut = out["results"]["cut"]
        a1, b1 = row(cut, "A1"), row(cut, "B1")
        # 修复前：A1 在 0.00112 被 B1 抢占（evicted），B1 晚开传。
        self.assertEqual(a1["status"], s.ST_DELIVERED)
        self.assertEqual(a1["tx_start_ms"], 0.00112)
        self.assertEqual(a1["tx_end_ms"], 0.12112)
        self.assertEqual(b1["status"], s.ST_FULL_NEW)
        self.assertIsNone(b1["tx_start_ms"])
        self.assertIn("所有在槽帧都已开传", b1["drop_reason"])
        # 时间线同刻组内：A1 开传序号早于 B1 到达/丢弃序号
        grp = [e for e in cut["timeline"] if e["group"] == "7/6250"]
        kinds = [(e["seq"], e["kind"], e["fid"]) for e in grp]
        self.assertLess(next(e["seq"] for e in grp if e["kind"] == s.TL_TX_START and e["fid"] == "A1"),
                        next(e["seq"] for e in grp if e["kind"] == s.TL_ARRIVE and e["fid"] == "B1"))
        self.assertEqual([k for _, k, fid in kinds if fid == "A1"], [s.TL_TX_START])

    def test_saf_same_instant_new_arrival_cannot_evict_ready_old(self):
        payload, t = self._coincidence_payload(s.MODE_SAF)
        out = s.run_payload(payload)
        saf = out["results"]["saf"]
        a1, b1 = row(saf, "A1"), row(saf, "B1")
        self.assertEqual(a1["status"], s.ST_DELIVERED)
        self.assertEqual(a1["tx_start_ms"], 0.12)
        self.assertEqual(a1["tx_end_ms"], 0.24)
        self.assertEqual(b1["status"], s.ST_FULL_NEW)
        grp = [e for e in saf["timeline"] if e["group"] == "3/25"]  # 0.12 = 3/25
        order = [e["kind"] for e in grp]
        self.assertLess(order.index(s.TL_RX_DONE), order.index(s.TL_TX_START))
        self.assertLess(order.index(s.TL_TX_START), order.index(s.TL_ARRIVE))

    def test_drop_new_policy_same_instant_old_still_starts_first(self):
        for mode, expect_start in ((s.MODE_CUT, 0.00112), (s.MODE_SAF, 0.12)):
            payload, _ = self._coincidence_payload(mode, policy=s.POLICY_DROP_NEW)
            res = s.run_payload(payload)["results"][mode]
            a1, b1 = row(res, "A1"), row(res, "B1")
            self.assertEqual(a1["status"], s.ST_DELIVERED)
            self.assertEqual(a1["tx_start_ms"], expect_start)
            self.assertEqual(b1["status"], s.ST_FULL_NEW)

    def test_saf_bad_old_released_by_crc_before_same_instant_arrival(self):
        # 旧帧 A1 是坏帧，恰在 0.12 收齐；新帧 B1 同刻到达、槽数 1。
        # 相位 2 判 CRC → 坏帧未开传立即释槽；相位 4 新帧准入并最终送达。
        payload, _ = self._coincidence_payload(s.MODE_SAF, policy=s.POLICY_DROP_NEW,
                                                 old_crc=False)
        out = s.run_payload(payload)
        saf = out["results"]["saf"]
        a1, b1 = row(saf, "A1"), row(saf, "B1")
        self.assertEqual(a1["status"], s.ST_BAD_PRE_DROP)
        self.assertEqual(a1["drop_time_ms"], 0.12)
        self.assertIsNone(a1["tx_start_ms"])
        self.assertEqual(b1["status"], s.ST_DELIVERED)
        self.assertEqual(b1["tx_start_ms"], 0.12512)  # B1 64B 收齐 = 0.12 + 0.00512
        grp = [e for e in saf["timeline"] if e["group"] == "3/25"]
        kinds = [(e["kind"], e["fid"]) for e in grp]
        self.assertIn((s.TL_RX_DONE, "A1"), kinds)
        self.assertIn((s.TL_DROP, "A1"), kinds)
        drop_seq = next(e["seq"] for e in grp if e["kind"] == s.TL_DROP and e["fid"] == "A1")
        arr_seq = next(e["seq"] for e in grp if e["kind"] == s.TL_ARRIVE and e["fid"] == "B1")
        self.assertLess(drop_seq, arr_seq)

    def test_two_ready_frames_same_instant_head_starts_then_eviction_wave(self):
        # 两旧帧同刻就绪（14B，帧头=收齐），出口单服务器只先开传就绪序第一的 A1；
        # 同刻新帧 A2 到达时，A1 已开传受保护，抢占只能落到仍未开传的 B1。
        c = cfg(slots=2, policy=s.POLICY_EVICT_OLD)
        specs = [
            spec("A1", "A", 0, length=14, crc=True),
            spec("B1", "B", 0, length=14, crc=True),
            spec("A2", "A", "0.00112", length=64, crc=True),  # 与 A1 收齐边界相等，允许
        ]
        cut = run(specs, c, s.MODE_CUT)
        a1, b1, a2 = row(cut, "A1"), row(cut, "B1"), row(cut, "A2")
        self.assertEqual(a1["tx_start_ms"], 0.00112)   # 就绪序 (时刻, 入口A先) 第一
        self.assertEqual(a1["status"], s.ST_DELIVERED)
        self.assertEqual(b1["status"], s.ST_EVICTED)
        self.assertEqual(b1["victim_of"], "A2")
        self.assertEqual(a2["status"], s.ST_DELIVERED)
        self.assertEqual(a2["tx_start_ms"], 0.00224)  # A1 14B 发完恰为 0.00224

    def test_timeline_distinguishes_true_same_instant_from_rounded_equal(self):
        # A1 于 0.12 收齐可发；B1 于 0.1200004 到达：6 位小数读数同为 0.12，
        # 但 Fraction 精确时刻不同，必须分到两个 group。
        c = cfg(slots=1, policy=s.POLICY_EVICT_OLD)
        specs = [
            spec("A1", "A", 0, length=1500, crc=True),
            spec("B1", "B", "0.1200004", length=64, crc=True),
        ]
        saf = run(specs, c, s.MODE_SAF)
        tl = saf["timeline"]
        groups = {}
        for e in tl:
            groups.setdefault(e["group"], []).append(e)
        self.assertIn("3/25", groups)               # 0.12 真同刻组（A1 rx/tx）
        near_key = next(k for k in groups if k != "3/25" and any(e["fid"] == "B1" for e in groups[k]))
        b1_arrive = next(e for e in tl if e["kind"] == s.TL_ARRIVE and e["fid"] == "B1")
        self.assertEqual(b1_arrive["time_ms"], 0.12)          # 序列化 6 位舍入后相同
        self.assertEqual(b1_arrive["time_text"], "0.1200004")  # 高精度读数不同
        self.assertNotEqual(b1_arrive["group"], "3/25")       # 精确分组不同
        self.assertEqual(row(saf, "A1")["tx_start_ms"], 0.12)
        self.assertEqual(row(saf, "B1")["status"], s.ST_FULL_NEW)

    def test_timeline_seq_is_contiguous_and_chronological(self):
        payload, _ = self._coincidence_payload(s.MODE_CUT)
        cut = s.run_payload(payload)["results"]["cut"]
        seqs = [e["seq"] for e in cut["timeline"]]
        self.assertEqual(seqs, list(range(1, len(seqs) + 1)))
        times = [e["time_frac"] for e in cut["timeline"]]
        # 时间线按时刻非递减（同刻内按固定相位顺序）
        fracs = [F(e["time_frac"]) for e in cut["timeline"]]
        self.assertEqual(fracs, sorted(fracs))


class TestValidation(unittest.TestCase):
    def test_same_port_overlap_rejected(self):
        payload = {
            'rates': {'a': '100', 'b': '100', 'e': '100'},
            'slots': 4, 'policy': 'drop_new',
            'frames': [
                {'port': 'A', 't_ms': '0', 'length': 1500, 'crc': True},   # 收齐 0.12
                {'port': 'A', 't_ms': '0.10', 'length': 1500, 'crc': True},  # 重叠
            ],
        }
        with self.assertRaises(s.SimError) as cm:
            s.parse_payload(payload)
        self.assertIn('重叠', str(cm.exception))

    def test_same_port_boundary_equality_ok(self):
        payload = {
            'rates': {'a': '100', 'b': '100', 'e': '100'},
            'slots': 4,
            'frames': [
                {'port': 'A', 't_ms': '0', 'length': 1500, 'crc': True},
                {'port': 'A', 't_ms': '0.12', 'length': 64, 'crc': True},
            ],
        }
        cfg, specs = s.parse_payload(payload)
        self.assertEqual(len(specs), 2)

    def test_bad_rate_and_short_frame_rejected(self):
        with self.assertRaises(s.SimError):
            s.parse_payload({'rates': {'a': '0', 'b': '1', 'e': '1'}, 'slots': 1,
                             'frames': [{'port': 'A', 't_ms': 0, 'length': 64, 'crc': True}]})
        with self.assertRaises(s.SimError):
            s.parse_payload({'rates': {'a': '1', 'b': '1', 'e': '1'}, 'slots': 1,
                             'frames': [{'port': 'A', 't_ms': 0, 'length': 10, 'crc': True}]})


class TestSampleBatch(unittest.TestCase):
    def test_sample_json_runs_and_shows_contrast(self):
        import json
        sample_path = Path(__file__).resolve().parent.parent / 'sample_data.json'
        payload = json.loads(sample_path.read_text(encoding='utf-8'))
        out = s.run_payload(payload)
        cut = out['results']['cut']['summary']
        saf = out['results']['saf']['summary']
        # 样例中 A2 坏帧在直通下上线占线，存储转发下坏帧全部未发即弃
        self.assertGreaterEqual(cut['bad_after_tx_receiver_drop'], 1)
        self.assertGreater(cut['bad_egress_occupy_ms'], 0)
        self.assertEqual(saf['bad_after_tx_receiver_drop'], 0)
        self.assertGreaterEqual(saf['bad_pre_tx_dropped'], 1)
        # 样例确实制造了缓冲压力与好帧损失
        self.assertGreaterEqual(cut['good_squeezed'], 1)
        self.assertGreaterEqual(saf['good_squeezed'], 1)
        self.assertEqual(cut['peak_slots'], payload['slots'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
