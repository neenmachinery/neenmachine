"""Safe blocked-by-default foundation for the home movie library service."""

from .config import (
    DEFAULT_JELLYFIN_API_ORIGIN,
    DEFAULT_MEDIA_ROOT,
    DEFAULT_RESERVE_BYTES,
    DEFAULT_STABLE_SECONDS,
    DEFAULT_WARNING_BYTES,
    CapacityAssessment,
    JellyfinApiOrigin,
    MediaConfig,
    evaluate_capacity,
    load_config,
)
from .jellyfin import JellyfinClient, JellyfinProbeResult, probe_jellyfin
from .mount import (
    LAYOUT_DIRS,
    BootVolumeFacts,
    MediaInitResult,
    MountCheckResult,
    MountGuard,
    VerifiedMount,
)

__all__ = [
    "DEFAULT_JELLYFIN_API_ORIGIN",
    "DEFAULT_MEDIA_ROOT",
    "DEFAULT_RESERVE_BYTES",
    "DEFAULT_STABLE_SECONDS",
    "DEFAULT_WARNING_BYTES",
    "LAYOUT_DIRS",
    "BootVolumeFacts",
    "CapacityAssessment",
    "JellyfinApiOrigin",
    "JellyfinClient",
    "JellyfinProbeResult",
    "MediaConfig",
    "MediaInitResult",
    "MountCheckResult",
    "MountGuard",
    "VerifiedMount",
    "evaluate_capacity",
    "load_config",
    "probe_jellyfin",
]
