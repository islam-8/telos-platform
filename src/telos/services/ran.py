"""RAN service: link-state estimation, local OLLA link adaptation (with AI override), HARQ/BLER and 5G-core KPIs."""

from __future__ import annotations

from collections import deque

import numpy as np

from telos import models as m
from telos.bus.topics import T
from telos.dsp import ofdm
from telos.ran import nr_tables
from telos.ran.abstraction import default_model, phy_rate_bps
from telos.ran.amc import OllaAmc
from telos.ran.core5g import Core5gAdapter
from telos.services.base import Ctx, Service


class RanService(Service):
    name = "ran"

    def __init__(self, ctx: Ctx, core: Core5gAdapter | None = None) -> None:
        super().__init__(ctx)
        cfg = ctx.cfg
        self.model = default_model()
        self.fs = cfg.phy.channels.link_fs
        self.olla = OllaAmc(self.model, cfg.ran.bler_target, cfg.ran.olla_step_db, cfg.ran.initial_mcs)
        self.inbox = ctx.bus.inbox(T.SPECTRUM, T.PROBE, T.TRUTH, T.action("ran"))
        self.sinr_est: float | None = None
        self.rsl_est: float | None = None
        self.ai_mcs: int | None = None
        self.ai_expiry = -1.0
        self.fer_ewma: float | None = None
        self.recent_ok: deque[bool] = deque(maxlen=3)
        self._sp: m.SpectrumFrame | None = None
        self._truth: m.EmuTruth | None = None
        self.core = core
        self._last_core = -1e9
        self.mcs = cfg.ran.initial_mcs

    def _handle_action(self, action: m.Action, now: float) -> None:
        """Every action receives exactly one acknowledgement; invalid ones are refused, never partially applied."""
        if self.expired(action, now):
            self.ack(action, False, "expired")
        elif action.command != "set_mcs":
            self.ack(action, False, f"unsupported command {action.command!r}")
        else:
            mcs = action.params.get("mcs")
            if not isinstance(mcs, int) or isinstance(mcs, bool) or not 0 <= mcs < ofdm.N_MCS:
                self.ack(action, False, f"mcs must be an integer in 0..{ofdm.N_MCS - 1}")
            else:
                self.ai_mcs, self.ai_expiry = mcs, action.ts + action.ttl_s
                self.ack(action, True, f"mcs override {mcs}")

    def _collect_inputs(self, now: float) -> m.ProbeReport | None:
        probe: m.ProbeReport | None = None
        for topic, e in self.inbox.drain():
            if topic == T.SPECTRUM:
                self._sp = e
            elif topic == T.PROBE:
                probe = e
            elif topic == T.TRUTH:
                self._truth = e
            elif isinstance(e, m.Action):
                self._handle_action(e, now)
        return probe

    def _apply_probe(self, probe: m.ProbeReport) -> tuple[float | None, float | None]:
        """Feed ACK/NACK to the outer loop; return (SINR measurement, reported SNR) from the modem probe."""
        self.recent_ok.append(probe.ok > 0)
        for i in range(min(probe.frames, 16)):
            self.olla.feedback(i < probe.ok)
        if probe.frames:
            self.fer_ewma = probe.fer if self.fer_ewma is None else self.fer_ewma + 0.4 * (probe.fer - self.fer_ewma)
        if probe.snr_db is None:
            # preamble not even detected: below the demodulation threshold
            return (float(self.model.snr50[0]) - 4.0 if probe.frames > 0 else None), None
        if probe.rx_power_dbm is not None:
            snr_lin = 10 ** (probe.snr_db / 10)
            self.rsl_est = probe.rx_power_dbm - 10 * np.log10(1 + 1.25 / max(snr_lin, 1e-3))
        return probe.snr_db, probe.snr_db

    def _update_sinr(self, meas: float | None) -> float:
        if meas is not None:
            a = self.ctx.cfg.ran.estimate_alpha
            if self.sinr_est is not None and meas < self.sinr_est:
                a = max(a, 0.8)  # fast attack: react to a collapse quickly, recover with the configured smoothing
            self.sinr_est = meas if self.sinr_est is None else self.sinr_est + a * (meas - self.sinr_est)
        return self.sinr_est if self.sinr_est is not None else -10.0

    def _expected_bler(self, sinr: float) -> float:
        if self._truth is not None and not self.ctx.cfg.hardware:
            bler = float(self.model.bler(self._truth.sinr_db, self.mcs))
        else:
            model_bler = float(self.model.bler(sinr, self.mcs))
            bler = model_bler if self.fer_ewma is None else 0.5 * self.fer_ewma + 0.5 * model_bler
        return min(max(bler, 0.0), 1.0)

    def tick(self, now: float) -> None:
        cfg = self.ctx.cfg
        probe = self._collect_inputs(now)
        if self.core is not None and now - self._last_core >= cfg.ran.core5g.poll_s:
            self._last_core = now
            self.ctx.bus.publish(T.CORE5G, self.core.poll())
        sp = self._sp
        if sp is None:
            return
        ch = next((c for c in sp.channels if c.id == sp.active_channel), None)
        if ch is None:
            return
        meas, snr_probe = self._apply_probe(probe) if probe is not None else (None, None)
        if meas is None and self.rsl_est is not None:
            meas = self.rsl_est - ch.power_dbm  # fall back to the spectrum-based estimate
        if meas is None and self.rsl_est is None and sp.beacon_dbm is not None and probe is None:
            meas = sp.beacon_dbm - ch.power_dbm  # passive receive-only link quality from a beacon
        sinr = self._update_sinr(meas)

        local_mcs = self.olla.select(sinr)
        use_ai = self.ai_mcs is not None and now <= self.ai_expiry
        self.mcs = int(self.ai_mcs if use_ai else local_mcs)  # type: ignore[arg-type]
        bler = self._expected_bler(sinr)
        prof = self.model.harq_from_bler(bler, self.mcs, cfg.ran.harq_max_tx, 100)
        rate = phy_rate_bps(self.mcs, self.fs)
        self.ctx.bus.publish(
            T.LINK,
            m.LinkReport(
                ts=now, link_id="A", channel=sp.active_channel, mcs=self.mcs, cqi=nr_tables.cqi_for_mcs(self.mcs),
                sinr_db=float(sinr), snr_est_db=snr_probe, rsl_dbm=None if self.rsl_est is None else float(self.rsl_est),
                bler_target=cfg.ran.bler_target, bler_eff=bler, harq_mean_tx=prof.mean_tx, residual_loss=prof.residual_loss,
                phy_rate_bps=rate, capacity_bps=rate * cfg.ran.overhead * (1 - prof.residual_loss) / prof.mean_tx,
                control="ai" if use_ai else "local", up=bool(sinr >= float(self.model.snr50[0]) - 1.0),
            ),
        )
