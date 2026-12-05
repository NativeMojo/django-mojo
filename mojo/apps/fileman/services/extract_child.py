"""Limiter for one text-extraction tool run (see services/extract.py).

Run as: python extract_child.py <fsize_bytes> <memory_mb> <cpu_seconds> <tool> <args...>

Sets the resource ceilings, restores the signals Python ignores, then replaces
itself with the tool. The limits survive the exec. Stdlib only, no Django:
this file is executed directly, so nothing here may import ``mojo``.
"""

import os
import signal
import sys


def _limit(resource, what, target):
    # Keep the INHERITED hard limit (renderer/svg_raster.py): an unprivileged
    # process cannot raise it, and hardened hosts are where it is finite.
    try:
        soft, hard = resource.getrlimit(what)
        if hard != resource.RLIM_INFINITY:
            target = min(target, hard)
        resource.setrlimit(what, (target, hard))
    except Exception:
        # macOS refuses RLIMIT_AS; the parent's deadline still holds.
        pass


def main(argv):
    if len(argv) < 5:
        return 2
    fsize = int(argv[1])
    memory_mb = int(argv[2])
    cpu_seconds = int(argv[3])
    tool = argv[4]
    args = argv[5:]
    try:
        import resource
        _limit(resource, resource.RLIMIT_FSIZE, fsize)
        _limit(resource, resource.RLIMIT_AS, memory_mb * 1024 * 1024)
        _limit(resource, resource.RLIMIT_CPU, cpu_seconds)
        _limit(resource, resource.RLIMIT_CORE, 0)
    except ImportError:
        pass
    # Python starts with SIGXFSZ and SIGPIPE ignored, and exec keeps an ignored
    # signal ignored: without this the tool would not stop at the output cap.
    for name in ("SIGXFSZ", "SIGPIPE"):
        sig = getattr(signal, name, None)
        if sig is not None:
            signal.signal(sig, signal.SIG_DFL)
    try:
        os.execvp(tool, [tool] + args)
    except OSError:
        return 127
    return 127


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
