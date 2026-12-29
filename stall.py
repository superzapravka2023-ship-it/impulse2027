"""No-movement exit: close a V12.4 cycle at market if it never reached a confirmed
profit floor within STALL_SECONDS and its net PnL is still below STALL_MIN_NET.
A cycle with a confirmed ladder floor is never stalled: the ladder owns it.
Tunable by environment variables on Railway (no code change needed).
"""
import os
from decimal import Decimal as D

def _env_dec(name,default):
    try:return D(os.environ.get(name,default))
    except Exception:return D(default)

STALL_ENABLED = os.environ.get('STALL_EXIT','1').strip()=='1'
STALL_SECONDS = _env_dec('STALL_SECONDS','45')
MIN_HOLD_SECONDS = _env_dec('STALL_MIN_HOLD','5')
STALL_MIN_NET = _env_dec('STALL_MIN_NET','0.10')

def stall_exit_due(fill_epoch, now, confirmed_floor, net_pnl,
                   stall_seconds=None, min_hold=None, min_net=None):
    """True when the position should be closed at market by the stall rule."""
    stall_seconds=STALL_SECONDS if stall_seconds is None else stall_seconds
    min_hold=MIN_HOLD_SECONDS if min_hold is None else min_hold
    min_net=STALL_MIN_NET if min_net is None else min_net
    if confirmed_floor is not None and D(str(confirmed_floor))>0:
        return False
    held=now-fill_epoch
    if held<min_hold or held<stall_seconds:
        return False
    return D(str(net_pnl))<min_net
