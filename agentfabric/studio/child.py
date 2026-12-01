"""Child process that runs the fault-injection phase of a scenario.

It dies with its parent (PR_SET_PDEATHSIG) so a crashed worker can never leave
an orphan holding a journal lock. The parent normally SIGKILLs it at the fault
point; exiting normally means the fault point was never reached (an error).
"""

import ctypes
import signal
import sys

from .scenarios import Spec, run_phase


def main(argv):
    try:
        ctypes.CDLL(None).prctl(1, int(signal.SIGKILL), 0, 0, 0)  # PR_SET_PDEATHSIG
    except Exception:
        pass
    run_phase(Spec.from_json(argv[1]), "inject")
    return 3


if __name__ == "__main__":
    sys.exit(main(sys.argv))
