#!/usr/bin/env python3
"""
FRP Bot — Method Selection Engine
Maps (brand, model, chipset, android_version, security_patch, connection_type) → best bypass method
"""

import logging
import re
from dataclasses import dataclass
from datetime import date
from typing import Any

from tools.wrappers import EXECUTORS, executor_capabilities

logger = logging.getLogger(__name__)


@dataclass
class BypassMethod:
    tool: str                    # mtkclient, edl, nphonekit, frp_freedom, kirin_toolkit, spd_client
    function: str                # function/command to call
    params: dict[str, Any]       # parameters for the function
    priority: int                # lower = higher priority
    conditions: dict[str, Any]   # when this method applies
    success_rate: float = 0.0    # estimated from community data
    requires: list[str] = None   # prerequisites: testpoint, root, unlocked_bl, etc.
    availability: str = "automated"            # automated | manual_only | unavailable
    unavailable_reason: str = ""               # why, when not automated
    compatibility: str = "unverified"          # explicitly not a success estimate

    def __post_init__(self):
        if self.requires is None:
            self.requires = []


class MethodSelector:
    """
    Selects optimal bypass method based on device fingerprint.
    Priority logic: official recovery → software exploit → testpoint → hardware (JTAG/ISP)
    """

    def __init__(self):
        self.methods_db = self._build_methods_db()

    def _build_methods_db(self) -> dict[str, list[BypassMethod]]:
        """Build the method database organized by chipset family"""
        return {
            "mediatek": [
                # Primary: mtkclient FRP erase (works on most MTK devices in BROM)
                BypassMethod(
                    tool="mtkclient",
                    function="erase_partitions",
                    params={"partitions": ["frp", "persist"]},
                    priority=10,
                    conditions={"connection_type": "brom"},
                    success_rate=0.85,
                    requires=["brom_mode", "mtk_drivers"],
                ),
                # V6 preloader: mtkclient with --loader for patched-BROM Dimensity
                BypassMethod(
                    tool="mtkclient",
                    function="erase_partitions_da",
                    params={"partitions": ["frp", "persist"], "loader": "auto"},
                    priority=15,
                    conditions={"connection_type": ["brom", "preloader"]},
                    success_rate=0.70,
                    requires=["preloader_mode", "mtk_drivers", "da_loader"],
                ),
                # Carbonara: DA2 hash-slot overwrite (patched Sept 2025, but works on older DA builds)
                BypassMethod(
                    tool="penumbra",
                    function="carbonara_da2_bypass",
                    params={"payload": "a4de2200000000002000000000000000"},
                    priority=20,
                    conditions={"connection_type": "preloader", "chipset_gen": "v5"},
                    success_rate=0.60,
                    requires=["preloader_mode", "signed_da1", "penumbra_installed"],
                ),
                # heapb8: DA2 AIO heap overflow (patched Nov 2024)
                BypassMethod(
                    tool="penumbra",
                    function="heapb8_da2_overflow",
                    params={},
                    priority=25,
                    conditions={"connection_type": "preloader", "chipset_gen": "v6", "da_date": "<2024-11"},
                    success_rate=0.55,
                    requires=["preloader_mode", "vulnerable_da2", "penumbra_installed"],
                ),
                # GUI wrapper for less technical users
                BypassMethod(
                    tool="mtk_studio",
                    function="gui_bypass",
                    params={},
                    priority=30,
                    conditions={"connection_type": "brom"},
                    success_rate=0.80,
                    requires=["brom_mode", "mtk_drivers", "gui"],
                ),
                # frp-freedom MTK path
                BypassMethod(
                    tool="frp_freedom",
                    function="mtk_bypass_exploit",
                    params={},
                    priority=40,
                    conditions={"connection_type": ["adb", "brom"]},
                    success_rate=0.60,
                    requires=["adb_or_brom"],
                ),
                # Valhalla: Motorola MTK BL unlock + FRP (Val Protocol exploit)
                BypassMethod(
                    tool="valhalla",
                    function="val_protocol_unlock",
                    params={},
                    priority=15,
                    conditions={"brand": "motorola", "connection_type": "fastboot"},
                    success_rate=0.70,
                    requires=["fastboot", "stock_lk_img"],
                ),
            ],

            "qualcomm": [
                # Primary: EDL mode FRP erase
                BypassMethod(
                    tool="edl",
                    function="erase_frp",
                    params={"partitions": ["frp", "persist", "modemst1", "modemst2"]},
                    priority=10,
                    conditions={"connection_type": "edl"},
                    success_rate=0.80,
                    requires=["edl_mode", "edl_drivers", "firehose_loader"],
                ),
                # EDL with custom firehose for specific device
                BypassMethod(
                    tool="edl",
                    function="erase_frp_custom_loader",
                    params={"loader": "device_specific"},
                    priority=15,
                    conditions={"connection_type": "edl", "has_custom_loader": True},
                    success_rate=0.90,
                    requires=["edl_mode", "custom_firehose"],
                ),
                # Zygote CVE-2024-31317: no-root Zygote injection (ADB → system_uid shell)
                BypassMethod(
                    tool="zygote_cve_2024_31317",
                    function="inject_and_extract",
                    params={"target_pkg": "com.android.settings", "mode": "interactive"},
                    priority=18,
                    conditions={
                        "connection_type": "adb",
                        "android_version": ["9", "10", "11", "12", "13", "14"],
                        "security_patch": "<=2024-06-01"
                    },
                    success_rate=0.75,
                    requires=["adb", "android_sdk_build_tools", "jdk17"],
                ),
                # Enable ADB via diag then use ADB exploits
                BypassMethod(
                    tool="edl",
                    function="enable_adb_then_frp",
                    params={},
                    priority=25,
                    conditions={"connection_type": "edl", "supports_diag": True},
                    success_rate=0.50,
                    requires=["edl_mode", "diag_support"],
                ),
                # EDL → diag → ADB (deterministic enable_adb primitive)
                BypassMethod(
                    tool="edl",
                    function="enable_adb",
                    params={},
                    priority=26,
                    conditions={"connection_type": "edl"},
                    success_rate=0.55,
                    requires=["edl_mode", "diag_support"],
                ),
                # Temp-root → FRP chain: GhostLock/TimerRoot/DirtyFrag → KernelSU → persist erase (S24/S25/S26 tested)
                BypassMethod(
                    tool="temproot_chain",
                    function="root_via_exploit_then_frp",
                    params={"exploit": "ghostlock_dirtyfrag_dfreroot", "target_partition": "persist"},
                    priority=30,
                    conditions={"chipset": ["sm8450", "sm8550", "sm8650", "sm8750", "sm9475"]},
                    success_rate=0.70,
                    requires=["shizuku_or_adb", "vulnerable_kernel", "kernelsu_lkm"],
                ),
                # frp-freedom Qualcomm EDL path
                BypassMethod(
                    tool="frp_freedom",
                    function="qualcomm_edl_exploit",
                    params={},
                    priority=30,
                    conditions={"connection_type": ["adb", "edl"]},
                    success_rate=0.55,
                    requires=["adb_or_edl"],
                ),
            ],

            "exynos": [
                # Samsung USA 2024 devices (nPhoneKIT)
                BypassMethod(
                    tool="nphonekit",
                    function="frp_unlock_2024",
                    params={},
                    priority=10,
                    conditions={
                        "brand": "samsung",
                        "region": "usa",
                        "security_patch": ">=2024-01-01"
                    },
                    success_rate=0.75,
                    requires=["adb", "modem_mode"],
                ),
                # Samsung Aug 2022 - Dec 2022
                BypassMethod(
                    tool="nphonekit",
                    function="frp_unlock_2022_2023",
                    params={},
                    priority=15,
                    conditions={
                        "brand": "samsung",
                        "security_patch": ">=2022-08-01,<2023-01-01"
                    },
                    success_rate=0.85,
                    requires=["adb", "modem_mode"],
                ),
                # Samsung Pre-Aug 2022
                BypassMethod(
                    tool="nphonekit",
                    function="frp_unlock_pre2022",
                    params={},
                    priority=20,
                    conditions={
                        "brand": "samsung",
                        "security_patch": "<2022-08-01"
                    },
                    success_rate=0.95,
                    requires=["adb", "modem_mode"],
                ),
                # Download mode + frp-freedom Odin exploit
                BypassMethod(
                    tool="frp_freedom",
                    function="odin_mode_exploit",
                    params={},
                    priority=30,
                    conditions={"brand": "samsung", "connection_type": "download"},
                    success_rate=0.70,
                    requires=["download_mode", "odin"],
                ),
                # Samsung download-mode server FRP reset (paid, all SPLs, Android 12-16)
                BypassMethod(
                    tool="samfw_server",
                    function="download_mode_frp_reset",
                    params={},
                    priority=22,
                    conditions={
                        "brand": "samsung",
                        "connection_type": "download",
                        "android_version": ["12", "13", "14", "15", "16"]
                    },
                    success_rate=0.90,
                    requires=["download_mode", "samfw_credits", "windows_pc"],
                ),
                # WebSerial/WebUSB method (pre-Aug 2022 only)
                BypassMethod(
                    tool="samsung_frp_web",
                    function="webserial_bypass",
                    params={},
                    priority=40,
                    conditions={
                        "brand": "samsung",
                        "security_patch": "<2022-08-01",
                        "has_test_mode": True
                    },
                    success_rate=0.80,
                    requires=["test_mode", "chromium_browser", "samsung_drivers"],
                ),
                # RiskECO AT-modem → ADB FRP bypass (FREE, 2024+, replaces fu_frp variant)
                BypassMethod(
                    tool="riskeco_frp",
                    function="at_modem_adb_bypass",
                    params={"usb_switch": "04e8:6860->config0x2", "at_cmds": ["AT+KSTRINGB=0,3","AT+DUMPCTRL=1,0","AT+DEBUGLVC=0,5","AT+SWATD=0","AT+ACTIVATE=0,0,0","AT+SWATD=1"], "payload": "frp.bin via ADB"},
                    priority=42,
                    conditions={"brand": "samsung", "connection_type": "adb"},
                    success_rate=0.75,
                    requires=["usb_modem_mode","serial_at","adb"],
                    availability="automated",
                    compatibility="unverified",
                ),
                # F.U_frp modem mode automation
                BypassMethod(
                    tool="fu_frp",
                    function="modem_mode_bypass",
                    params={},
                    priority=50,
                    conditions={"brand": "samsung", "connection_type": ["adb", "download"]},
                    success_rate=0.65,
                    requires=["adb_or_download"],
                ),
            ],

            "apk_sideload": [
                # Vnrom/4PDA APK sideload (TalkBack → Browser → APK)
                BypassMethod(
                    tool="vnrom_bypass",
                    function="apk_sideload_frp",
                    params={"apks": ["FRP_Bypass.apk","Activity_Launcher.apk","Alliance_Shield_0.9.16.apk","HushSMS.apk"], "method": "talkback_browser"},
                    priority=10,
                    conditions={"frp_screen": True, "has_talkback": True},
                    success_rate=0.80,
                    requires=["talkback_access", "browser_access"],
                    availability="automated",
                    compatibility="unverified",
                ),
                # Alliance Shield Knox admin
                BypassMethod(
                    tool="alliance_shield",
                    function="knox_admin_frp",
                    params={"apk": "Alliance_Shield_0.9.16.apk", "knox_license": "auto"},
                    priority=15,
                    conditions={"frp_screen": True},
                    success_rate=0.75,
                    requires=["knox_support", "network_access"],
                    availability="automated",
                    compatibility="unverified",
                ),
                # Android 16 browser intents (DNisback HTML, TalkBack->Browser->intent exploit)
                BypassMethod(
                    tool="android16_intents",
                    function="intent_settings_bypass",
                    params={"html": "sources/android16-frp-intents/index.html", "intents": ["SECURITY_SETTINGS","DEVELOPMENT_SETTINGS","ADD_ACCOUNT_SETTINGS","SYSTEM_UPDATE"]},
                    priority=18,
                    conditions={"android_version": ["15","16"], "frp_screen": True, "has_talkback": True},
                    success_rate=0.65,
                    requires=["talkback_access", "browser_access"],
                    availability="automated",
                    compatibility="unverified",
                ),
                # GAM downgrade (Google Account Manager) - version-specific but we check device version
                BypassMethod(
                    tool="gam_bypass",
                    function="gam_downgrade_frp",
                    params={"gams": ["Android_5_GAM.apk","Android_6_GAM.apk","Android_8-9-10_GAM.apk"]},
                    priority=20,
                    conditions={"android_version": ["5","6","7","8","9","10"], "frp_screen": True},
                    success_rate=0.70,
                    requires=["apk_sideload_possible"],
                    availability="automated",
                    compatibility="unverified",
                ),
            ],

            "kirin": [
                # Kirin 710/710F no-testpoint fastboot RAM hijack
                BypassMethod(
                    tool="kirin_toolkit",
                    function="fastboot_ram_hijack",
                    params={
                        "addresses": ["0x3C3E4ED8", "0x3C3EC1F0", "0x3C412344"],
                        "values": ["0x3C001364", "0x3C001364", "0x00000001"]
                    },
                    priority=10,
                    conditions={
                        "chipset": ["kirin710", "kirin710f", "hi6260"],
                        "connection_type": "fastboot"
                    },
                    success_rate=0.90,
                    requires=["fastboot", "unlocked_bootloader"],
                ),
                # Kirin 650/655/658/659/960/970 testpoint + Sigma
                BypassMethod(
                    tool="sigma",
                    function="testpoint_frp_erase",
                    params={},
                    priority=20,
                    conditions={
                        "chipset": ["kirin650", "kirin655", "kirin658", "kirin659", "kirin710",
                                    "kirin960", "kirin970"],
                    },
                    success_rate=0.95,
                    requires=["testpoint", "sigma_dongle", "com_port"],
                ),
                # Board software flasher (SigmaKey dumps)
                BypassMethod(
                    tool="kirin_toolkit",
                    function="flash_board_software",
                    params={"dump_format": "skd"},
                    priority=30,
                    conditions={"has_sigma_dump": True},
                    success_rate=0.85,
                    requires=["fastboot", "sigma_dump"],
                ),
            ],

            "unisoc": [
                # SPDClient Termux (no PC needed)
                BypassMethod(
                    tool="spd_client",
                    function="erase_frp_partition",
                    params={"partition": "frp"},
                    priority=10,
                    conditions={"platform": "termux"},
                    success_rate=0.75,
                    requires=["termux", "otg_cable", "download_mode"],
                ),
                # spd-flasher-apk (Android app)
                BypassMethod(
                    tool="spd_flasher_apk",
                    function="erase_frp",
                    params={},
                    priority=15,
                    conditions={"platform": "android"},
                    success_rate=0.70,
                    requires=["root_or_nonroot", "download_mode"],
                ),
                # unisoc_tools BROM exploit (T606/UMS9230)
                BypassMethod(
                    tool="unisoc_tools",
                    function="brom_exploit_frp",
                    params={},
                    priority=20,
                    conditions={"chipset": "ums9230"},
                    success_rate=0.80,
                    requires=["brom_mode", "linux_pc"],
                ),
                # CVE-2022-38694 persist/FRP erase
                BypassMethod(
                    tool="cve_2022_38694",
                    function="erase_persist_frp",
                    params={},
                    priority=25,
                    conditions={"vulnerable_bootrom": True},
                    success_rate=0.85,
                    requires=["edl_mode", "spd_dump", "device_package"],
                ),
                # PC-based SPD Research Tool
                BypassMethod(
                    tool="spd_research_tool",
                    function="frp_reset",
                    params={},
                    priority=35,
                    conditions={"platform": "windows"},
                    success_rate=0.70,
                    requires=["windows", "spd_drivers", "download_mode"],
                ),
            ],

            "unknown": [
                # Generic frp-freedom fallback
                BypassMethod(
                    tool="frp_freedom",
                    function="auto_detect_bypass",
                    params={},
                    priority=10,
                    conditions={},
                    success_rate=0.40,
                    requires=["adb"],
                ),
            ],

            "hardware": [
                # eMMC ISP: direct partition erase via soldered ISP pads
                BypassMethod(
                    tool="easyjtag_plus",
                    function="isp_erase_frp",
                    params={"partitions": ["frp", "persistent", "misc"]},
                    priority=10,
                    conditions={"storage_type": "emmc"},
                    success_rate=0.90,
                    requires=["isp_pads", "easyjtag_box", "soldering", "microscope"],
                ),
                # UFS ISP: direct partition erase for 2024+ flagships
                BypassMethod(
                    tool="easyjtag_plus",
                    function="ufs_isp_erase_frp",
                    params={"partitions": ["frp", "persistent", "misc"]},
                    priority=15,
                    conditions={"storage_type": "ufs"},
                    success_rate=0.85,
                    requires=["ufs_isp_adapter", "easyjtag_lx9", "soldering", "microscope", "bench_psu"],
                ),
                # Medusa Pro II UFS ISP (alternative box)
                BypassMethod(
                    tool="medusa_pro_2",
                    function="ufs_isp_erase_frp",
                    params={"partitions": ["frp", "persistent", "misc"]},
                    priority=16,
                    conditions={"storage_type": "ufs"},
                    success_rate=0.85,
                    requires=["ufs_isp_adapter", "medusa_box", "soldering", "microscope"],
                ),
                # UFS socket: chip removed, programmed in socket
                BypassMethod(
                    tool="easyjtag_plus",
                    function="ufs_socket_erase_frp",
                    params={"partitions": ["frp", "persistent", "misc"]},
                    priority=25,
                    conditions={"storage_type": "ufs", "chip_removed": True},
                    success_rate=0.90,
                    requires=["ufs_socket", "easyjtag_box", "bga_rework_station", "reballing_stencil"],
                ),
            ],
        }

    def select_methods(self, device_info: dict[str, Any]) -> list[BypassMethod]:
        """
        Select and rank applicable methods for a device.
        Returns list sorted by priority (ascending).
        """
        raw_chipset = device_info.get("chipset")
        family_hint = device_info.get("chipset_family")
        if raw_chipset is not None and not isinstance(raw_chipset, str):
            raise ValueError("chipset must be a string")
        if family_hint is not None and not isinstance(family_hint, str):
            raise ValueError("chipset_family must be a string")
        chipset = (raw_chipset or "").lower()
        family_hint = family_hint or ""
        brand = device_info.get("brand", "").lower()
        model = device_info.get("model", "").lower()
        android_ver = device_info.get("android_version", "")
        sec_patch = device_info.get("security_patch", "")
        conn_type = device_info.get("connection_type", "unknown")

        # Normalize chipset family
        chipset_family = self._normalize_chipset(chipset or family_hint, brand, model, device_info)

        # Get candidate methods
        candidates = self.methods_db.get(chipset_family, self.methods_db["unknown"])

        # Filter by conditions
        applicable = []
        for method in candidates:
            if self._match_conditions(method.conditions, {
                **device_info,
                "chipset": chipset,
                "chipset_family": chipset_family,
                "brand": brand,
                "model": model,
                "android_version": android_ver,
                "security_patch": sec_patch,
                "connection_type": conn_type,
            }):
                applicable.append(method)

        # Sort by priority
        applicable.sort(key=lambda m: m.priority)
        for method in applicable:
            self._annotate(method)

        logger.info(f"Device: {brand} {model} ({chipset_family}) → {len(applicable)} applicable methods")
        for m in applicable:
            logger.info(f"  [{m.priority}] {m.tool}.{m.function} (success~{m.success_rate:.0%}) requires: {m.requires}")

        return applicable

    _AUTOMATED_TOOLS = frozenset({
        "mtkclient", "edl", "nphonekit", "frp_freedom", "zygote_cve_2024_31317",
        "penumbra", "valhalla", "spd_client",
    })
    _MANUAL_REASONS = {
        ("mtkclient", "erase_partitions_da"): "DA mode must be chosen live in MTKClient; unattended orchestration adds no safety",
        ("kirin_toolkit", "flash_board_software"): "full-board flash needs a verified board backup first",
        ("easyjtag_plus", "erase_frp_via_isp"): "ISP wiring and BGA rework are physical steps",
        ("medusa_pro_2", "mtk_erase_frp"): "box-driven erase runs from the Medusa GUI",
        ("sigma_box", "frp_erase"): "box-driven erase runs from the Sigma GUI",
        ("samfw_server", "frp_remove"): "needs the vendor server UI and a network session",
        ("samsung_frp_web", "webserial_bypass"): "WebSerial flow runs interactively in a browser tab",
        ("fu_frp", "unlock"): "GUI-driven flow",
        ("spd_flasher_apk", "frp_erase_on_device"): "runs on the handset itself",
    }

    def _annotate(self, method: BypassMethod) -> None:
        caps = executor_capabilities()
        if method.function in caps.get(method.tool, ()) and method.tool in self._AUTOMATED_TOOLS:
            method.availability = "automated"
            return
        reason = self._MANUAL_REASONS.get((method.tool, method.function))
        if reason:
            method.availability = "manual_only"
            method.unavailable_reason = reason
            return
        if method.tool not in EXECUTORS or EXECUTORS[method.tool] is None:
            method.availability = "unavailable"
            method.unavailable_reason = "no executor integration"
            return
        if method.tool == "edl" and method.function == "erase_frp":
            method.availability = "unavailable"
            method.unavailable_reason = "no verified read_partitions backup — erase would be unverified"
            return
        method.availability = "unavailable"
        method.unavailable_reason = "executor does not implement this function"

    _KNOWN_FAMILIES = frozenset({"mediatek", "qualcomm", "exynos", "kirin", "unisoc", "hardware", "apk_sideload"})

    def _normalize_chipset(self, chipset: str, brand: str, model: str, device_info: dict = None) -> str:
        """Map raw chipset string to family; an explicit detection hint wins."""
        chipset = chipset.lower()
        hint = str((device_info or {}).get("chipset_family", "")).lower()
        if hint in self._KNOWN_FAMILIES:
            return hint

        # Hardware methods take priority when connection_type or storage_type indicates ISP/socket
        device_info = device_info or {}
        conn = str(device_info.get("connection_type", "")).lower()
        storage = str(device_info.get("storage_type", "")).lower()
        if any(x in chipset for x in ["isp", "ufs_isp", "emmc_isp", "socket", "chipoff"]) or \
           any(x in conn for x in ["isp", "socket", "chipoff"]) or \
           any(x in storage for x in ["isp"]):
            return "hardware"

        if any(x in chipset for x in ["mediatek", "mt", "helio", "dimensity", "mtk", "mt67", "mt68", "mt81", "mt87"]):
            return "mediatek"
        # APK sideload - any FRP-locked device with TalkBack (before chipset-specific families)
        if device_info.get("frp_screen") and device_info.get("has_talkback"):
            return "apk_sideload"

        if any(x in chipset for x in ["snapdragon", "msm", "sdm", "sm", "qcom", "qualcomm", "apq"]):
            # Samsung with Snapdragon in download mode → still Samsung methods apply
            if brand == "samsung":
                return "exynos"  # exynos family handles both Samsung SoC types
            return "qualcomm"
        if any(x in chipset for x in ["exynos", "s5e", "s5p", "universal"]):
            return "exynos"
        if any(x in chipset for x in ["kirin", "hi36", "hi62"]):
            return "kirin"
        if any(x in chipset for x in ["unisoc", "spreadtrum", "ums", "sc98", "t606", "t610", "t612", "t616", "t618", "t700", "t760", "t820"]):
            return "unisoc"

        # Brand-based fallback
        if brand in ["huawei", "honor"]:
            return "kirin"
        if brand == "samsung":
            return "exynos"  # Could be snapdragon too — need connection_type
        if brand in ["tecno", "infinix", "itel"]:
            return "mediatek|unisoc"

        return "unknown"

    def _match_conditions(self, conditions: dict[str, Any], device: dict[str, Any]) -> bool:
        """Check if device matches method conditions"""
        for key, expected in conditions.items():
            actual = device.get(key)

            if actual is None:
                return False

            # Handle list of acceptable values
            if isinstance(expected, list):
                if actual not in expected:
                    return False
                continue

            # Handle comparison operators for security_patch
            if key == "security_patch" and isinstance(expected, str):
                if not self._compare_security_patch(actual, expected):
                    return False
                continue

            # Handle chipset_gen: check device's chipset_gen field, not chipset string
            if key == "chipset_gen" and isinstance(expected, str):
                actual_gen = device.get("chipset_gen", "")
                if expected not in str(actual_gen):
                    return False
                continue

            # Exact match
            if actual != expected:
                return False

        return True

    def _compare_security_patch(self, actual: str, expected: str) -> bool:
        """Require a valid date and every comparison clause to match."""
        if not isinstance(actual, str) or not isinstance(expected, str):
            return False
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", actual.strip()):
            return False
        try:
            current = date.fromisoformat(actual.strip())
            for clause in expected.split(","):
                match = re.fullmatch(r"\s*(>=|<=|==|>|<)?\s*(\d{4}-\d{2}-\d{2})\s*", clause)
                if not match:
                    return False
                operator, text = match.groups()
                target = date.fromisoformat(text)
                if operator == ">=" and not current >= target:
                    return False
                if operator == "<=" and not current <= target:
                    return False
                if operator == ">" and not current > target:
                    return False
                if operator == "<" and not current < target:
                    return False
                if operator in (None, "==") and current != target:
                    return False
        except ValueError:
            return False
        return True


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)

    selector = MethodSelector()

    # Test cases
    test_devices = [
        {
            "brand": "samsung",
            "model": "SM-G991U",
            "chipset": "exynos2100",
            "android_version": "14",
            "security_patch": "2024-05-01",
            "connection_type": "adb",
        },
        {
            "brand": "xiaomi",
            "model": "Redmi Note 11",
            "chipset": "mt6789",
            "android_version": "13",
            "security_patch": "2023-08-01",
            "connection_type": "brom",
        },
        {
            "brand": "huawei",
            "model": "P30 Lite",
            "chipset": "kirin710",
            "android_version": "10",
            "security_patch": "2020-12-01",
            "connection_type": "fastboot",
        },
        {
            "brand": "tecno",
            "model": "Pop 2F",
            "chipset": "mt6761",
            "android_version": "9",
            "security_patch": "2019-12-01",
            "connection_type": "brom",
        },
    ]

    for dev in test_devices:
        print(f"\n{'='*60}")
        print(f"Testing: {dev['brand']} {dev['model']}")
        methods = selector.select_methods(dev)
        for m in methods[:3]:
            print(f"  → {m.tool}.{m.function} (prio={m.priority}, rate={m.success_rate:.0%})")
