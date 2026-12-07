"""L1 Local RTX 5070 Ti Vulkan `llama.cpp` package (`models`, `sidecar`)."""

from wsc.gpu.models import (
    BLOCKED_NONCOMMERCIAL_MODELS,
    check_model_allowed,
    discover_models,
    find_llama_server,
    free_vram_mib,
    probe_vulkan,
)
from wsc.gpu.sidecar import VulkanSidecar, get_sidecar, shutdown_all

__all__ = [
    "BLOCKED_NONCOMMERCIAL_MODELS",
    "VulkanSidecar",
    "check_model_allowed",
    "discover_models",
    "find_llama_server",
    "free_vram_mib",
    "get_sidecar",
    "probe_vulkan",
    "shutdown_all",
]
