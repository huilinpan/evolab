"""Local environment inventory only. Does not start an engine or change settings."""
from datetime import datetime, timezone
from pathlib import Path
import os
import platform
import sys

from evolab.contracts import digest
from evolab.runner.docker import IMAGE, OPTIONS


def _text(path):
    try:
        return Path(path).read_text(encoding="utf8")[:4096].strip()
    except (OSError, UnicodeError):
        return None


def _linux():
    cpu = _text("/proc/cpuinfo") or ""
    model = next((l.split(":", 1)[1].strip() for l in cpu.splitlines()
                  if l.startswith("model name") and ":" in l), None)
    group = _text("/proc/self/cgroup") or ""
    name = next((l[3:] for l in group.splitlines() if l.startswith("0::")), None)
    cgroup = None
    if name and name.startswith("/") and ".." not in Path(name).parts:
        root = Path("/sys/fs/cgroup") / name.lstrip("/")
        cgroup = {k: _text(root/k) for k in ("cpu.max","cpu.stat","cpuset.cpus.effective","memory.max")}
    try:
        cpus = sorted(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        cpus = None
    load = (_text("/proc/loadavg") or "").split()
    topology = []
    for cpu in cpus or []:
        base = Path(f"/sys/devices/system/cpu/cpu{cpu}")
        topology.append(dict(logical=cpu, package=_text(base/"topology/physical_package_id"),
                             core=_text(base/"topology/core_id"),
                             siblings=_text(base/"topology/thread_siblings_list"),
                             governor=_text(base/"cpufreq/scaling_governor")))
    return dict(cpu_model=model, affinity=cpus, cgroup_v2=cgroup, loadavg=load[:3] or None,
                topology=topology or None,
                governor_cpu0=_text("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor"),
                wsl="microsoft" in platform.release().lower())


def _core_records(data, pointer_bytes):
    """Decode RelationProcessorCore entries. CPU numbers are local to each group."""
    rows = []
    offset = 0
    stride = pointer_bytes + 8
    def number(start, size):
        return int.from_bytes(data[offset+start:offset+start+size], "little")
    while offset < len(data):
        length, groups = number(4,4), number(30,2)
        if (number(0,4) != 0 or not groups or length < 32 + groups*stride
                or offset + length > len(data)):
            return None
        threads = []
        for n in range(groups):
            start = 32 + stride*n
            group = number(start+pointer_bytes,2)
            mask = number(start,pointer_bytes)
            threads.extend([group,i] for i in range(pointer_bytes*8) if mask & (1 << i))
        if not threads:
            return None
        rows.append(dict(efficiency_class=number(9,1), threads=threads))
        offset += length
    return sorted(rows, key=lambda row: row["threads"]) or None


def _windows():
    import ctypes
    from ctypes import wintypes
    import winreg

    info = dict(cpu_model=None, affinity=None, ac_power=None, topology=None, system_ticks=None)
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
            info["cpu_model"] = winreg.QueryValueEx(key, "ProcessorNameString")[0].strip()
    except OSError:
        pass
    lib = ctypes.WinDLL("kernel32", use_last_error=True)
    lib.GetCurrentProcess.restype = wintypes.HANDLE
    mask, available = ctypes.c_size_t(), ctypes.c_size_t()
    lib.GetProcessAffinityMask.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_size_t),
                                         ctypes.POINTER(ctypes.c_size_t)]
    if lib.GetProcessAffinityMask(lib.GetCurrentProcess(), ctypes.byref(mask), ctypes.byref(available)) and mask.value:
        info["affinity"] = [i for i in range(mask.value.bit_length()) if mask.value & (1 << i)]
    status = (ctypes.c_ubyte * 12)()
    if lib.GetSystemPowerStatus(ctypes.byref(status)) and status[0] in (0,1):
        info["ac_power"] = bool(status[0])
    size = wintypes.DWORD()
    lib.GetLogicalProcessorInformationEx(0, None, ctypes.byref(size))
    if 0 < size.value <= 4*1024*1024:
        data = ctypes.create_string_buffer(size.value)
        if lib.GetLogicalProcessorInformationEx(0, data, ctypes.byref(size)):
            info["topology"] = _core_records(data.raw[:size.value], ctypes.sizeof(ctypes.c_size_t))
    idle, kernel, user = (ctypes.c_uint64() for _ in range(3))
    if lib.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
        info["system_ticks"] = dict(idle=idle.value, kernel_including_idle=kernel.value,
                                    user=user.value, unit="100ns")
    return info


def snapshot():
    system = platform.system()
    details = _windows() if system=="Windows" else _linux() if system=="Linux" else {}
    lock = Path(__file__).resolve().parents[2]/"runs"/".timing-lock"
    lease_marker = lock.exists() if Path(__file__).resolve().parents[1].name=="src" else None
    return dict(schema="environment-v1", observed_utc=datetime.now(timezone.utc).isoformat(),
                os=system, release=platform.release(), machine=platform.machine(),
                python=sys.version.split()[0], logical_cpus=os.cpu_count(), process_host=details,
                timing_marker_present=lease_marker,
                configured_runner=dict(image=IMAGE, options_digest=digest(OPTIONS)),
                runtime_observed=False, admission="not_evaluated")
