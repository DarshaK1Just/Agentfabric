"""Explore: find the shortest run of bad luck that makes an agent pay twice, or say "done" when it is not."""

from .engine import Crash, NotRepeatable, Result, Schedule, explore

__all__ = ["Crash", "NotRepeatable", "Result", "Schedule", "explore"]
