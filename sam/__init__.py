"""Magic wand (Segment Anything) support for PermafrostLabel.

Public surface:
    SAMConfig     - dataclass config, no CLI flags
    WandService   - the object the Flask app holds
    BasemapSpec   - basemap registry entry for free-labelling mode
"""

from .config import DEFAULT_BASEMAPS, BasemapSpec, SAMConfig
from .service import WandDisabled, WandService

__all__ = [
    "SAMConfig",
    "WandService",
    "WandDisabled",
    "BasemapSpec",
    "DEFAULT_BASEMAPS",
]
