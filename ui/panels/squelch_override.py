"""ui/panels/squelch_override.py — "Squelch: Default / On / Off" choice.

Shared by the Bands editor and the Channels tab.  Maps the three-state
choice to the ``squelch_enabled`` override on a band or channel:
Default → ``None`` (use the global setting), On → ``True``, Off → ``False``.
"""

from __future__ import annotations

from typing import Optional

import wx

# Index order matches _VALUES below.
_LABELS = (N_("Default"), N_("On"), N_("Off"))
_VALUES = (None, True, False)


def make_squelch_choice(parent: wx.Window, name: str) -> wx.Choice:
    """Create the three-state squelch choice (selection: Default)."""
    ctrl = wx.Choice(parent, choices=[_(label) for label in _LABELS], name=name)
    ctrl.SetSelection(0)
    return ctrl


def set_squelch_choice(ctrl: wx.Choice, value: Optional[bool]) -> None:
    """Select the entry for *value* (None / True / False)."""
    ctrl.SetSelection(_VALUES.index(value) if value in _VALUES else 0)


def get_squelch_choice(ctrl: wx.Choice) -> Optional[bool]:
    """Return the override for the current selection."""
    sel = ctrl.GetSelection()
    return _VALUES[sel] if 0 <= sel < len(_VALUES) else None
