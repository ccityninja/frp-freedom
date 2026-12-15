#!/usr/bin/env python3
"""
FRP Freedom — shared CLI implementation.

Both entry points (``frp_bot`` module and the ``frp-freedom`` script) call
``main()`` here. All state-changing dispatch runs through
``core.execution_service`` so the confirmation gate cannot be skipped.
"""

import argparse
import json
import sys
import time
from dataclasses import asdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.detector import DeviceDetector, DeviceInfo, identify_chipset  # noqa: E402
from core.execution_service import CONFIRM_TOKEN, ExecutionService, RequestError  # noqa: E402
from core.method_selector import BypassMethod, MethodSelector  # noqa: E402
from tools.wrappers import (  # noqa: E402
    EXECUTORS,
    executor_capabilities,
    get_executor,
    read_only_functions,
)

SESSION_ID = time.strftime("%Y%m%d_%H%M%S")
LOG_DIR = ROOT / "logs"


def log_execution(entry: dict) -> None:
    """Append one JSONL execution record (shared by every caller)."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOG_DIR / f"session_{SESSION_ID}.jsonl", "a") as fh:
        fh.write(json.dumps({"session_id": SESSION_ID, **entry}) + "\n")


def _device_dict(device: DeviceInfo) -> dict:
    data = asdict(device)
    data["device_id"] = device.device_id
    return data


def _detect() -> list[DeviceInfo]:
    devices = DeviceDetector().detect_all()
    for dev in devices:
        dev.chipset_family = identify_chipset(dev)
    return devices


def _pick(devices: list[DeviceInfo], serial: str | None) -> DeviceInfo | None:
    if not devices:
        print("No device detected. Check cable/mode (ADB, BROM, EDL, download).")
        return None
    if serial:
        match = next((d for d in devices if d.serial == serial), None)
        if match is None:
            print(f"Device {serial} not found.")
        return match
    if len(devices) > 1:
        print(f"{len(devices)} devices connected; pick one with --serial.")
        return None
    return devices[0]


def _service(devices: list[DeviceInfo]) -> ExecutionService:
    return ExecutionService(
        executor_provider=get_executor,
        capabilities=executor_capabilities(),
        read_only=read_only_functions(),
        device_provider=lambda: [_device_dict(d) for d in devices],
        log=log_execution,
    )


def _show(device: DeviceInfo) -> None:
    print(
        f"Device: {device.brand or '?'} {device.model or '?'} "
        f"({device.chipset or '?'}, {device.connection_type}) serial={device.serial or 'n/a'}"
    )


# ── commands ──────────────────────────────────────────────────────────────


def cmd_detect(args) -> int:
    devices = _detect()
    if not devices:
        print("No devices detected.")
        return 1
    for dev in devices:
        _show(dev)
    return 0


def cmd_methods(args) -> int:
    devices = _detect()
    device = _pick(devices, args.serial)
    if device is None:
        return 1

    _show(device)
    caps = executor_capabilities()
    methods = MethodSelector().select_methods(_device_dict(device))
    if not methods:
        print("No methods known for this device/connection.")
        print("Hint: try different mode (BROM/EDL/Download) or check device is properly connected.")
        return 0

    print(f"\n{len(methods)} ranked methods (priority low→high, success est is community unverified):")
    for i, method in enumerate(methods, 1):
        supported = "✓ dispatchable" if method.function in caps.get(method.tool, ()) else f"✗ UNSUPPORTED ({method.tool}.{method.function} not in executor)"
        avail = getattr(method, 'availability', 'automated')
        reason = getattr(method, 'unavailable_reason', '')
        extra = f" [{avail}]" if avail != "automated" else ""
        print(f"  [{i}] {method.tool}.{method.function}{extra}  prio={method.priority}  est={method.success_rate:.0%}  {supported}")
        print(f"      requires: {', '.join(method.requires) or 'none'}")
        if method.params:
            print(f"      params: {method.params}")
        if reason:
            print(f"      note: {reason}")
        if hasattr(method, 'compatibility'):
            print(f"      compatibility: {method.compatibility}")

    # Show loader availability if Qualcomm/Samsung
    if device.chipset_family in ("qualcomm",) or "sm" in (device.chipset or "").lower() or device.connection_type == "edl":
        try:
            from core.loader_db import LoaderDB
            db = LoaderDB()
            if db.load_index():
                chipset = (device.chipset or "").lower()
                loaders = db.find_loader(chipset=chipset) if chipset else db.loaders[:10]
                if loaders:
                    print(f"\n📦 Loaders indexed for {device.chipset or chipset or 'EDL'}: {len(loaders)} (use: frp-freedom loaders --chipset {chipset or 'sm8550'})")
                    for l in loaders[:3]:
                        v = "✓" if l.verified else "?"
                        print(f"    [{v}] {l.filename} {l.file_size//1024}KB {l.source[:50]}")
                else:
                    print(f"\n⚠ No loaders indexed for {device.chipset}. Run: frp-freedom loaders --scan")
        except Exception:
            pass

    # Show firehose_collection precise query hint
    if device.model:
        print(f"\nTip: precise loader match → frp-freedom loaders --model {device.model}  (hardened query_loader with BIT verdict)")

    return 0


def cmd_unlock(args) -> int:
    devices = _detect()
    device = _pick(devices, args.serial)
    if device is None:
        return 1
    _show(device)

    methods = MethodSelector().select_methods(_device_dict(device))
    if args.tool:
        methods = [m for m in methods if m.tool == args.tool]
    if not methods:
        print(f"No applicable methods for tool {args.tool!r}.")
        return 1

    method: BypassMethod = methods[0]  # ranked by priority
    caps = executor_capabilities()
    if method.function not in caps.get(method.tool, ()):
        print(
            f"unsupported action: {method.tool}.{method.function} — "
            f"executor supports: {', '.join(sorted(caps.get(method.tool, ()))) or 'nothing'}"
        )
        return 1

    params = dict(method.params)
    if "partitions" in params:
        params["partitions"] = ["frp"]  # minimal erase; persist untouched

    payload = {
        "tool": method.tool,
        "function": method.function,
        "params": params,
        "device": _device_dict(device),
        "dry_run": args.dry_run,
    }

    if args.dry_run:
        print(f"DRY RUN — would execute {method.tool}.{method.function} with {json.dumps(params)}")
    elif not args.yes:
        print(f"This erases FRP via {method.tool}.{method.function}. Type {CONFIRM_TOKEN} to confirm.")
        if input("> ") != CONFIRM_TOKEN:
            print("Aborted — nothing was dispatched.")
            return 1
        payload["confirm"] = CONFIRM_TOKEN
    else:
        payload["confirm"] = CONFIRM_TOKEN

    try:
        out = _service(devices).execute(payload)
    except RequestError as exc:
        print(f"request rejected: {exc}")
        return 1

    if out["ok"]:
        print(out.get("message") or f"OK: {method.tool}.{method.function} in {out.get('duration_sec', 0):.1f}s")
        for artifact in out.get("artifacts") or []:
            print(f"  artifact: {artifact}")
        return 0

    print(f"FAILED: {out.get('error', 'unknown error')}")
    return 1


def cmd_backup(args) -> int:
    devices = _detect()
    device = _pick(devices, args.serial)
    if device is None:
        return 1
    _show(device)

    caps = executor_capabilities()
    mediatek = device.chipset_family == "mediatek" or device.connection_type == "brom"
    tool = "mtkclient" if mediatek else "edl"

    if "read_partitions" not in caps.get(tool, ()):
        print(
            f"{tool} backup unavailable — no verified read_partitions implementation. "
            "Manual path: use the full-flash tool's read/backup feature."
        )
        return 1

    try:
        out = _service(devices).execute(
            {"tool": tool, "function": "read_partitions", "params": {"partitions": ["frp", "persist"]},
             "device": _device_dict(device), "dry_run": False}
        )
    except RequestError as exc:
        print(f"request rejected: {exc}")
        return 1

    if out["ok"]:
        print("Backup complete:")
        for artifact in out.get("artifacts") or []:
            print(f"  {artifact}")
        return 0
    print(f"FAILED: {out.get('error', 'unknown error')}")
    return 1


def cmd_loaders(args) -> int:
    """Loader DB: wired to ~/firehose_collection/loader_index.json"""
    from core.loader_db import LoaderDB
    import sys
    sys.path.insert(0, str(Path.home() / "firehose_collection"))
    db = LoaderDB()
    # Try hardened query_loader if model search
    if getattr(args, "model", None):
        try:
            import subprocess, json as _json
            q = [sys.executable, str(Path.home() / "firehose_collection" / "query_loader.py"), args.model]
            if args.bit:
                q += ["--bit", args.bit]
            if args.json:
                q.append("--json")
            if getattr(args, "chipset", None):
                q += ["--chipset", args.chipset]
            # Fallback: try --all for full listing
            result = subprocess.run(q, capture_output=True, text=True, timeout=10)
            print(result.stdout or result.stderr)
            return 0 if result.returncode == 0 else 1
        except Exception as e:
            print(f"query_loader failed: {e} — falling back to simple DB")
    if args.scan:
        print(f"Scanning {db.collection_root} ...")
        loaders = db.scan()
    else:
        if not db.load_index():
            print(f"No index at {db.index_path}, scanning (this takes ~30s) ...")
            loaders = db.scan()
        else:
            loaders = db.loaders
    if not loaders:
        print(f"No loaders found in {db.collection_root}")
        return 1
    # filters
    filtered = loaders
    if args.chipset:
        filtered = [l for l in filtered if args.chipset.lower() in (l.chipset or "").lower() or args.chipset.lower() in l.filename.lower() or args.chipset.lower() in l.source.lower()]
    if args.brand:
        filtered = [l for l in filtered if args.brand.lower() in (l.brand or "").lower() or args.brand.lower() in l.source.lower()]
    if args.bit:
        filtered = [l for l in filtered if l.bit_level == args.bit]
    if args.json:
        import json as _json
        print(_json.dumps([l.__dict__ for l in filtered[:200]], indent=2))
        return 0
    stats = db.stats()
    print(f"Loader DB: {stats['total_loaders']} total, {stats['verified']} verified, types={stats['by_type']}")
    if stats['by_chipset']:
        print(" By chipset:")
        for k,v in sorted(stats['by_chipset'].items()):
            print(f"   {k:15s} {v}")
    print(f"\nFiltered: {len(filtered)} (showing up to 50)")
    for l in filtered[:50]:
        bit = f" BIT{l.bit_level}" if l.bit_level else ""
        print(f"  {l.filename[:45]:45s} {l.chipset or '?':10s} {l.brand or '':8s}{bit} {l.file_size//1024}KB  {l.source[:60]}")
    if len(filtered) > 50:
        print(f"  ... and {len(filtered)-50} more (use --json or filter further)")
    # Hint about firehose_collection tools
    print(f"\nTip: for model-precise match with BIT verdicts: frp-freedom loaders --model SM-S918U --bit 4")
    print(f"      raw firehose DB: ~/firehose_collection/query_loader.py SM-S918U --bit 4 --json")
    return 0


def cmd_samsung(args) -> int:
    """Samsung Download mode via Odin/Loke protocol"""
    try:
        from tools.odin_client import detect_samsung_download, get_pit_and_frp_partitions
    except ImportError as e:
        print(f"odin_client not available: {e}")
        return 1
    if not detect_samsung_download():
        print("No Samsung Download mode device found (need 04e8:685d).")
        print("Enter Download: power off → hold Vol Down → plug USB")
        return 1
    print("✓ Samsung Download mode detected (04e8:685d)")
    if args.action == "pit":
        print("Reading PIT (single Odin session) ...")
        pit, frp_parts = get_pit_and_frp_partitions()
        if not pit:
            print("Failed to read PIT")
            return 1
        print(f"CPU: {pit.cpu_tag}  partitions: {pit.entry_count}")
        for e in pit.entries:
            ro = " (RO)" if e.is_read_only else ""
            print(f"  {e.partition_name:20s} {e.size_bytes:>10,} bytes id={e.identifier:3d}{ro}")
        if frp_parts:
            print("\nFRP partitions found:")
            for p in frp_parts:
                print(f"  ⚠ {p.partition_name}: {p.size_bytes:,} bytes")
        else:
            print("\nNo FRP partitions in PIT")
        return 0
    elif args.action == "backup":
        print("Samsung backup: use Heimdall — odin_client backup not yet wired")
        print("  heimdall dump --part frp --output backups/frp.img")
        return 1
    elif args.action == "erase":
        print("Samsung erase: use Heimdall/Odin — gated behind backup+ERASE confirm in unlock flow")
        return 1
    return 0


def cmd_status(args) -> int:
    print("Tool availability:")
    for name, cls in sorted(EXECUTORS.items()):
        if cls is None:
            print(f"  manual   {name}")
            continue
        exe = get_executor(name)
        if exe is None:
            print(f"  manual    {name}")
            continue
        print(f"  {exe.availability().value:9s} {name}")
    # Also show loader stats
    try:
        from core.loader_db import LoaderDB
        db = LoaderDB()
        if db.load_index():
            s = db.stats()
            print(f"\nLoader DB: {s['total_loaders']} loaders, {s['verified']} verified")
            print(f"  by_type: {s['by_type']}")
            if s['by_chipset']:
                print(f"  by_chipset: {s['by_chipset']}")
        else:
            print(f"\nLoader DB: no index (run: frp-freedom loaders --scan)")
    except Exception as e:
        print(f"\nLoader DB: error {e}")
    # Method count
    try:
        sel = MethodSelector()
        total = sum(len(v) for v in sel.methods_db.values())
        print(f"\nMethod DB: {total} methods across {len(sel.methods_db)} families")
        for fam, ms in sorted(sel.methods_db.items()):
            print(f"  {fam:12s} {len(ms)} methods")
    except Exception:
        pass
    return 0


# ── entry point ───────────────────────────────────────────────────────────


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="frp-freedom", description="Free unified FRP recovery tool")
    sub = parser.add_subparsers(dest="command")

    p_detect = sub.add_parser("detect", help="detect connected devices")
    p_detect.set_defaults(func=cmd_detect)

    p_methods = sub.add_parser("methods", help="list methods for the detected device")
    p_methods.add_argument("--serial")
    p_methods.set_defaults(func=cmd_methods)

    p_unlock = sub.add_parser("unlock", help="execute the best supported method")
    p_unlock.add_argument("--tool")
    p_unlock.add_argument("--serial")
    p_unlock.add_argument("--yes", "-y", action="store_true")
    p_unlock.add_argument("--dry-run", action="store_true")
    p_unlock.set_defaults(func=cmd_unlock)

    p_backup = sub.add_parser("backup", help="backup FRP partitions before erasing")
    p_backup.add_argument("--serial")
    p_backup.set_defaults(func=cmd_backup)

    p_status = sub.add_parser("status", help="show tool availability")
    p_status.set_defaults(func=cmd_status)

    p_loaders = sub.add_parser("loaders", help="list/search firehose loader database (wired to ~/firehose_collection)")
    p_loaders.add_argument("--scan", action="store_true", help="re-scan ~/firehose_collection and rebuild index")
    p_loaders.add_argument("--chipset", help="filter by chipset (e.g. sm8550, sm8450)")
    p_loaders.add_argument("--brand", help="filter by brand (e.g. samsung)")
    p_loaders.add_argument("--bit", help="filter by Samsung BIT level")
    p_loaders.add_argument("--model", help="search by model code (e.g. SM-S918U) — uses hardened query_loader matcher")
    p_loaders.add_argument("--json", action="store_true", help="output JSON")
    p_loaders.set_defaults(func=cmd_loaders)

    p_samsung = sub.add_parser("samsung", help="Samsung Download mode (Odin/Loke) operations")
    p_samsung.add_argument("action", nargs="?", choices=["pit", "backup", "erase"], default="pit", help="pit=read PIT (default)")
    p_samsung.set_defaults(func=cmd_samsung)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
