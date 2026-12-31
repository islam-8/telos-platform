"""PHY service: owns the SDR. Publishes calibrated spectrum frames, link probe results and device health."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import numpy as np

from telos import models as m
from telos.bus.topics import T
from telos.dsp import channelizer, ofdm
from telos.dsp import signals as sig
from telos.dsp.calibration import RxCalibration, estimate_tone
from telos.dsp.channel import FadingChannel, apply_cfo
from telos.dsp.spectrum import SpectrumAnalyzer, SpectrumResult, downsample_psd
from telos.hal.base import RxSettings, SdrDevice, SdrError, StreamError, TxNotSupported
from telos.safety import TxDenied, TxInterlock
from telos.services.base import Ctx, Service
from telos.sim.scenario import ScenarioEngine

BEACON_SEARCH_HZ = 60e3
BEACON_MIN_SNR_DB = 12.0


class PhyService(Service):
    name = "phy"

    def __init__(self, ctx: Ctx, device: SdrDevice, interlock: TxInterlock, scenario: ScenarioEngine | None = None) -> None:
        super().__init__(ctx)
        cfg = ctx.cfg
        pc = cfg.phy
        self.device, self.interlock, self.scenario = device, interlock, scenario
        self.plan = pc.plan()
        cal_file = Path(pc.calibration_file) if pc.calibration_file else None
        self.cal = RxCalibration.load(cal_file) if cal_file and cal_file.is_file() else RxCalibration()
        self.analyzer = SpectrumAnalyzer(self.plan, pc.nfft, pc.dbfs_to_dbm, pc.interference_threshold_db)
        self.active_channel = pc.initial_channel
        self.ppm_applied = self.cal.ppm if self.cal.ppm else pc.ppm
        self.gain_db = pc.gain_db
        self.emulated = not cfg.hardware
        self.n_block = (int(pc.block_s * pc.sample_rate) // pc.nfft) * pc.nfft
        self.inbox = ctx.bus.inbox(T.action("phy"))
        seed = cfg.scenario.seed
        self.rng = np.random.default_rng(seed + 101)
        self.fading = FadingChannel(
            self.plan.link_fs, cfg.link.fading_profile, cfg.link.doppler_hz, cfg.link.rician_k_db, np.random.default_rng(seed + 7)
        )
        self._shadow_db = 0.0
        self._last_t: float | None = None
        self.connected = False
        self._fail_ticks = 0
        self.read_errors = 0
        self.tx_bursts = 0

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        pc = self.ctx.cfg.phy
        self.device.open()
        try:
            self.device.configure(RxSettings(pc.center_hz, pc.sample_rate, pc.gain_db, self.ppm_applied, pc.device.antenna))
        except BaseException:
            self.device.close()  # do not leave a half-configured radio claimed by this process
            raise
        self.connected = True
        self.log.info("PHY up on %s (%.3f MHz, %.2f MS/s, %d channels)", self.device.describe, pc.center_hz / 1e6, pc.sample_rate / 1e6, self.plan.count)

    def stop(self) -> None:
        self.device.close()

    # ------------------------------------------------------------------ control plane
    def _apply_actions(self, now: float) -> None:
        for _topic, a in self.inbox.drain():
            if self.expired(a, now):
                self.ack(a, False, "expired")
            elif a.command == "set_channel":
                ch = a.params.get("channel")
                allowed = self.ctx.cfg.phy.allowed_channels
                if isinstance(ch, int) and 0 <= ch < self.plan.count and (allowed is None or ch in allowed):
                    self.active_channel = ch
                    self.ack(a, True, f"active channel -> {ch} ({self.plan.channel_hz(ch) / 1e6:.3f} MHz)")
                else:
                    self.ack(a, False, f"invalid channel {ch!r}")
            elif a.command == "set_ppm":
                try:
                    ppm = float(a.params["ppm"])
                    self.device.set_ppm(ppm)
                    self.ppm_applied = ppm
                    self.ack(a, True, f"oscillator correction -> {ppm:+.2f} ppm")
                except (KeyError, ValueError, SdrError) as exc:
                    self.ack(a, False, str(exc))
            else:
                self.ack(a, False, f"unsupported command {a.command!r}")

    def _reopen(self) -> None:
        try:
            s = self.device.settings
            self.device.close()
            self.device.open()
            self.device.configure(s)
            self.log.info("SDR re-opened")
        except Exception as exc:
            self.log.warning("SDR reopen failed: %s", exc)

    # ------------------------------------------------------------------ measurement
    def _rsl_dbm(self, t: float, dt: float) -> float:
        link = self.ctx.cfg.link
        a = float(np.exp(-dt / max(link.shadowing_tau_s, 1e-3)))
        self._shadow_db = a * self._shadow_db + float(np.sqrt(1 - a * a)) * link.shadowing_sigma_db * float(self.rng.standard_normal())
        block = self.scenario.blockage_db(t) if self.scenario else 0.0
        return link.rsl_dbm + self._shadow_db - block

    def _beacon(self, iq: np.ndarray, res: SpectrumResult, offset_db: float) -> tuple[float | None, float | None]:
        ref = self.ctx.cfg.phy.reference_beacon_hz
        if ref is None:
            return None, None
        centre = self.device.settings.center_hz or self.plan.center_hz
        expected = ref - centre
        try:
            f_meas, p_dbfs = estimate_tone(iq, self.plan.sample_rate, expected, BEACON_SEARCH_HZ)
        except ValueError:
            return None, None
        tone_dbm = p_dbfs + offset_db
        if tone_dbm - (res.noise_density_dbm_hz + 30.0) < BEACON_MIN_SNR_DB:  # no usable lock
            return None, tone_dbm
        return float((expected - f_meas) / centre * 1e6), float(tone_dbm)

    def _current_mcs(self) -> int:
        link: m.LinkReport | None = self.ctx.state.latest(T.LINK)
        return link.mcs if link is not None else self.ctx.cfg.ran.initial_mcs

    def _probe_emulated(self, iq: np.ndarray, res: SpectrumResult, now: float, t: float, dt: float, offset_db: float) -> m.ProbeReport | None:
        cfg = self.ctx.cfg
        pcfg = cfg.phy.probe
        plan, ch, mcs = self.plan, self.active_channel, self._current_mcs()
        rsl = self._rsl_dbm(t, dt)
        chan_stat = res.channels[ch]
        fading_db = self.fading.power_gain_db(t, 0.05)
        sinr_true = rsl + fading_db - chan_stat.power_dbm
        self.ctx.bus.publish(
            T.TRUTH,
            m.EmuTruth(ts=now, channel=ch, sinr_db=float(sinr_true), rsl_dbm=float(rsl), interference_dbm=float(chan_stat.power_dbm),
                       noise_dbm=float(chan_stat.noise_dbm), fading_db=float(fading_db)),
        )
        if not pcfg.enabled or pcfg.frames_per_tick == 0:
            return None
        chan_iq = channelizer.extract_channel(iq, plan, ch)
        guard = 60
        seg = ofdm.frame_samples(pcfg.payload_bytes, mcs) + 420
        n_frames = min(pcfg.frames_per_tick, max((len(chan_iq) - 2 * guard) // seg, 0))
        if n_frames == 0:
            return None
        p_sig = sig.dbm_to_power(rsl, offset_db)
        e_eff = (self.device.true_ppm_error(t) if hasattr(self.device, "true_ppm_error") else 0.0) - self.ppm_applied
        cfo = -self.plan.center_hz * e_eff * 1e-6
        ok = 0
        snrs: list[float] = []
        evms: list[float] = []
        cfos: list[float] = []
        bers: list[float] = []
        pows: list[float] = []
        for k in range(n_frames):
            payload = self.rng.bytes(pcfg.payload_bytes)
            frame = ofdm.build_frame(payload, mcs).astype(np.complex128) * np.sqrt(p_sig / ofdm.SAMPLE_POWER)
            faded = self.fading.apply(frame, plan.link_fs, t0=t + 0.02 * k)
            buf = np.zeros(seg, dtype=np.complex128)
            off = int(self.rng.integers(80, 300))
            buf[off : off + len(faded)] = faded
            buf = apply_cfo(buf, cfo, plan.link_fs, n0=k * seg)
            rx = buf + chan_iq[guard + k * seg : guard + (k + 1) * seg]
            r = ofdm.receive(rx, plan.link_fs)
            if r.ok and r.payload == payload:
                ok += 1
                for lst, v in ((evms, r.evm_db), (bers, r.ber_pre_fec)):
                    if v is not None:
                        lst.append(v)
            if r.snr_ltf_db is not None:
                snrs.append(r.snr_ltf_db)
            if r.cfo_hz is not None:
                cfos.append(r.cfo_hz)
            if r.rx_power is not None:
                pows.append(r.rx_power)
        return self._report(now, ch, mcs, n_frames, ok, snrs, evms, cfos, bers, pows, offset_db)

    def _probe_hardware(self, now: float, offset_db: float) -> m.ProbeReport | None:
        """Cabled TX->RX loopback probe. Requires an armed interlock and a TX-capable device."""
        cfg = self.ctx.cfg
        pcfg = cfg.phy.probe
        if not pcfg.enabled or pcfg.frames_per_tick == 0 or not self.device.info.tx_capable or not self.interlock.armed:
            return None
        plan, ch, mcs = self.plan, self.active_channel, self._current_mcs()
        ok = 0
        snrs: list[float] = []
        evms: list[float] = []
        cfos: list[float] = []
        bers: list[float] = []
        pows: list[float] = []
        frames_done = 0
        for _ in range(pcfg.frames_per_tick):
            payload = self.rng.bytes(pcfg.payload_bytes)
            frame = ofdm.build_frame(payload, mcs)
            wide = channelizer.upsample_baseband(frame, plan)
            burst_s = len(wide) / plan.sample_rate
            rx_len = (int((burst_s + 0.25) * plan.sample_rate) // 1024) * 1024
            err: list[Exception] = []

            def _tx(wide: np.ndarray = wide, err: list[Exception] = err) -> None:
                time.sleep(0.04)
                try:
                    self.device.transmit(
                        wide, plan.channel_hz(ch), plan.sample_rate, float(cfg.tx.gain_db or 0.0), plan.occupied_bw_hz
                    )
                    self.tx_bursts += 1
                except (TxDenied, TxNotSupported, SdrError) as exc:
                    err.append(exc)

            th = threading.Thread(target=_tx, daemon=True)
            th.start()
            try:
                rx_wide = self.cal.apply(self.device.read(rx_len, timeout_s=3.0))
            except StreamError as exc:
                th.join()
                self.log.warning("probe read failed: %s", exc)
                continue
            th.join()
            if err:
                self.log.warning("probe TX refused: %s", err[0])
                return None
            frames_done += 1
            r = ofdm.receive(channelizer.extract_channel(rx_wide, plan, ch), plan.link_fs)
            if r.ok and r.payload == payload:
                ok += 1
                for lst, v in ((evms, r.evm_db), (bers, r.ber_pre_fec)):
                    if v is not None:
                        lst.append(v)
            if r.snr_ltf_db is not None:
                snrs.append(r.snr_ltf_db)
            if r.cfo_hz is not None:
                cfos.append(r.cfo_hz)
            if r.rx_power is not None:
                pows.append(r.rx_power)
        if frames_done == 0:
            return None
        return self._report(now, ch, mcs, frames_done, ok, snrs, evms, cfos, bers, pows, offset_db)

    @staticmethod
    def _mean(v: list[float]) -> float | None:
        return float(np.mean(v)) if v else None

    def _report(self, now: float, ch: int, mcs: int, frames: int, ok: int, snrs: list[float], evms: list[float], cfos: list[float],
                bers: list[float], pows: list[float], offset_db: float) -> m.ProbeReport:
        pw = self._mean(pows)
        return m.ProbeReport(
            ts=now, channel=ch, mcs=mcs, frames=frames, ok=ok, fer=1.0 - ok / frames,
            snr_db=self._mean(snrs), evm_db=self._mean(evms), cfo_hz=self._mean(cfos), ber_pre_fec=self._mean(bers),
            rx_power_dbm=None if pw is None else float(10 * np.log10(pw) + offset_db), source="modem",
        )

    # ------------------------------------------------------------------ tick
    def tick(self, now: float) -> None:
        ctx = self.ctx
        t = ctx.rel(now)
        dt = t - self._last_t if self._last_t is not None else ctx.cfg.tick_s
        self._last_t = t
        self._apply_actions(now)
        try:
            iq = self.device.read(self.n_block, timeout_s=2.0, t_sim=t)
            if len(iq) != self.n_block:  # the back-end contract is exactly n samples; anything else lost data
                raise StreamError(f"short read: got {len(iq)} of {self.n_block} samples")
            if not np.isfinite(iq).all():
                raise StreamError("non-finite samples in the received block")
            self.connected = True
            self._fail_ticks = 0
        except (StreamError, SdrError) as exc:
            self.connected = False
            self._fail_ticks += 1
            self.read_errors += 1
            self.log.warning("SDR read failed (%d): %s", self._fail_ticks, exc)
            self._publish_health(now)
            if self._fail_ticks % 5 == 0:
                self._reopen()
            return
        iq = self.cal.apply(iq)
        pc = ctx.cfg.phy
        offset_db = self.cal.offset_db(self.gain_db, pc.dbfs_to_dbm)
        res = self.analyzer.analyze(iq, offset_db)
        ppm_est, beacon_dbm = self._beacon(iq, res, offset_db)
        psd = downsample_psd(res.psd_dbm, 256)
        df = self.plan.sample_rate / (len(psd))
        ctx.bus.publish(
            T.SPECTRUM,
            m.SpectrumFrame(
                ts=now, center_hz=self.device.settings.center_hz or self.plan.center_hz, sample_rate=self.plan.sample_rate,
                rbw_hz=self.analyzer.df, f0_offset_hz=-self.plan.sample_rate / 2, df_hz=df,
                psd_dbm=[round(float(v), 2) for v in psd], noise_density_dbm_hz=res.noise_density_dbm_hz, channels=res.channels,
                active_channel=self.active_channel, overflows=self.device.stats.overflows, ppm_est=ppm_est, beacon_dbm=beacon_dbm,
                device=self.device.describe, block_samples=len(iq),
            ),
        )
        probe = (
            self._probe_emulated(iq, res, now, t, dt, offset_db) if self.emulated else self._probe_hardware(now, offset_db)
        )
        if probe is not None:
            ctx.bus.publish(T.PROBE, probe)
        self._publish_health(now)

    def _publish_health(self, now: float) -> None:
        st = self.device.stats
        s = self.device.settings
        self.ctx.bus.publish(
            T.PHY_HEALTH,
            m.PhyHealth(
                ts=now, device=self.device.describe, driver=self.device.info.driver, mode=self.ctx.cfg.mode.value,
                connected=self.connected, sample_rate=s.sample_rate, center_hz=s.center_hz, gain_db=self.gain_db,
                ppm_applied=self.ppm_applied, reads=st.reads, overflows_total=st.overflows, read_errors_total=self.read_errors,
                tx_enabled=self.interlock.armed, tx_bursts=st.tx_bursts + self.tx_bursts, tx_denied=st.tx_denied + self.interlock.denied,
            ),
        )
