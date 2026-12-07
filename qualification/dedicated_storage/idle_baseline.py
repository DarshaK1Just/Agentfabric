"""Record a 60-second read-only dedicated-host I/O and pressure baseline."""

import argparse
import json
import time
from pathlib import Path

import psutil


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--storage-path", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    storage = args.storage_path.resolve(strict=True)
    out = args.out.resolve()
    if out.exists() or not out.parent.exists():
        raise FileExistsError("output must be a new file under an existing directory")
    mounts = sorted(psutil.disk_partitions(all=False), key=lambda item: len(item.mountpoint), reverse=True)
    mount = next((item for item in mounts if Path(item.mountpoint) == storage or
                  Path(item.mountpoint) in storage.parents), None)
    if mount is None:
        raise RuntimeError("storage mount not found")
    device = mount.device.rsplit("/", 1)[-1]
    start = time.monotonic()
    with out.open("x") as sink:
        for index in range(61):
            disk = psutil.disk_io_counters(perdisk=True).get(device)
            try:
                pressure = Path("/proc/pressure/io").read_text().splitlines()[0]
            except OSError:
                pressure = None
            sink.write(json.dumps({"unix_ns": time.time_ns(), "monotonic_ns": time.monotonic_ns(),
                                   "device": device, "filesystem": mount.fstype,
                                   "device_io": disk._asdict() if disk else None,
                                   "pressure_io": pressure,
                                   "free_disk_bytes": psutil.disk_usage(storage).free,
                                   "available_memory_bytes": psutil.virtual_memory().available,
                                   "swap_in_bytes": psutil.swap_memory().sin,
                                   "swap_out_bytes": psutil.swap_memory().sout}) + "\n")
            sink.flush()
            if index < 60:
                time.sleep(max(0, start + index + 1 - time.monotonic()))
    print(str(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
