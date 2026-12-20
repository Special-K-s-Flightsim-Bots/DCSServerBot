from __future__ import annotations

from typing import TYPE_CHECKING

from core import EventListener

if TYPE_CHECKING:
    from .commands import Foothold


class FootholdEventListener(EventListener["Foothold"]):
    """Event listener for the Foothold plugin.

    Version 0.1 has no DCS event handlers yet; the class exists so the plugin follows the
    standard listener registration path on both master and agent nodes.
    """
