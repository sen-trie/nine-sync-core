import bpy
from bpy.app.translations import pgettext_iface as iface_

from ..common.logger import log


_state = {"active": False, "fraction": 0.0, "text": "", "stage": ""}


def stage_label(stage):
    return (
        "",
        iface_("1/5  Reading project"),
        iface_("2/5  Models and physics"),
        iface_("3/5  Binding SDEF"),
        iface_("4/5  Syncing animation"),
        iface_("5/5  Accessories and FX"),
    )[stage]


# Read by the main panel to draw its bar. The stage text is plain progress, not timing.
def progress_state():
    return _state


def reset_progress():
    _state.update(active=False, fraction=0.0, text="", stage="")


def preview_model():
    # A modal timer may process several models before the next window swap.
    # Draw the completed mesh once, without processing input inside the import.
    try:
        views = [area for area in bpy.context.screen.areas if area.type == "VIEW_3D"]
        if not views:
            return
        bpy.context.view_layer.update()
        for area in views:
            area.tag_redraw()
        bpy.ops.wm.redraw_timer(type="DRAW_WIN_SWAP", iterations=1)
    except (AttributeError, ReferenceError, RuntimeError) as error:
        log.debug("Model preview unavailable: %s", error)


# For work inside one tick (a hook's ctx.progress): updates what the panel bar reads.
# It never starts or ends a Blender progress session; Core's SyncProgress owns that.
# Redrawing waits for the next tick.
def note_progress(fraction, text=""):
    try:
        fraction = float(fraction)
    except (TypeError, ValueError):
        return
    if _state["active"]:
        _state["fraction"] = max(_state["fraction"], min(max(fraction, 0.0), 1.0))
        if text:
            _state["text"] = str(text)


# Blender's cursor progress, the status bar text and the panel bar, driven as one. The
# fraction only ever rises, and end() is safe to call twice from a finally block.
class SyncProgress:
    def __init__(self):
        self.manager = None
        self.workspace = None

    def begin(self):
        self.manager = bpy.context.window_manager
        self.workspace = bpy.context.workspace
        _state.update(active=True, fraction=0.0, text="", stage="")
        if self.manager is not None:
            self.manager.progress_begin(0, 1000)

    def update(self, fraction, text, stage=0):
        _state["fraction"] = max(_state["fraction"], min(fraction, 1.0))
        _state["text"] = text
        _state["stage"] = stage_label(stage) if stage else ""
        if self.manager is not None:
            self.manager.progress_update(int(_state["fraction"] * 1000))
        if self.workspace is not None:
            if stage:
                text = _state["stage"] + " · " + text
            self.workspace.status_text_set("NineSync: %s (Esc to cancel)" % text)

    def end(self):
        manager, workspace = self.manager, self.workspace
        self.manager = self.workspace = None
        reset_progress()
        # After a file load these can be freed; there is then nothing left to release.
        try:
            if manager is not None:
                manager.progress_end()
            if workspace is not None:
                workspace.status_text_set(None)
        except ReferenceError:
            pass
