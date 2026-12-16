"""How a battery dispatch through the 17000 extension registers is named (#590)."""

from __future__ import annotations


def force_17000_label(pts: dict) -> str:
    """'Force Charge (Modbus extensions) · 1000 W · target 80%' for a 17000 dispatch (#590).

    From the poller's ``disp17_*`` points (the library's dispatch_source()); the
    wording follows the bridge's FORCE pattern, as the owner asked (2026-12-14).
    """
    mode = (pts.get("dispatch_mode") if pts.get("dispatch_kind") == "17000" else None) or {
        "Charge": "charge", "Discharge": "discharge", "Standby": "standby"}.get(
            str(pts.get("disp17_mode_name")))
    action = {"charge": "Force Charge", "discharge": "Force Discharge",
              "standby": "Force Standby"}.get(mode or "", "Force")
    parts = [f"{action} (Modbus extensions)"]
    w = pts.get("disp17_w")
    if w is not None:
        parts.append(f"{float(w):.0f} W")
    target = pts.get("disp17_target_soc_pct")
    if target:
        parts.append(f"target {float(target):g}%")
    return " · ".join(parts)
