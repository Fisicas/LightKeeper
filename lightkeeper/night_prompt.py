"""The operator choices offered before a scheduled nighttime acquisition."""
import math
import time


def seconds_remaining(deadline):
    return max(0, math.ceil(deadline - time.time()))


def question(seconds):
    return ("Prepare a covered detector dark for analysis? Choose Yes before touching the fiber. "
            "The recorder will pause and ask you to remove the fiber and cover the spectrometer opening.\n\n"
            f"Time remaining: {seconds} seconds. If you decline or time runs out without Yes, "
            "leave the fiber connected. LightKeeper will save a raw spectrum that may contain outdoor "
            "light pollution. It is archived for later analysis and excluded from background subtraction.")


YES = "Yes — prepare covered dark"
NO = "Save raw spectrum now"
COVER = "Recorder paused. Remove the fiber and fully cover the spectrometer opening, then confirm to record the detector dark."
COVERED = "Fiber removed and port covered — record"
RESTORE = "Uncover the spectrometer opening and restore the fiber to its measurement position before continuing."
RESTORED = "Fiber restored and port open — continue"
