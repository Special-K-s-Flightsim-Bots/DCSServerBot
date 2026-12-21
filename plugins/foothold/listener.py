from __future__ import annotations

from typing import TYPE_CHECKING

from core import EventListener

if TYPE_CHECKING:
    from .report import Foothold


class FootholdEventListener(EventListener["Foothold"]):
    """Event listener for the Foothold plugin.

    The report plugin handles no DCS events; the class exists so the plugin follows the
    standard listener registration path on both master and agent nodes.
    """
