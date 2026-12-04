"""交换机相机帧提前转发演练 —— 离散事件仿真核心（仅依赖标准库）。

模型约定（与网页说明一致）
--------------------------
* 时间单位为毫秒（ms），内部用 ``fractions.Fraction`` 做精确运算，避免同刻
  事件的浮点误差；对外序列化时四舍五入到 1e-6 ms（1 ns）。
* 以每帧**首字节到达**时刻为计时起点。
* 入线速率按 Mbps 计；一帧接收时长 = 字节数 * 8 / 入线速率。
* 帧头固定按 14 字节计：帧头收齐时刻 = 首字节到达 + 14*8/入线速率。
* 同一条入线上的帧接收时段互不重叠（输入校验保证）。
* 两种模式跑同一批帧：
  - ``saf`` 收齐再发（存储转发）：整帧收齐才进入可发状态，而 CRC 恰在此时
    才知道，因此坏帧在该模式下必然“未开传即丢”。
  - ``cut`` 边收边发（直通）：14 字节帧头收齐即可排队开传；此时 CRC 尚未
    可知，坏帧可能已经占用出口，必须按出口线速连续发完，再由接收端丢弃。
* 出口为单服务器、非抢占：按各帧“可发时刻”（直通=帧头收齐，存储转发=整帧
  收齐）的先后逐帧转发；每帧一旦开传就按出口线速连续发完整个帧，时长 =
  字节数*8/出线速率。
* 每个被接收的帧从首字节到达起占 1 个共享槽，丢弃或出口发完才释放；同一
  时刻释放的槽，同刻到达的新帧可以立即使用（同刻事件按“完成/释放 → CRC
  判定/丢弃 → 调度开传 → 新帧到达准入”的相位处理）。
* 槽满时两种策略：
  - ``drop_new``：直接丢弃新到帧（尾丢弃）；
  - ``evict_old``：抢占丢弃一帧“尚未开传”的最旧帧（按首字节到达最早），
    腾出槽位接收新帧；若没有可抢占的旧帧，则仍丢新帧。
"""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
import heapq
import itertools
from typing import Any

HEADER_BYTES = 14

PORT_LABELS = {0: "A", 1: "B"}

MODE_SAF = "saf"
MODE_CUT = "cut"
MODE_LABELS = {
    MODE_SAF: "收齐再发（存储转发）",
    MODE_CUT: "边收边发（直通转发）",
}
MODE_SHORT = {MODE_SAF: "收齐再发", MODE_CUT: "边收边发"}

POLICY_DROP_NEW = "drop_new"
POLICY_EVICT_OLD = "evict_old"
POLICY_LABELS = {
    POLICY_DROP_NEW: "槽满丢新帧（尾丢弃）",
    POLICY_EVICT_OLD: "槽满抢占最旧的未开传帧",
}

# 帧最终状态
ST_DELIVERED = "delivered"                 # 好帧，完整发出
ST_BAD_RX_DROP = "bad_receiver_drop"       # 坏帧，已开传并发完，接收端丢弃
ST_BAD_PRE_DROP = "bad_pre_drop"           # 坏帧，收齐确认后未开传即丢
ST_FULL_NEW = "full_new"                   # 槽满，新帧被丢
ST_EVICTED = "evicted"                     # 旧帧被新帧抢占

STATUS_LABELS = {
    ST_DELIVERED: "好帧送达",
    ST_BAD_RX_DROP: "坏帧已发完·接收端丢弃",
    ST_BAD_PRE_DROP: "坏帧收齐即弃·未开传",
    ST_FULL_NEW: "槽满·丢弃新帧",
    ST_EVICTED: "槽满·被抢占丢弃",
}

# 同刻事件相位：数字越小越先进入堆；主循环在每个同刻批次内还会按
# 「tx_done → rx_done → pump 开传 → arrive 准入」显式分组处理（见 simulate）。
PHASE_TX_DONE = 0    # 出口发完：释放出口、释放槽
PHASE_RX_DONE = 1    # 整帧收齐：CRC 判定，坏帧未开传则丢
PHASE_READY = 2      # 直通模式帧头收齐（仅用于唤醒调度）
PHASE_ARRIVE = 3     # 新帧首字节到达：申请槽位

# 事件时间线（网页“同刻先后核对”）的事件类型与中文标签
TL_ARRIVE = "arrive"        # 新帧首字节到达
TL_TX_DONE = "tx_done"      # 出口发完：释放出口与槽
TL_RX_DONE = "rx_done"      # 整帧收齐：CRC 判定
TL_TX_START = "tx_start"    # 出口空闲，按就绪顺序开传
TL_DROP = "drop"            # 丢弃（坏帧收齐即弃 / 槽满丢新 / 被抢占）

TIMELINE_KIND_LABELS = {
    TL_ARRIVE: "新帧到达",
    TL_TX_DONE: "发完·释槽",
    TL_RX_DONE: "收齐·判 CRC",
    TL_TX_START: "开始开传",
    TL_DROP: "丢弃·释槽",
}


class SimError(ValueError):
    """输入不合法或不满足仿真前提。"""


@dataclass(frozen=True)
class Config:
    rate_a: Fraction   # 入口 A 线速，Mbps
    rate_b: Fraction   # 入口 B 线速，Mbps
    rate_e: Fraction   # 出口线速，Mbps
    slots: int         # 共享缓冲槽数
    policy: str        # POLICY_*


@dataclass
class FrameSpec:
    fid: str
    port: int          # 0=A, 1=B
    row: int           # 该入口表格中的行号（从 1 开始，按填报顺序）
    t0: Fraction       # 首字节到达时刻，ms
    length: int        # 帧字节数
    crc_ok: bool       # CRC 是否正确


@dataclass
class Frame:
    spec: FrameSpec
    rate_in: Fraction
    hdr_end: Fraction
    rx_end: Fraction
    ready_cut: Fraction
    ready_saf: Fraction

    # 运行期状态
    admitted: bool = False
    dropped: bool = False
    result: str | None = None
    drop_kind: str | None = None
    drop_reason: str | None = None
    drop_time: Fraction | None = None
    victim_of: str | None = None
    crc_known: bool = False
    tx_start: Fraction | None = None
    tx_end: Fraction | None = None
    tx_duration: Fraction | None = None
    release_time: Fraction | None = None

    @property
    def fid(self) -> str:
        return self.spec.fid

    @property
    def t0(self) -> Fraction:
        return self.spec.t0

    @property
    def length(self) -> int:
        return self.spec.length

    @property
    def crc_ok(self) -> bool:
        return self.spec.crc_ok

    def ready_time(self, mode: str) -> Fraction:
        return self.ready_cut if mode == MODE_CUT else self.ready_saf


# --------------------------------------------------------------------------- #
# 输入解析与校验
# --------------------------------------------------------------------------- #

def _parse_rate(value: Any, name: str) -> Fraction:
    if isinstance(value, bool):
        raise SimError(f"{name}速率不能是布尔值")
    try:
        r = Fraction(str(value).strip())
    except (ValueError, ArithmeticError):
        raise SimError(f"{name}速率「{value}」不是合法数字（单位：Mbps）") from None
    if r <= 0:
        raise SimError(f"{name}速率必须大于 0（当前 {value}）")
    if r > Fraction(10_000_000):
        raise SimError(f"{name}速率过大，请确认单位是 Mbps（当前 {value}）")
    return r


def _parse_slots(value: Any) -> int:
    if isinstance(value, bool):
        raise SimError("缓冲槽数必须是正整数")
    if isinstance(value, int):
        n = value
    else:
        try:
            q = Fraction(str(value).strip())
        except (ValueError, ArithmeticError):
            raise SimError(f"缓冲槽数「{value}」不是合法整数") from None
        if q.denominator != 1:
            raise SimError(f"缓冲槽数必须是正整数（当前 {value}）")
        n = q.numerator
    if n < 1:
        raise SimError("共享缓冲槽数至少为 1")
    if n > 10000:
        raise SimError("共享缓冲槽数过大（上限 10000）")
    return n


def _parse_t_ms(value: Any, fid: str) -> Fraction:
    if isinstance(value, bool):
        raise SimError(f"帧 {fid} 的到达时刻不能是布尔值")
    try:
        t = Fraction(str(value).strip())
    except (ValueError, ArithmeticError):
        raise SimError(f"帧 {fid} 的到达时刻「{value}」不是合法数字（单位 ms）") from None
    if t < 0:
        raise SimError(f"帧 {fid} 的到达时刻不能为负（当前 {value} ms）")
    if t > Fraction(10_000_000):
        raise SimError(f"帧 {fid} 的到达时刻过大，请确认单位是 ms")
    return t


def _parse_length(value: Any, fid: str) -> int:
    if isinstance(value, bool):
        raise SimError(f"帧 {fid} 的字节数不能是布尔值")
    if isinstance(value, int):
        n = value
    else:
        try:
            q = Fraction(str(value).strip())
        except (ValueError, ArithmeticError):
            raise SimError(f"帧 {fid} 的字节数「{value}」不是合法整数") from None
        if q.denominator != 1:
            raise SimError(f"帧 {fid} 的字节数必须是整数（当前 {value}）")
        n = q.numerator
    if n < HEADER_BYTES:
        raise SimError(
            f"帧 {fid} 的长度 {n} 字节小于帧头 {HEADER_BYTES} 字节；"
            "本演练按 14 字节帧头计时，请填写不小于 14 的帧长"
        )
    if n > 1_000_000:
        raise SimError(f"帧 {fid} 的长度过大（上限 1,000,000 字节）")
    return n


def _parse_crc(value: Any, fid: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return bool(value)
    s = str(value).strip().lower()
    if s in ("true", "1", "yes", "ok", "good", "correct", "valid", "正确", "对", "是"):
        return True
    if s in ("false", "0", "no", "bad", "error", "err", "fail", "invalid", "错误", "错", "否"):
        return False
    raise SimError(f"帧 {fid} 的 CRC 取值「{value}」无法识别（应为 正确/错误）")


def _parse_port(value: Any, fid: str) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        if value in (0, 1):
            return value
    s = str(value).strip().upper()
    if s in ("A", "0", "IN-A", "INA", "入口A", "入线A", "甲"):
        return 0
    if s in ("B", "1", "IN-B", "INB", "入口B", "入线B", "乙"):
        return 1
    raise SimError(f"帧 {fid} 的入口「{value}」无法识别（应为 A 或 B）")


def parse_payload(payload: dict[str, Any]) -> tuple[Config, list[FrameSpec]]:
    """把网页/API 的 JSON 输入解析为 Config + FrameSpec 列表，并做前置校验。"""
    if not isinstance(payload, dict):
        raise SimError("请求体必须是 JSON 对象")

    rates = payload.get("rates")
    if not isinstance(rates, dict):
        raise SimError("缺少 rates（需包含 a、b、e 三个速率，单位 Mbps）")
    rate_a = _parse_rate(rates.get("a"), "入口 A")
    rate_b = _parse_rate(rates.get("b"), "入口 B")
    rate_e = _parse_rate(rates.get("e"), "出线")

    slots = _parse_slots(payload.get("slots", 4))

    policy = str(payload.get("policy", POLICY_DROP_NEW)).strip()
    if policy not in (POLICY_DROP_NEW, POLICY_EVICT_OLD):
        raise SimError(
            f"满槽策略「{policy}」无法识别，应为 {POLICY_DROP_NEW} 或 {POLICY_EVICT_OLD}"
        )

    raw_frames = payload.get("frames")
    if not isinstance(raw_frames, list) or not raw_frames:
        raise SimError("至少需要填写一帧（两个入口的帧都可以）")
    if len(raw_frames) > 400:
        raise SimError("单次演练最多 400 帧")

    specs: list[FrameSpec] = []
    counters = {0: 0, 1: 0}
    for idx, rf in enumerate(raw_frames, start=1):
        if not isinstance(rf, dict):
            raise SimError(f"第 {idx} 帧不是对象")
        port = _parse_port(rf.get("port", rf.get("ingress", "A")), f"#{idx}")
        counters[port] += 1
        row = counters[port]
        fid = f"{PORT_LABELS[port]}{row}"
        t_val = rf.get("t_ms", rf.get("t", rf.get("arrival_ms", rf.get("arrival"))))
        if t_val is None:
            raise SimError(f"帧 {fid} 缺少到达时刻 t_ms")
        t0 = _parse_t_ms(t_val, fid)
        len_val = rf.get("length", rf.get("bytes", rf.get("len", rf.get("size"))))
        if len_val is None:
            raise SimError(f"帧 {fid} 缺少字节数 length")
        length = _parse_length(len_val, fid)
        crc_val = rf.get("crc")
        if crc_val is None:
            crc_val = rf.get("crc_ok", rf.get("crc_correct", rf.get("crc_ok_true")))
        if crc_val is None:
            raise SimError(f"帧 {fid} 缺少 CRC 正确性标记 crc")
        crc_ok = _parse_crc(crc_val, fid)
        specs.append(FrameSpec(fid, port, row, t0, length, crc_ok))

    cfg = Config(rate_a, rate_b, rate_e, slots, policy)
    check_overlap_with_rates(specs, cfg)
    return cfg, specs


def fmt_ms(t: Fraction) -> str:
    """把 Fraction 毫秒格式化为可读字符串（错误提示用）。"""
    s = f"{float(t):.6f}".rstrip("0").rstrip(".")
    return s if s else "0"


def fmt_exact(t: Fraction, digits: int = 12) -> str:
    """把 Fraction 毫秒格式化为精确的十进制字符串（四舍五入到 ``digits`` 位后去尾零）。

    与 ``fmt_ms``/序列化的 6 位小数读数不同，这里保留最多 12 位小数，用于网页上
    区分“真正同刻”与“四舍五入到 6 位后读数相同”的两个事件；是否真同刻一律以
    ``Fraction`` 相等（序列化中的 ``group``/``time_frac`` 键）为准。
    """
    if t is None:
        return "—"
    neg = t < 0
    t = abs(t)
    whole, rem = divmod(t.numerator, t.denominator)
    if rem == 0:
        return ("-" if neg else "") + str(whole)
    scale = 10 ** digits
    scaled_q, scaled_r = divmod(t.numerator * scale, t.denominator)
    if scaled_r * 2 >= t.denominator:  # 四舍五入
        scaled_q += 1
    int_part, frac_part = divmod(scaled_q, scale)
    frac_text = str(frac_part).zfill(digits).rstrip("0")
    text = str(int_part) + ("." + frac_text if frac_text else "")
    return ("-" + text) if neg else text


def check_overlap_with_rates(specs: list[FrameSpec], cfg: Config) -> None:
    by_port: dict[int, list[FrameSpec]] = {0: [], 1: []}
    for s in specs:
        by_port[s.port].append(s)
    for port, lst in by_port.items():
        rate_in = cfg.rate_a if port == 0 else cfg.rate_b
        prev: FrameSpec | None = None
        for s in sorted(lst, key=lambda x: (x.t0, x.row)):
            if prev is not None:
                prev_rx_end = prev.t0 + Fraction(prev.length * 8) / (rate_in * 1000)
                if s.t0 < prev_rx_end:
                    raise SimError(
                        f"入口 {PORT_LABELS[port]} 的帧 {prev.fid} 与 {s.fid} "
                        f"接收时段重叠：{prev.fid} 首字节到达于 {fmt_ms(prev.t0)} ms，"
                        f"按入口速率 {rate_in} Mbps、帧长 {prev.length} 字节，"
                        f"整帧收齐于 {fmt_ms(prev_rx_end)} ms；而 {s.fid} 的首字节 "
                        f"已于 {fmt_ms(s.t0)} ms 到达。同口来帧互不重叠，请错开到达"
                        "时刻或调高该入口速率。"
                    )
            prev = s


# --------------------------------------------------------------------------- #
# 仿真
# --------------------------------------------------------------------------- #

def build_frames(specs: list[FrameSpec], cfg: Config) -> list[Frame]:
    frames: list[Frame] = []
    for sp in specs:
        rate_in = cfg.rate_a if sp.port == 0 else cfg.rate_b
        rx_dur = Fraction(sp.length * 8) / (rate_in * 1000)          # ms
        hdr_dur = Fraction(HEADER_BYTES * 8) / (rate_in * 1000)   # ms
        frames.append(Frame(
            spec=sp,
            rate_in=rate_in,
            hdr_end=sp.t0 + hdr_dur,
            rx_end=sp.t0 + rx_dur,
            ready_cut=sp.t0 + hdr_dur,
            ready_saf=sp.t0 + rx_dur,
        ))
    return frames


def simulate(specs: list[FrameSpec], cfg: Config, mode: str) -> dict[str, Any]:
    """跑单个模式，返回含逐帧结果、槽位曲线与汇总的 dict（时间仍为 Fraction）。"""
    if mode not in (MODE_SAF, MODE_CUT):
        raise SimError(f"未知模式 {mode!r}")
    frames = build_frames(specs, cfg)
    by_id = {f.fid: f for f in frames}

    heap: list[tuple[Fraction, int, int, str, str]] = []
    tick = itertools.count()

    def schedule(t: Fraction, phase: int, kind: str, fid: str) -> None:
        heapq.heappush(heap, (t, phase, next(tick), kind, fid))

    # 预排事件：到达（相位最晚）、整帧收齐 CRC、直通帧头收齐
    for f in frames:
        schedule(f.t0, PHASE_ARRIVE, "arrive", f.fid)
    for f in frames:
        schedule(f.rx_end, PHASE_RX_DONE, "rx_done", f.fid)
    if mode == MODE_CUT:
        for f in frames:
            schedule(f.hdr_end, PHASE_READY, "ready", f.fid)

    used = 0
    occupied: set[str] = set()
    peak_slots = 0
    # (时刻 ms, 当时占用槽数)；每次占用数变化都记一条，同刻多条按处理顺序排列
    occupancy: list[tuple[Fraction, int]] = [(Fraction(0), 0)]

    # 精确事件时间线：每条记录保存 Fraction 时刻与真实处理序号，
    # 供网页核对“到达 / 释槽 / 开传”的先后，以及区分真同刻与舍入同读。
    timeline: list[dict[str, Any]] = []

    def log_event(kind: str, t: Fraction, fid: str | None = None,
                  detail: str | None = None, **extra: Any) -> None:
        timeline.append({
            "seq": len(timeline) + 1,
            "kind": kind,
            "t": t,
            "fid": fid,
            "detail": detail,
            "slots_after": used,
            **extra,
        })

    def record_occupancy(t: Fraction) -> None:
        nonlocal peak_slots
        occupancy.append((t, used))
        if used > peak_slots:
            peak_slots = used

    def release_slot(f: Frame, t: Fraction) -> None:
        nonlocal used
        if f.fid in occupied:
            occupied.discard(f.fid)
            used -= 1
            f.release_time = t
            record_occupancy(t)

    def drop_frame(f: Frame, t: Fraction, result: str, reason: str) -> None:
        f.dropped = True
        f.result = result
        f.drop_kind = result
        f.drop_reason = reason
        f.drop_time = t
        release_slot(f, t)

    egress_current: str | None = None

    def pick_eviction_victim() -> Frame | None:
        candidates = [
            by_id[fid] for fid in occupied
            if by_id[fid].tx_start is None and not by_id[fid].dropped
        ]
        if not candidates:
            return None
        # “旧帧”= 首字节到达最早；同刻按入口 A 先于 B、再按行号
        return min(candidates, key=lambda f: (f.t0, f.spec.port, f.spec.row))

    def pump(t: Fraction) -> None:
        """出口空闲时，按可发时刻先后启动所有已就绪帧（每次最多启动一帧）。"""
        nonlocal egress_current
        while egress_current is None:
            candidates = [
                f for f in frames
                if f.admitted and not f.dropped and f.tx_start is None
                and f.ready_time(mode) <= t
            ]
            if not candidates:
                break
            f = min(
                candidates,
                key=lambda x: (x.ready_time(mode), x.t0, x.spec.port, x.spec.row),
            )
            dur = Fraction(f.length * 8) / (cfg.rate_e * 1000)  # 出口连续发完
            f.tx_start = t
            f.tx_duration = dur
            f.tx_end = t + dur
            egress_current = f.fid
            schedule(f.tx_end, PHASE_TX_DONE, "tx_done", f.fid)
            log_event(
                TL_TX_START, t, f.fid,
                detail=(
                    f"出口空闲，按原就绪顺序（可发时刻 {fmt_exact(f.ready_time(mode))} ms）"
                    f"开传 {f.fid}：{fmt_exact(t)} → {fmt_exact(f.tx_end)} ms，"
                    f"连续占线 {fmt_exact(dur)} ms（{f.length} 字节 @ {cfg.rate_e} Mbps）；"
                    "开传后该帧不可再被同刻新帧抢占"
                ),
                ready_time=f.ready_time(mode),
            )

    def handle_tx_done(f: Frame, t: Fraction) -> None:
        nonlocal egress_current
        if egress_current != f.fid or f.tx_end != t:
            return  # 防御性：过期事件忽略
        egress_current = None
        f.tx_end = t
        release_slot(f, t)
        if f.crc_ok:
            f.result = ST_DELIVERED
        elif f.crc_known:
            # CRC 已在收齐时确认为坏
            f.result = ST_BAD_RX_DROP
        else:
            # 出口比入口快：帧已发完但整帧尚未收齐、CRC 未知；
            # 等 rx_done 事件再盖最终结论。
            f.result = "bad_pending_crc"
        log_event(
            TL_TX_DONE, t, f.fid,
            detail=(
                f"{f.fid} 出口发送完成（{fmt_exact((f.tx_start or t))} → {fmt_exact(t)} ms），"
                "先释放出口服务器，再释放该帧占用的 1 个共享槽；"
                + ("CRC 正确，记为好帧送达" if f.result == ST_DELIVERED
                   else "CRC 已确认为坏，记为坏帧已发完·接收端丢弃" if f.result == ST_BAD_RX_DROP
                   else "发送先于整帧收齐，CRC 后知，结论待收齐事件补盖")
            ),
            status=f.result, crc_ok=f.crc_ok,
        )

    def handle_rx_done(f: Frame, t: Fraction) -> None:
        if not f.admitted or f.dropped:
            return  # 已被抢占丢弃，收齐事件作废
        f.crc_known = True
        if f.crc_ok:
            log_event(
                TL_RX_DONE, t, f.fid, crc_ok=True,
                detail=f"{f.fid} 整帧收齐（{fmt_exact(t)} ms），CRC 正确；"
                       f"可发时刻 {fmt_exact(f.ready_time(mode))}，交调度按就绪顺序开传",
            )
            return
        # 坏帧
        if f.tx_start is None:
            drop_frame(
                f, t, ST_BAD_PRE_DROP,
                "CRC 校验失败：整帧收齐后确认是坏帧，且尚未开传，立即丢弃并释放槽位",
            )
            log_event(
                TL_RX_DONE, t, f.fid, crc_ok=False, status=ST_BAD_PRE_DROP,
                detail=f"{f.fid} 整帧收齐，CRC 错误且尚未开传 → 立即丢弃并释放槽位（不进入开传）",
            )
            log_event(
                TL_DROP, t, f.fid, kind_code=ST_BAD_PRE_DROP, crc_ok=False,
                detail=f"{f.fid} 坏帧收齐即弃，槽位已释放（当前占用 {used}/{cfg.slots}）",
            )
        elif f.result == "bad_pending_crc":
            # 出口已经发完，当时 CRC 还不知道
            f.result = ST_BAD_RX_DROP
            log_event(
                TL_RX_DONE, t, f.fid, crc_ok=False, status=ST_BAD_RX_DROP,
                detail=f"{f.fid} 整帧收齐，CRC 错误；但出口已发完（CRC 后知），"
                       "补记「坏帧已发完·接收端丢弃」",
            )
        else:
            # 若正在发送（result 仍是发送中态），tx_done 处理会盖成接收端丢弃
            log_event(
                TL_RX_DONE, t, f.fid, crc_ok=False,
                detail=f"{f.fid} 整帧收齐，CRC 错误；该帧已开传，按非抢占规则不中止，"
                       "继续按出口线速发完，由接收端丢弃",
            )

    def handle_arrive(f: Frame, t: Fraction) -> None:
        nonlocal used
        if used < cfg.slots:
            f.admitted = True
            occupied.add(f.fid)
            used += 1
            record_occupancy(t)
            log_event(
                TL_ARRIVE, t, f.fid, admitted=True,
                detail=f"{f.fid} 首字节到达（精确 {fmt_exact(t)} ms），槽位未满，"
                       f"准入并占 1 槽（{used}/{cfg.slots}）",
            )
            return

        # 槽满
        if cfg.policy == POLICY_DROP_NEW:
            drop_frame(
                f, t, ST_FULL_NEW,
                f"共享缓冲槽已满（{used}/{cfg.slots}），按「丢新帧」策略丢弃 "
                f"{f.fid}（首字节到达 {fmt_ms(t)} ms）",
            )
            log_event(
                TL_ARRIVE, t, f.fid, admitted=False, status=ST_FULL_NEW,
                detail=f"{f.fid} 首字节到达恰逢槽满（{used}/{cfg.slots}）；"
                       "按「丢新帧」策略直接丢弃，不占用槽位",
            )
            log_event(
                TL_DROP, t, f.fid, kind_code=ST_FULL_NEW,
                detail=f"{f.fid} 槽满丢新（尾丢弃）",
            )
            return

        victim = pick_eviction_victim()
        if victim is None:
            drop_frame(
                f, t, ST_FULL_NEW,
                f"共享缓冲槽已满（{used}/{cfg.slots}），但所有在槽帧都已开传，"
                "没有可抢占的未开传旧帧，只能丢弃新到帧 " + f.fid,
            )
            log_event(
                TL_ARRIVE, t, f.fid, admitted=False, status=ST_FULL_NEW,
                detail=f"{f.fid} 首字节到达时槽满（{used}/{cfg.slots}），且在槽帧均已开传；"
                       "抢占策略下无可抢占旧帧，仍丢弃新帧",
            )
            log_event(
                TL_DROP, t, f.fid, kind_code=ST_FULL_NEW,
                detail=f"{f.fid} 无未开传旧帧可抢占 → 槽满丢新",
            )
            return

        drop_frame(
            victim, t, ST_EVICTED,
            f"槽满（{cfg.slots} 槽全占），按「抢占旧帧」策略丢弃最旧的未开传帧 "
            f"{victim.fid}（其首字节于 {fmt_ms(victim.t0)} ms 到达），"
            f"腾出 1 槽接收新帧 {f.fid}",
        )
        victim.victim_of = f.fid
        log_event(
            TL_DROP, t, victim.fid, kind_code=ST_EVICTED, victim_of=f.fid,
            detail=f"槽满（{cfg.slots} 槽全占），「抢占旧帧」丢弃最旧的未开传帧 "
                   f"{victim.fid}（首字节 {fmt_exact(victim.t0)} ms，可发时刻 "
                   f"{fmt_exact(victim.ready_time(mode))} ms），释放其槽位",
        )
        f.admitted = True
        occupied.add(f.fid)
        used += 1
        record_occupancy(t)
        log_event(
            TL_ARRIVE, t, f.fid, admitted=True, evicted=victim.fid,
            detail=f"{f.fid} 首字节到达，复用 {victim.fid} 刚被抢占腾出的槽准入"
                   f"（{used}/{cfg.slots}）",
        )

    # ---------------- 事件主循环：同一时刻成批处理，相位顺序固定 ----------
    # 同刻先后（修复点）：
    #   1) tx_done  —— 发完的帧先释放出口与槽；
    #   2) rx_done  —— 对收齐的帧判 CRC，未开传的坏帧立即弃帧释槽；
    #   3) pump     —— 出口空闲时按原就绪顺序开传（先把该开传的旧帧置为
    #                  已开传，使其不再可能被同刻新帧抢占）；
    #   4) arrive   —— 新帧最后按所选满槽策略准入/丢新/抢占。
    # 若把 pump 放到整批之后（旧实现），同刻到达的新帧会先于旧帧开传被处理，
    # 抢占策略下会把“本应先开传”的旧帧挤掉。
    while heap:
        t = heap[0][0]
        batch: list[tuple[Fraction, int, int, str, str]] = []
        while heap and heap[0][0] == t:
            batch.append(heapq.heappop(heap))

        tx_batch = [e for e in batch if e[3] == "tx_done"]
        rx_batch = [e for e in batch if e[3] == "rx_done"]
        arrive_batch = [e for e in batch if e[3] == "arrive"]
        # kind == "ready"（直通帧头收齐）本身无动作，其作用是把循环唤醒到
        # 帧头收齐时刻；pump 的就绪判定用 ready_time <= t，故不会漏开传。

        for _t, _phase, _seq, _kind, fid in tx_batch:
            handle_tx_done(by_id[fid], t)
        for _t, _phase, _seq, _kind, fid in rx_batch:
            handle_rx_done(by_id[fid], t)
        pump(t)
        for _t, _phase, _seq, _kind, fid in arrive_batch:
            handle_arrive(by_id[fid], t)

    return {
        "mode": mode,
        "frames": frames,
        "occupancy": occupancy,
        "peak_slots": peak_slots,
        "timeline": timeline,
    }


# --------------------------------------------------------------------------- #
# 序列化与汇总
# --------------------------------------------------------------------------- #

def _num(t: Fraction | None) -> float | None:
    if t is None:
        return None
    return round(float(t), 6)


def _frame_row(f: Frame) -> dict[str, Any]:
    return {
        "fid": f.fid,
        "port": PORT_LABELS[f.spec.port],
        "port_index": f.spec.port,
        "row": f.spec.row,
        "t0_ms": _num(f.t0),
        "length": f.length,
        "crc_ok": f.crc_ok,
        "rate_in_mbps": float(f.rate_in),
        "hdr_end_ms": _num(f.hdr_end),
        "rx_end_ms": _num(f.rx_end),
        "tx_start_ms": _num(f.tx_start),
        "tx_end_ms": _num(f.tx_end),
        "tx_duration_ms": _num(f.tx_duration),
        "drop_time_ms": _num(f.drop_time),
        "release_time_ms": _num(f.release_time),
        "status": f.result,
        "status_label": STATUS_LABELS.get(f.result or "", f.result or ""),
        "drop_kind": f.drop_kind,
        "drop_reason": f.drop_reason,
        "victim_of": f.victim_of,
        "crc_known": f.crc_known,
        "started": f.tx_start is not None,
    }


def _timeline_row(e: dict[str, Any]) -> dict[str, Any]:
    t: Fraction = e["t"]
    frac_key = f"{t.numerator}/{t.denominator}"
    status = e.get("status")
    return {
        "seq": e["seq"],
        "kind": e["kind"],
        "kind_label": TIMELINE_KIND_LABELS.get(e["kind"], e["kind"]),
        "time_ms": _num(t),
        "time_text": fmt_exact(t, 12),
        "time_frac": frac_key,
        # 精确同刻分组键：两个事件 group 相同即 Fraction 严格相等（真同刻）
        "group": frac_key,
        "fid": e.get("fid"),
        "detail": e.get("detail"),
        "slots_after": e.get("slots_after"),
        "crc_ok": e.get("crc_ok"),
        "status": status,
        "status_label": STATUS_LABELS.get(status or "", status or "") if status else None,
        "victim_of": e.get("victim_of"),
        "evicted_fid": e.get("evicted"),
        "admitted": e.get("admitted"),
    }


def serialize_result(sim: dict[str, Any], cfg: Config) -> dict[str, Any]:
    mode = sim["mode"]
    frames: list[Frame] = sim["frames"]

    rows: list[dict[str, Any]] = []
    for f in frames:
        row = _frame_row(f)
        if f.tx_start is not None:
            row["start_delay_ms"] = _num(f.tx_start - f.t0)
            row["queue_wait_ms"] = _num(f.tx_start - f.ready_time(mode))
            row["ready_ms"] = _num(f.ready_time(mode))
        else:
            row["start_delay_ms"] = None
            row["queue_wait_ms"] = None
            row["ready_ms"] = _num(f.ready_time(mode))
        rows.append(row)

    def ids_with(status: str) -> list[str]:
        return [f.fid for f in frames if f.result == status]

    delivered = [f for f in frames if f.result == ST_DELIVERED]
    bad_rx = [f for f in frames if f.result == ST_BAD_RX_DROP]
    bad_pre = [f for f in frames if f.result == ST_BAD_PRE_DROP]
    full_new = [f for f in frames if f.result == ST_FULL_NEW]
    evicted = [f for f in frames if f.result == ST_EVICTED]
    good_squeezed = [
        f for f in frames
        if f.crc_ok and f.result in (ST_FULL_NEW, ST_EVICTED)
    ]

    bad_occupy = sum((f.tx_duration or Fraction(0) for f in bad_rx), Fraction(0))
    egress_busy = sum((f.tx_duration or Fraction(0) for f in frames if f.tx_start is not None), Fraction(0))
    tx_frames = [f for f in frames if f.tx_end is not None]
    first_start = min((f.tx_start for f in tx_frames), default=None)
    last_end = max((f.tx_end for f in tx_frames), default=None)
    start_delays = [f.tx_start - f.t0 for f in delivered if f.tx_start is not None]

    occupancy_points = [[_num(t), c] for t, c in sim["occupancy"]]

    summary = {
        "mode": mode,
        "mode_label": MODE_LABELS[mode],
        "mode_short": MODE_SHORT[mode],
        "total": len(frames),
        "admitted": sum(1 for f in frames if f.admitted),
        "delivered_good": len(delivered),
        "bad_after_tx_receiver_drop": len(bad_rx),
        "bad_pre_tx_dropped": len(bad_pre),
        "dropped_full_new": len(full_new),
        "evicted_old": len(evicted),
        "good_squeezed": len(good_squeezed),
        "good_squeezed_ids": [f.fid for f in good_squeezed],
        "bad_after_tx_ids": [f.fid for f in bad_rx],
        "bad_pre_ids": [f.fid for f in bad_pre],
        "full_new_ids": ids_with(ST_FULL_NEW),
        "evicted_ids": ids_with(ST_EVICTED),
        "peak_slots": sim["peak_slots"],
        "slots": cfg.slots,
        "bad_egress_occupy_ms": _num(bad_occupy) or 0.0,
        "bad_egress_max_ms": _num(max((f.tx_duration for f in bad_rx), default=Fraction(0))) or 0.0,
        "egress_busy_ms": _num(egress_busy) or 0.0,
        "first_tx_start_ms": _num(first_start),
        "last_tx_end_ms": _num(last_end),
        "makespan_ms": _num(last_end - first_start) if (first_start is not None and last_end is not None) else None,
        "avg_start_delay_ms": _num(sum(start_delays, Fraction(0)) / len(start_delays)) if start_delays else None,
        "bad_occupancy": [
            {
                "fid": f.fid,
                "start_ms": _num(f.tx_start),
                "end_ms": _num(f.tx_end),
                "duration_ms": _num(f.tx_duration),
                "length": f.length,
                "port": PORT_LABELS[f.spec.port],
            }
            for f in sorted(bad_rx, key=lambda x: x.tx_start or Fraction(0))
        ],
    }

    return {"mode": mode, "mode_label": MODE_LABELS[mode], "frames": rows,
            "occupancy": occupancy_points,
            "timeline": [_timeline_row(e) for e in sim["timeline"]],
            "summary": summary}


def run_payload(payload: dict[str, Any]) -> dict[str, Any]:
    cfg, specs = parse_payload(payload)
    check_overlap_with_rates(specs, cfg)

    results = {}
    for mode in (MODE_SAF, MODE_CUT):
        sim = simulate(specs, cfg, mode)
        results[mode] = serialize_result(sim, cfg)

    echo = {
        "rates": {
            "a": float(cfg.rate_a),
            "b": float(cfg.rate_b),
            "e": float(cfg.rate_e),
        },
        "slots": cfg.slots,
        "policy": cfg.policy,
        "policy_label": POLICY_LABELS[cfg.policy],
        "frames": [
            {"fid": s.fid, "port": PORT_LABELS[s.port], "row": s.row,
             "t_ms": float(s.t0), "length": s.length, "crc_ok": s.crc_ok}
            for s in sorted(specs, key=lambda s: (s.port, s.row))
        ],
    }
    return {"input": echo, "results": results}


# 供脚本/测试直接调用的便捷入口
def run_modes(specs: list[FrameSpec], cfg: Config) -> dict[str, dict[str, Any]]:
    return {m: serialize_result(simulate(specs, cfg, m), cfg) for m in (MODE_SAF, MODE_CUT)}
