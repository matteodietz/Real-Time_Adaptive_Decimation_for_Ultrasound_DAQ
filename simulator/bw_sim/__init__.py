"""Harness for the iterative bandwidth-estimation study.

Data comes from real PICMUS acquisitions (``picmus``). The analytic
``signal_model`` is kept for reference but no longer drives any script.
"""

from .signal_model import (
    HALF_WIDTH_6DB,
    HALF_WIDTH_30DB,
    ChannelModel,
    Lobe,
    Transducer,
    generate_windows,
    half_width_factor,
)
from .apu import ApuConfig, CycleResult, Scene, run_cycle
from .fpga_model import (
    FpgaReport,
    HardwareConfig,
    WindowResult,
    bin_frequencies,
    edge_reports,
    peak_report,
    process_window,
)

__all__ = [
    "ApuConfig",
    "CycleResult",
    "Scene",
    "run_cycle",
    "HALF_WIDTH_6DB",
    "HALF_WIDTH_30DB",
    "ChannelModel",
    "Lobe",
    "Transducer",
    "generate_windows",
    "half_width_factor",
    "FpgaReport",
    "HardwareConfig",
    "WindowResult",
    "bin_frequencies",
    "edge_reports",
    "peak_report",
    "process_window",
]
