"""Sample-plane (effective) pixel size of the 32-ID TXM, as shown in bl_gui.

bl_gui computes it from the live optics and writes it to
32id:TXMOptics:ImagePixelSize, in MICRONS. This tool reads that PV and the
inputs it is computed from, and cross-checks it with the same formula
(bl_gui/beamlines/bl32id/pixel_size.py). It is the only trustworthy source:
the detector 'pixel_size' in data files (3.45 um) is the physical camera
pixel, not the pixel size on the sample.
"""

HC_EV_NM = 1239.84198
ZP_DRN_NM, ZP_DIAMETER_UM = 30.0, 300.0
OBJECTIVE_MAG, CAMERA_PIXEL_UM = 9.0, 3.45

PIXEL_SIZE_PV = "32id:TXMOptics:ImagePixelSize"     # microns
ENERGY_PV = "32ida:BraggERdbkAO"                    # keV
BINNING_PV = "32idbSP1:cam1:BinX_RBV"
DISTANCE_PV = "32idbSoft:m1.RBV"                    # Det Z, mm


def _formula_nm(energy_keV, binning, dist_mm):
    try:
        e, b, d = float(energy_keV) * 1000.0, float(binning), float(dist_mm)
        if e <= 0 or b <= 0 or d <= 0:
            return None
        focal_mm = ZP_DIAMETER_UM * ZP_DRN_NM / (HC_EV_NM / e) / 1000.0
        return CAMERA_PIXEL_UM * b * 1000.0 / ((d / focal_mm) * OBJECTIVE_MAG)
    except (TypeError, ValueError):
        return None


def tool_read_pixel_size() -> dict:
    """Effective pixel size on the sample right now (what bl_gui shows),
    in nm and um, with the energy / binning / detector distance it is based
    on. Read-only."""
    try:
        import epics
    except Exception as ex:
        return {"error": f"pyepics not available: {ex}"}
    pvs = [PIXEL_SIZE_PV, ENERGY_PV, BINNING_PV, DISTANCE_PV]
    try:
        vals = epics.caget_many(pvs, timeout=2.0, connection_timeout=1.5)
    except Exception as ex:
        return {"error": f"{type(ex).__name__}: {ex}"}
    px_um, en, binning, dist = vals
    if px_um is None:
        return {"error": f"{PIXEL_SIZE_PV} did not answer (EPICS not reachable "
                         "from this host, or IOC down)"}
    calc_nm = _formula_nm(en, binning, dist)
    out = {"pixel_size_um": float(px_um), "pixel_size_nm": round(float(px_um) * 1000, 3),
           "source": f"{PIXEL_SIZE_PV} (written by bl_gui, microns)",
           "energy_keV": en, "binning": binning, "detector_z_mm": dist,
           "camera_pixel_um": CAMERA_PIXEL_UM,
           "note": "Valid for the CURRENT optics only; for an old data set it "
                   "may differ (files store only the 3.45 um camera pixel)."}
    if calc_nm is not None:
        out["formula_nm"] = round(calc_nm, 3)
        out["agrees_with_formula"] = abs(calc_nm - float(px_um) * 1000) \
            < 0.02 * calc_nm
    return out


PIXEL_TOOLS = [{
    "name": "read_pixel_size",
    "description": "Current effective pixel size ON THE SAMPLE (as shown in "
                   "bl_gui: PV 32id:TXMOptics:ImagePixelSize, microns) with "
                   "energy, binning and detector Z. Use this for any 'pixel "
                   "size' / 'resolution per pixel' / field-of-view question. "
                   "Do NOT quote the detector 'pixel_size' (3.45 um) from "
                   "file metadata: that is the camera pixel. Read-only.",
    "func": tool_read_pixel_size,
    "schema": {"type": "object", "properties": {}, "required": []},
}]
