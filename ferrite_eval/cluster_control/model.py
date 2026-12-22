"""The brute-force model of cluster_control.

It stands in scb-problems-fork/cluster_control/tests/_model.py, because the tests have to run without this directory. There is only that one copy.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cluster_control/tests"))

from _model import *  # noqa: E402, F403
from _model import Cluster, Refused, matches, parse_selector, pod_order  # noqa: E402, F401
