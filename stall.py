"""Primary exit for V12.4: no impulse → market close.

Not a blind timer. After an observation window, if there is still no confirmed
ladder rung and net PnL never reached the "impulse started" threshold, exit.

A confirmed ladder floor (>0) means impulse is active — stall never fires.
Catastrophe exchange stop (configured per cycle) is separate and only for bot/API failure.

Tunable by Railway env vars.
"""
import os
from decimal import Decimal as D

def _env_dec(name,default):
    try:return D(os.environ.get(name,default))
    except Exception:return D(default)

STALL_ENABLED = os.environ.get('STALL_EXIT','0').strip()=='1'  # default OFF: pure fixed stop experiment
# Observation window: enough to see if impulse developed, not a forced exit clock.
STALL_SECONDS = _env_dec('STALL_SECONDS','12')
MIN_HOLD_SECONDS = _env_dec('STALL_MIN_HOLD','3')
# Net must reach this to count as "impulse started" (toward first rung +0.10).
STALL_MIN_NET = _env_dec('STALL_MIN_NET','0.10')
# Early cut: clearly no impulse (deep red) — do not wait full window.
STALL_ADVERSE_NET = _env_dec('STALL_ADVERSE_NET','-0.35')

def stall_exit_due(fill_epoch, now, confirmed_floor, net_pnl,
                   stall_seconds=None, min_hold=None, min_net=None, adverse_net=None):
    """True when the position should be closed: no impulse after observation."""
    stall_seconds=STALL_SECONDS if stall_seconds is None else stall_seconds
    min_hold=MIN_HOLD_SECONDS if min_hold is None else min_hold
    min_net=STALL_MIN_NET if min_net is None else min_net
    adverse_net=STALL_ADVERSE_NET if adverse_net is None else adverse_net
    if confirmed_floor is not None and D(str(confirmed_floor))>0:
        return False  # ladder owns the trade
    held=now-fill_epoch
    if held<min_hold:
        return False
    net=D(str(net_pnl))
    # Early: already deep red and no rung — impulse failed fast
    if net<=adverse_net:
        return True
    # Full window: still no meaningful green / no path to first rung
    if held<stall_seconds:
        return False
    return net<min_net
