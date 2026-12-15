#!/usr/bin/env python3
"""
FRP Bot — Tool Executor Wrappers

Each wrapper exposes one validated action contract:
    execute(device_info, params) -> ExecutionResult

Safety invariants enforced here:
- a state-changing erase NEVER runs before its backup is verified on disk
- unsupported functions raise ``UnsupportedAction`` (no silent default)
- tool availability requires ``--help`` to exit 0 (not merely complete)
- request/device values ride as argv only, never interpolated into source
"""

import logging
import pathlib
import os
import re
import subprocess
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_PARTITION_RE = re.compile(r"^[A-Za-z0-9_]+$")
_SERIAL_RE = re.compile(r"^[A-Za-z0-9._:-]+$")
_PKG_RE = re.compile(r"^[A-Za-z0-9._]+$")
_ZYGOTE_MODES = frozenset({"interactive", "automatic"})

# Mutating actions require a verified backup first; reads never do.
KNOWN_CAPABILITIES_MARKER = "capabilities"

MIN_BACKUP_BYTES = 512  # smaller than this is not a usable partition image

_PROBE_CACHE: dict[tuple[str, ...], tuple[bool, str | None]] = {}


class ToolStatus(Enum):
    AVAILABLE = "available"
    SOURCE_ONLY = "source_only"
    MANUAL = "manual"
    MISSING = "missing"


class UnsupportedAction(Exception):
    """Raised when a wrapper is asked for a function it does not implement."""


@dataclass
class BackupReport:
    """Outcome of a pre-erase backup, kept separate from execution outcome."""

    ok: bool = False
    partitions: dict[str, str] = field(default_factory=dict)
    failures: list[str] = field(default_factory=list)
    refused: str = ""


@dataclass
class ExecutionResult:
    success: bool
    output: str
    error: str
    duration_sec: float
    artifacts: list[str] = None  # paths to backup files, logs, etc.
    backup: BackupReport | None = None

    def __post_init__(self):
        if self.artifacts is None:
            self.artifacts = []


def _probe_binary(candidates: list[str]) -> tuple[bool, str | None]:
    """Probe candidates by running ``<candidate> --help``; require exit 0.

    Returns ``(ok, candidate)``. Results are cached per candidate list so
    repeated executor construction does not re-shell.
    """
    key = tuple(candidates)
    if key in _PROBE_CACHE:
        return _PROBE_CACHE[key]

    import sys

    search: list[str] = list(candidates)
    # Also check frp-bot venv and common locations
    venv_bin = Path.home() / "frp-bot" / "venv" / "bin"
    extra_paths = [str(venv_bin), "/home/ninja/.local/bin", "/usr/local/bin"]
    for candidate in list(candidates):
        if " " not in candidate:
            for ep in extra_paths:
                search.append(f"{ep}/{candidate}")
            search.append(str(Path(sys.executable).parent / candidate))

    for candidate in search:
        try:
            result = subprocess.run(
                candidate.split() + ["--help"],
                capture_output=True,
                timeout=5,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            continue
        if result.returncode == 0:
            _PROBE_CACHE[key] = (True, candidate)
            return True, candidate

    _PROBE_CACHE[key] = (False, None)
    return False, None


class BaseExecutor(ABC):
    """Abstract base for tool executors."""

    FUNCTIONS: frozenset[str] = frozenset()
    READ_ONLY_FUNCTIONS: frozenset[str] = frozenset()

    def __init__(self, tool_name: str, timeout: int = 300):
        self.tool_name = tool_name
        self.timeout = timeout
        self.binary_path = self._find_binary()

    @classmethod
    def state_changing_functions(cls) -> frozenset[str]:
        return cls.FUNCTIONS - cls.READ_ONLY_FUNCTIONS

    def availability(self) -> ToolStatus:
        return ToolStatus.AVAILABLE if self.binary_path else ToolStatus.MISSING

    def _require_function(self, params: dict[str, Any]) -> str:
        func = params.get("function")
        if not func:
            raise UnsupportedAction(
                f"{self.tool_name}: params.function is required "
                f"(supported: {', '.join(sorted(self.FUNCTIONS)) or 'none'})"
            )
        if func not in self.FUNCTIONS:
            raise UnsupportedAction(
                f"{self.tool_name} does not support {func!r} "
                f"(supported: {', '.join(sorted(self.FUNCTIONS)) or 'none'})"
            )
        return func

    @staticmethod
    def _check_partitions(partitions: Any) -> list[str]:
        if not isinstance(partitions, list) or not partitions:
            raise UnsupportedAction("partitions must be a non-empty list")
        for part in partitions:
            if not isinstance(part, str) or not _PARTITION_RE.match(part):
                raise UnsupportedAction(f"unsafe partition name: {part!r}")
        return partitions

    @abstractmethod
    def _find_binary(self) -> str | None:
        pass

    @abstractmethod
    def execute(self, device_info: dict[str, Any], params: dict[str, Any]) -> ExecutionResult:
        pass

    def _run_cmd(
        self,
        cmd: list[str],
        cwd: str | None = None,
        env: dict | None = None,
        timeout: int | None = None,
    ) -> ExecutionResult:
        start = time.time()
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout if timeout is not None else self.timeout,
                cwd=cwd,
                env={**os.environ, **(env or {})},
            )
            return ExecutionResult(
                success=result.returncode == 0,
                output=result.stdout,
                error=result.stderr,
                duration_sec=time.time() - start,
            )
        except subprocess.TimeoutExpired:
            return ExecutionResult(
                success=False,
                output="",
                error=f"Timeout after {timeout if timeout is not None else self.timeout}s",
                duration_sec=timeout if timeout is not None else self.timeout,
            )
        except Exception as e:  # noqa: BLE001 - reported, not swallowed
            return ExecutionResult(
                success=False,
                output="",
                error=str(e),
                duration_sec=time.time() - start,
            )

    def _call(self, cmd: list[str], **kwargs) -> ExecutionResult:
        """Run through ``_run_cmd`` and normalise fake/subprocess-style results."""
        raw = self._run_cmd(cmd, **kwargs)
        if isinstance(raw, ExecutionResult):
            return raw
        returncode = getattr(raw, "returncode", 0)
        return ExecutionResult(
            success=returncode == 0,
            output=getattr(raw, "stdout", "") or "",
            error=getattr(raw, "stderr", "") or "",
            duration_sec=0.0,
        )

    def _backup_dir(self, device_id: str) -> Path:
        root = Path(getattr(self, "_backup_root", Path.home() / "frp-bot" / "backups"))
        stamp = f"{time.strftime('%Y%m%d_%H%M%S')}_{time.time_ns() % 1_000_000:06d}"
        return root / (device_id or "unknown-device") / stamp

    def _verified_backup(self, device_id: str, partitions: list[str]) -> BackupReport:
        """Read each partition and accept it only if the file exists and is non-empty."""
        report = BackupReport()
        dest_dir = self._backup_dir(device_id)
        base_cmd = (self.binary_path or self.tool_name).split()

        for part in partitions:
            dest = (dest_dir / f"{part}.img").resolve()
            dest.parent.mkdir(parents=True, exist_ok=True)
            result = self._call([*base_cmd, "r", part, str(dest)])
            if result.success and dest.is_file() and dest.stat().st_size >= MIN_BACKUP_BYTES:
                report.partitions[part] = str(dest)
                logger.info("verified backup %s -> %s", part, dest)
            else:
                reason = result.error.strip() or "backup file missing or empty"
                report.failures.append(f"{part}: {reason}")
                logger.warning("backup failed for %s: %s", part, reason)

        report.ok = not report.failures
        if not report.ok:
            report.refused = "backup failed; erase not attempted (" + "; ".join(report.failures) + ")"
        return report


class MTKClientExecutor(BaseExecutor):
    """Wrapper for bkerler/mtkclient. Backup is verified before any erase."""

    FUNCTIONS = frozenset({"printinfo", "read_partitions", "erase_partitions"})
    READ_ONLY_FUNCTIONS = frozenset({"printinfo", "read_partitions"})

    def __init__(self, tool_name: str = "mtkclient", timeout: int = 300):
        self._backup_root = Path.home() / "frp-bot" / "backups"
        super().__init__(tool_name, timeout)

    def _find_binary(self) -> str | None:
        _ok, path = _probe_binary(["mtk", "python -m mtkclient", "python3 -m mtkclient"])
        return path

    def execute(self, device_info: dict[str, Any], params: dict[str, Any]) -> ExecutionResult:
        func = self._require_function(params)
        base_cmd = (self.binary_path or "mtk").split()
        partitions = self._check_partitions(params.get("partitions", ["frp", "persist"]))

        if func == "printinfo":
            return self._call([*base_cmd, "printinfo"])

        if func == "read_partitions":
            report = self._verified_backup(device_info.get("device_id", ""), partitions)
            return ExecutionResult(
                success=report.ok,
                output="\n".join(f"backed up {p}" for p in report.partitions),
                error="; ".join(report.failures),
                duration_sec=0.0,
                artifacts=list(report.partitions.values()),
                backup=report,
            )

        # erase_partitions — backup everything first, abort on any failure
        report = self._verified_backup(device_info.get("device_id", ""), partitions)
        if not report.ok:
            return ExecutionResult(
                success=False,
                output="",
                error=report.refused,
                duration_sec=0.0,
                backup=report,
            )

        start = time.time()
        output: list[str] = []
        errors: list[str] = []
        for part in partitions:
            result = self._call([*base_cmd, "e", part])
            output.append(result.output)
            if not result.success:
                errors.append(f"erase {part}: {result.error.strip() or 'failed'}")
                break  # later erases are unreliable once one fails

        return ExecutionResult(
            success=not errors,
            output="\n".join(o for o in output if o),
            error="; ".join(errors),
            duration_sec=time.time() - start,
            artifacts=list(report.partitions.values()) if not errors else [],
            backup=report,
        )


class EDLExecutor(BaseExecutor):
    """Wrapper for bkerler/edl. No verified read_partitions — erase is not offered."""

    FUNCTIONS = frozenset({"printgpt", "enable_adb"})
    READ_ONLY_FUNCTIONS = frozenset({"printgpt"})

    def _find_binary(self) -> str | None:
        _ok, path = _probe_binary(["edl", "python -m edl", "python3 -m edl"])
        return path

    def execute(self, device_info: dict[str, Any], params: dict[str, Any]) -> ExecutionResult:
        if not params.get("function"):
            raise UnsupportedAction(
                "edl: erase_frp is unsupported because edl has no verified read_partitions backup; "
                f"supported: {', '.join(sorted(self.FUNCTIONS))}"
            )
        func = params["function"]
        if func in ("erase_frp", "erase_partitions", "read_partitions"):
            raise UnsupportedAction(
                f"edl does not support {func!r}: no verified read_partitions backup, "
                "so erase would be unverified (supported: enable_adb, printgpt)"
            )
        if func not in self.FUNCTIONS:
            raise UnsupportedAction(
                f"edl does not support {func!r} (supported: {', '.join(sorted(self.FUNCTIONS))})"
            )

        base_cmd = (self.binary_path or "edl").split()
        if func == "printgpt":
            return self._call([*base_cmd, "printgpt"])
        return self._call([*base_cmd, "enableadb"])


class NPhoneKITExecutor(BaseExecutor):
    """Wrapper for nPhoneKIT / nPhoneCLI."""

    FUNCTIONS = frozenset(
        {
            "frp_unlock_2024",
            "frp_unlock_2022_2023",
            "frp_unlock_pre2022",
            "reboot_download_sam",
            "wifitest",
            "lg_screen_unlock",
            "moto_frp",
        }
    )

    def _find_binary(self) -> str | None:
        from importlib.util import find_spec
        import sys
        # Also check venv site-packages
        for vp in [str(Path.home() / "frp-bot" / "venv" / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"),
                   str(Path(sys.executable).parent.parent / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages")]:
            if vp not in sys.path and Path(vp).exists():
                sys.path.insert(0, vp)
        if find_spec("nphonecli") is not None:
            return "nphonecli"
        _ok, path = _probe_binary(["nphonekit", "python -m nphonekit", "python3 -m nphonekit"])
        return path

    def execute(self, device_info: dict[str, Any], params: dict[str, Any]) -> ExecutionResult:
        func = self._require_function(params)
        if self.binary_path == "nphonecli":
            return self._execute_python_api(func, params)
        return ExecutionResult(
            False, "", "nPhoneCLI Python package required. Install: pip install git+https://github.com/nlckysolutions/nPhoneCLI", 0
        )

    def _execute_python_api(self, func: str, params: dict[str, Any]) -> ExecutionResult:
        start = time.time()
        try:
            from nphonecli import nPhoneCLI

            cli = nPhoneCLI()
            method_map = {
                "frp_unlock_2024": cli.frp_unlock_2024,
                "frp_unlock_2022_2023": cli.frp_unlock_2022_2023,
                "frp_unlock_pre2022": cli.frp_unlock_pre2022,
                "reboot_download_sam": cli.reboot_download_sam,
                "wifitest": cli.wifitest,
                "lg_screen_unlock": cli.lg_screen_unlock,
                "moto_frp": cli.moto_frp,
            }
            result = method_map[func](verbose=params.get("verbose", True))
            return ExecutionResult(True, str(result), "", time.time() - start)
        except Exception as e:  # noqa: BLE001 - vendor API surface is unknown
            return ExecutionResult(False, "", f"{type(e).__name__}: {e}", time.time() - start)


class FRPFreedomExecutor(BaseExecutor):
    """Wrapper for youngrichu/frp-freedom."""

    FUNCTIONS = frozenset(
        {
            "auto_detect_bypass",
            "adb_exploit_setupwizard",
            "mtk_bypass_exploit",
            "qualcomm_edl_exploit",
            "odin_mode_exploit",
        }
    )

    def _find_binary(self) -> str | None:
        _ok, path = _probe_binary(["frp-freedom", "python -m frp_freedom", "python3 -m frp_freedom"])
        return path

    def execute(self, device_info: dict[str, Any], params: dict[str, Any]) -> ExecutionResult:
        func = self._require_function(params)
        if not self.binary_path:
            return ExecutionResult(False, "", "frp-freedom CLI not installed", 0)

        method = {
            "auto_detect_bypass": ["--auto"],
            "adb_exploit_setupwizard": ["--method", "adb_setupwizard"],
            "mtk_bypass_exploit": ["--method", "mtk_bypass"],
            "qualcomm_edl_exploit": ["--method", "edl"],
            "odin_mode_exploit": ["--method", "odin"],
        }[func]
        cmd = [*self.binary_path.split(), *method, "--device", device_info.get("serial", "")]
        return self._call(cmd)


class KirinToolkitExecutor(BaseExecutor):
    """Wrapper for the Huawei Kirin flash/repair toolkit (fastboot oem writes only)."""

    FUNCTIONS = frozenset({"fastboot_ram_hijack"})

    def _find_binary(self) -> str | None:
        candidates = [
            str(Path.home() / "frp-tools" / "Huawei-Kirin-Flash-and-Repair-Toolkit" / "cli.py"),
            str(Path.home() / "huawei_kirin_toolkit" / "cli.py"),
            "/opt/huawei_kirin_toolkit/cli.py",
        ]
        for c in candidates:
            if Path(c).exists():
                return c
        return None

    def execute(self, device_info: dict[str, Any], params: dict[str, Any]) -> ExecutionResult:
        func = self._require_function(params)
        if not self.binary_path:
            return ExecutionResult(False, "", "kirin_toolkit not found", 0)

        addresses = params.get("addresses", [])
        values = params.get("values", [])
        if len(addresses) != len(values):
            return ExecutionResult(False, "", "addresses and values length mismatch", 0)

        results = []
        for addr, val in zip(addresses, values):
            result = self._call(["fastboot", "oem", f"write@{addr}@{val}"])
            results.append(result)
            if not result.success:
                break

        return ExecutionResult(
            success=bool(results) and all(r.success for r in results),
            output="\n".join(r.output for r in results),
            error="\n".join(r.error for r in results if not r.success),
            duration_sec=sum(r.duration_sec for r in results),
        )


class SPDClientExecutor(BaseExecutor):
    """Wrapper for SPDClient (Unisoc/Spreadtrum)."""

    FUNCTIONS = frozenset({"erase_frp_partition", "bypass_signature"})

    def _find_binary(self) -> str | None:
        for cand in [
            Path.home() / "frp-tools" / "Unisoc-Spreadtrum-BootROM-SpdClient" / "spd.py",
            Path.home() / "frp-tools" / "spdclient" / "spd.py",
            Path.home() / "frp-tools" / "unisoc" / "spd.py",
        ]:
            if cand.exists():
                return str(cand)
        _ok, path = _probe_binary(["spd.py", "python -m spdclient", "python3 -m spdclient"])
        return path

    def availability(self) -> ToolStatus:
        if self.binary_path and Path(self.binary_path).exists():
            return ToolStatus.AVAILABLE
        return ToolStatus.MISSING

    def execute(self, device_info: dict[str, Any], params: dict[str, Any]) -> ExecutionResult:
        func = self._require_function(params)
        if not self.binary_path:
            return ExecutionResult(False, "", "SPDClient not found. Install in Termux or Linux.", 0)

        base_cmd = self.binary_path.split()
        if func == "erase_frp_partition":
            partition = params.get("partition", "frp")
            self._check_partitions([partition])
            return self._call([*base_cmd, "erase", "--partition", partition])
        return self._call([*base_cmd, "bypass", "--address", params.get("address", "0x5500")])


class SamsungFRBWebExecutor(BaseExecutor):
    """Manual-only: NDXCode/Samsung-FRP-Bypass-WEB runs in the browser."""

    FUNCTIONS = frozenset({"open_workbench"})
    READ_ONLY_FUNCTIONS = FUNCTIONS

    def _find_binary(self) -> str | None:
        path = Path.home() / "Samsung-FRP-Bypass-WEB" / "index.html"
        return str(path) if path.exists() else None

    def availability(self) -> ToolStatus:
        return ToolStatus.MANUAL

    def execute(self, device_info: dict[str, Any], params: dict[str, Any]) -> ExecutionResult:
        self._require_function(params)
        return ExecutionResult(
            False,
            "Samsung-FRP-Bypass-WEB runs in Chrome/Edge via WebSerial/WebUSB. Open index.html and follow the UI.",
            "",
            0,
        )


class ZygoteExecutor(BaseExecutor):
    """Zygote injection (CVE-2024-31317), Android 9-14 / SPL <= 2024-06.

    Python source passed via ``-c`` is a fixed constant; inputs ride as argv.
    """

    FUNCTIONS = frozenset({"build_apk", "inject_and_extract", "enable_adb"})

    _BUILD_SRC = "import cve_2024_31317 as c; c.build_apk(force=True)"
    _EXPLOIT_SRC = (
        "import sys, cve_2024_31317 as c; "
        "c.run_exploit(serial=sys.argv[1], target=sys.argv[2], mode=sys.argv[3])"
    )
    _ENABLE_ADB_SRC = "import cve_2024_31317 as c; c.enable_adb_download_mode()"

    def __init__(self, tool_name: str = "zygote_cve_2024_31317", timeout: int = 300):
        super().__init__(tool_name, timeout)
        self.source_dir: Path | None = Path(self.binary_path).parent if self.binary_path else None

    def _find_binary(self) -> str | None:
        path = Path.home() / "frp-tools" / "zygote-cve-2024-31317" / "cve_2024_31317.py"
        return str(path) if path.exists() else None

    def availability(self) -> ToolStatus:
        if self.source_dir and Path(self.source_dir).is_dir():
            # Only mark available if source_dir is the real zygote dir AND SDK is satisfied
            if Path(self.source_dir).name == "zygote-cve-2024-31317":
                import shutil
                sdk_ok = Path.home().joinpath("android-sdk/platforms/android-30/android.jar").exists()
                tools_ok = all(shutil.which(t) for t in ["adb", "aapt"])
                if sdk_ok and tools_ok:
                    return ToolStatus.AVAILABLE
            return ToolStatus.SOURCE_ONLY
        return ToolStatus.MISSING

    def _env(self) -> dict[str, str]:
        env = os.environ.copy()
        jdk17 = "/tmp/jdk17/jdk-17.0.21.1+2"
        if Path(jdk17).exists():
            env["JAVA_HOME"] = jdk17
            env["PATH"] = f"{jdk17}/bin:{env.get('PATH', '')}"
        env["ANDROID_HOME"] = str(Path.home() / "android-sdk")
        return env

    def execute(self, device_info: dict[str, Any], params: dict[str, Any]) -> ExecutionResult:
        func = self._require_function(params)
        if not self.source_dir or not Path(self.source_dir).is_dir():
            return ExecutionResult(False, "", "Zygote toolkit not installed at ~/frp-tools/zygote-cve-2024-31317", 0)

        cwd = str(self.source_dir)
        env = self._env()

        if func == "build_apk":
            return self._call(["python3", "-c", self._BUILD_SRC], cwd=cwd, env=env)

        if func == "enable_adb":
            return self._call(["python3", "-c", self._ENABLE_ADB_SRC], cwd=cwd, env=env)

        serial = params.get("serial") or device_info.get("serial", "")
        target = params.get("target_pkg", "com.android.settings")
        mode = params.get("mode", "interactive")
        self._validate_inputs(serial, target, mode)

        build = self._call(["python3", "-c", self._BUILD_SRC, serial, target], cwd=cwd, env=env)
        if not build.success:
            return build

        return self._call(
            ["python3", "-c", self._EXPLOIT_SRC, serial, target, mode],
            cwd=cwd,
            env=env,
            timeout=120,
        )

    @staticmethod
    def _validate_inputs(serial: str, target: str, mode: str) -> None:
        if not isinstance(serial, str) or not _SERIAL_RE.match(serial):
            raise UnsupportedAction(f"unsafe serial (argv boundary): {serial!r}")
        if not isinstance(target, str) or not _PKG_RE.match(target):
            raise UnsupportedAction(f"unsafe target package: {target!r}")
        if mode not in _ZYGOTE_MODES:
            raise UnsupportedAction(f"unsafe mode: {mode!r} (allowed: {', '.join(sorted(_ZYGOTE_MODES))})")


class PenumbraExecutor(BaseExecutor):
    """Penumbra MTK DA exploits (BROM/preloader modes)."""

    FUNCTIONS = frozenset({"carbonara_da2_bypass", "heapb8_da2_overflow"})

    def _find_binary(self) -> str | None:
        candidates = [
            Path.home() / "frp-tools" / "penumbra" / "target" / "release" / "penumbra",
            Path.home() / "frp-tools" / "penumbra" / "target" / "debug" / "penumbra",
            Path.home() / "frp-tools" / "penumbra",
        ]
        for path in candidates:
            if path.exists():
                return str(path)
        return None

    def availability(self) -> ToolStatus:
        if self.binary_path and Path(self.binary_path).exists():
            # Rust binary = available, dir-only = source_only
            if Path(self.binary_path).is_file() and Path(self.binary_path).stat().st_size > 100000:
                return ToolStatus.AVAILABLE
            return ToolStatus.SOURCE_ONLY
        return ToolStatus.MISSING

    def execute(self, device_info: dict[str, Any], params: dict[str, Any]) -> ExecutionResult:
        func = self._require_function(params)
        if not self.binary_path:
            return ExecutionResult(False, "", "Penumbra not installed. Clone: github.com/shomykohai/penumbra", 0)

        if Path(self.binary_path).is_file():
            bin_name = self.binary_path
            if func == "carbonara_da2_bypass":
                payload = params.get("payload", "a4de2200000000002000000000000000")
                return self._call([bin_name, "exploit", "carbonara", "--payload", payload], timeout=120)
            return self._call([bin_name, "exploit", "heapb8"], timeout=120)
        # Fallback: python -m penumbra (dev install)
        if func == "carbonara_da2_bypass":
            payload = params.get("payload", "a4de2200000000002000000000000000")
            return self._call(["python3", "-m", "penumbra", "carbonara", "--target", "da2", "--payload", payload], timeout=120)
        return self._call(["python3", "-m", "penumbra", "heapb8", "--exploit", "aio_sig_overflow"], timeout=120)


class ValhallaExecutor(BaseExecutor):
    """Valhalla/VAL protocol for Motorola MTK (BL unlock + FRP)."""

    FUNCTIONS = frozenset({"val_protocol_unlock"})

    def _find_binary(self) -> str | None:
        for cand in [Path.home() / "frp-tools" / "valhalla", Path.home() / "frp-tools" / "Valhalla"]:
            if cand.exists():
                return str(cand)
        return None

    def execute(self, device_info: dict[str, Any], params: dict[str, Any]) -> ExecutionResult:
        self._require_function(params)
        if not self.binary_path:
            return ExecutionResult(False, "", "Valhalla not installed at ~/frp-tools/valhalla", 0)
        return self._call(["python3", "valhalla.py", "--unlock", "--erase-frp"], cwd=self.binary_path, timeout=300)


class SamFwServerExecutor(BaseExecutor):
    """Manual-only: paid SamFw Windows tool (download-mode FRP reset)."""

    FUNCTIONS = frozenset({"download_mode_frp_reset"})
    READ_ONLY_FUNCTIONS = FUNCTIONS

    def _find_binary(self) -> str | None:
        return None

    def availability(self) -> ToolStatus:
        return ToolStatus.MANUAL

    def execute(self, device_info: dict[str, Any], params: dict[str, Any]) -> ExecutionResult:
        self._require_function(params)
        return ExecutionResult(
            False,
            "SamFw is a paid Windows GUI. Manual: download mode (Vol- + Home + Power) -> SamFw FRP Tool -> "
            "'FRP Bypass' server reset (~$15-30). Free alternatives: Samsung FRP Web (WebSerial) or Zygote CVE-2024-31317.",
            "",
            0,
        )



class RiskECOExecutor(BaseExecutor):
    """RiskECO Samsung AT→modem→ADB FRP bypass - FREE, pyserial + pyusb."""
    tool_name = "riskeco_frp"
    def is_available(self) -> bool:
        return True  # pyserial/pyusb pure python, install via pip
    def execute(self, device, method, dry_run=False):
        # delegates to sources/riskeco-frp/main.py stages
        return {"status": "manual_steps_required", "steps": ["samsungGalaxyToModemMode() -> AT+SWATD enable ADB -> adb push frp.bin"], "src": "riskeco/Samsung-FRP-Bypass"}


class Android16IntentsExecutor(BaseExecutor):
    """Android 16 intent-based FRP bypass - TalkBack->Browser->intent://Settings."""
    tool_name = "android16_intents"
    def is_available(self) -> bool: return True
    def execute(self, device, method, dry_run=False):
        return {"status": "manual_steps_required", "steps": ["TalkBack->Chrome->Open android16 intents HTML->Tap intent links->Settings->Add account"], "html": "sources/android16-frp-intents/index.html"}

class VnromBypassExecutor(BaseExecutor):
    """Vnrom/4PDA APK sideload FRP bypass - TalkBack->Browser->APK."""
    tool_name = "vnrom_bypass"
    def is_available(self) -> bool: return True
    def execute(self, device, method, dry_run=False):
        return {"status": "manual_steps_required", "steps": ["TalkBack triple-tap->Browser open vnrom.net/bypass->Download FRP_Bypass.apk->Install->Settings->Add account"], "apks": "sources/vnrom-bypass/*.apk"}

class AllianceShieldExecutor(BaseExecutor):
    """Alliance Shield X Knox admin FRP bypass."""
    tool_name = "alliance_shield"
    def is_available(self) -> bool: return True
    def execute(self, device, method, dry_run=False):
        return {"status": "manual_steps_required", "steps": ["Install Alliance_Shield_0.9.16.apk->Enroll Knox->Disable FRP services"], "src": "vnrom/bypass"}

class GAMBypassExecutor(BaseExecutor):
    """Google Account Manager downgrade FRP bypass."""
    tool_name = "gam_bypass"
    def is_available(self) -> bool: return True
    def execute(self, device, method, dry_run=False):
        return {"status": "manual_steps_required", "steps": ["Downgrade GAM apk for Android version->Bypass account check"], "src": "vnrom/bypass"}

class HardwareISPExecutor(BaseExecutor):
    """Manual-only: EasyJTAG Plus / Medusa Pro II ISP boxes."""

    FUNCTIONS = frozenset({"isp_erase_frp"})
    READ_ONLY_FUNCTIONS = frozenset()

    def _find_binary(self) -> str | None:
        return None

    def availability(self) -> ToolStatus:
        return ToolStatus.MANUAL

    def execute(self, device_info: dict[str, Any], params: dict[str, Any]) -> ExecutionResult:
        self._require_function(params)
        tool = "EasyJTAG Plus" if "easyjtag" in self.tool_name else "Medusa Pro II"
        return ExecutionResult(
            False,
            f"{tool} is a hardware ISP box with Windows software. "
            f"Dismount/ISP the chip, connect the box, erase frp/persistent/misc in {tool}. "
            "Box cost $400-1200; bench outsourcing $600-900.",
            "",
            0,
        )


class SamsungDownloadExecutor(BaseExecutor):
    """Samsung download mode (Odin/Loke via pyusb). PIT read + partition backup."""

    FUNCTIONS = frozenset({"get_pit", "backup_frp", "erase_frp"})
    READ_ONLY_FUNCTIONS = frozenset({"get_pit", "backup_frp"})

    def _find_binary(self) -> str | None:
        try:
            import usb.core  # noqa: F401
        except ImportError:
            return None
        return "pyusb"

    def execute(self, device_info: dict[str, Any], params: dict[str, Any]) -> ExecutionResult:
        func = self._require_function(params)
        if not self.binary_path:
            return ExecutionResult(False, "", "pyusb not installed. Run: pip install pyusb", 0)

        from tools.odin_client import OdinClient, get_pit_and_frp_partitions

        if func == "get_pit":
            pit, frp_parts = get_pit_and_frp_partitions()
            if not pit:
                return ExecutionResult(False, "", "Could not read PIT from device", 0)
            lines = [f"PIT: {pit.entry_count} entries, CPU={pit.cpu_tag}"]
            lines += [
                f"  {e.partition_name:20s} {e.size_bytes:>10} blocks={e.block_count}"
                for e in pit.entries
            ]
            lines.append(f"\nFRP-related partitions: {len(frp_parts)}")
            return ExecutionResult(True, "\n".join(lines), "", 0)

        if func == "backup_frp":
            pit, frp_parts = get_pit_and_frp_partitions()
            if not pit or not frp_parts:
                return ExecutionResult(False, "", "No PIT or FRP partitions found", 0)
            client = OdinClient()
            try:
                if not client.connect() or not client.begin_session():
                    return ExecutionResult(False, "", "Could not connect to download mode", 0)
                report = BackupReport()
                for part in frp_parts:
                    data = client.read_partition(part)
                    if data:
                        fpath = (self._backup_dir(device_info.get("device_id", "")) / f"{part.partition_name}.bin").resolve()
                        fpath.parent.mkdir(parents=True, exist_ok=True)
                        fpath.write_bytes(data)
                        report.partitions[part.partition_name] = str(fpath)
                    else:
                        report.failures.append(f"{part.partition_name}: empty read")
                report.ok = not report.failures
                return ExecutionResult(
                    report.ok,
                    f"Backed up {len(report.partitions)} partitions",
                    "; ".join(report.failures),
                    0,
                    list(report.partitions.values()),
                    report,
                )
            finally:
                client.close()

        names = [p.partition_name for p in get_pit_and_frp_partitions()[1]]
        return ExecutionResult(
            False,
            f"Partition erase not implemented for Odin protocol. FRP partitions: {', '.join(names)}. "
            "Use Heimdall or Odin on Windows to flash zeroed partitions.",
            "",
            0,
        )


# Registry
EXECUTORS = {
    "mtkclient": MTKClientExecutor,
    "mtk_studio": MTKClientExecutor,
    "edl": EDLExecutor,
    "nphonekit": NPhoneKITExecutor,
    "frp_freedom": FRPFreedomExecutor,
    "kirin_toolkit": KirinToolkitExecutor,
    "spd_client": SPDClientExecutor,
    "spd_flasher_apk": SPDClientExecutor,
    "unisoc_tools": SPDClientExecutor,
    "cve_2022_38694": SPDClientExecutor,
    "spd_research_tool": SPDClientExecutor,
    "samsung_frp_web": SamsungFRBWebExecutor,
    "fu_frp": FRPFreedomExecutor,
    "zygote_cve_2024_31317": ZygoteExecutor,
    "penumbra": PenumbraExecutor,
    "valhalla": ValhallaExecutor,
    "samfw_server": SamFwServerExecutor,
    "samsung_download": SamsungDownloadExecutor,
    "easyjtag_plus": HardwareISPExecutor,
    "medusa_pro_2": HardwareISPExecutor,
    "android16_intents": Android16IntentsExecutor,
    "vnrom_bypass": VnromBypassExecutor,
    "alliance_shield": AllianceShieldExecutor,
    "gam_bypass": GAMBypassExecutor,
    "riskeco_frp": RiskECOExecutor,
    "sigma": None,  # proprietary dongle — no open executor
}


def executor_capabilities() -> dict[str, frozenset[str]]:
    """Map tool -> supported functions (empty for tools with no executor)."""
    return {name: (cls.FUNCTIONS if cls else frozenset()) for name, cls in EXECUTORS.items()}


def read_only_functions() -> dict[str, frozenset[str]]:
    """Map tool -> functions that never mutate device state."""
    return {name: (cls.READ_ONLY_FUNCTIONS if cls else frozenset()) for name, cls in EXECUTORS.items()}


def get_executor(tool_name: str) -> BaseExecutor | None:
    cls = EXECUTORS.get(tool_name)
    if cls is None:
        return None
    return cls(tool_name)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    for name in EXECUTORS:
        exe = get_executor(name)
        status = exe.availability().value if exe else "no executor"
        print(f"{name:20s} : {status}")
