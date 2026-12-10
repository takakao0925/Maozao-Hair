import json
import math
import random

import bmesh
import bpy
from bpy.props import (
    StringProperty,
    BoolProperty,
    EnumProperty,
    FloatProperty,
    IntProperty,
    PointerProperty,
)
from bpy.app.handlers import persistent
from bpy.types import Operator, Panel, PropertyGroup
import gpu
from bpy_extras import view3d_utils
from gpu_extras.batch import batch_for_shader
from mathutils import Vector

STRANDS_NAME = "Hair_Ribbons"
VGROUP_NAME = "HairThickness"
MOD_NAME = "Hair Thickness"

# per-vertex attributes written on the ribbon mesh
ATTR_STRAND = "hair_strand"   # int   strand id
ATTR_ROW = "hair_row"         # int   row index along the strand (root -> tip)
ATTR_COL = "hair_col"         # int   column index across the width
ATTR_U = "hair_u"             # float -1..1 across the width
ATTR_T = "hair_t"             # float 0..1 along the strand


# ----------------------------------------------------------------------------
# Thickness callbacks (defined before settings)
# ----------------------------------------------------------------------------

DEFAULT_WIDTH_POINTS = [(0.0, 0.63), (0.253, 1.0), (0.582, 0.87), (0.8403, 0.4812), (1.0, 0.0)]

# curve presets: (key, label, description, points)
WIDTH_PRESETS = [
    ('DEFAULT', "Default", "Steep arch: widest near the root, then falling away to a thin tip", DEFAULT_WIDTH_POINTS),
    ('STRAIGHT', "Straight Hair", "Almost the same width all the way; the end narrows slightly but stays blunt",
     [(0.0, 0.35), (0.24, 0.42), (0.5622, 0.4062), (0.82, 0.26), (1.0, 0.12)]),
    ('FLAT', "Flat", "Exactly the same width from root to tip",
     [(0.0, 0.40), (0.5, 0.40), (1.0, 0.40)]),
    ('DROPLET', "Droplet", "Rounded bulge near the root, then a long taper to a sharp tip",
     [(0.0, 0.37), (0.255, 0.56), (0.54, 0.40), (0.79, 0.18), (1.0, 0.0)]),
    ('SPINDLE', "Spindle", "Pointed at both ends, fullest in the middle",
     [(0.0, 0.0), (0.27, 0.62), (0.5, 0.85), (0.73, 0.62), (1.0, 0.0)]),
    ('POINTED', "Pointed Tip", "Narrows steadily to a sharp tip",
     [(0.0, 0.30), (0.2, 0.40), (0.5, 0.32), (0.8, 0.14), (1.0, 0.0)]),
]


def preset_points(key):
    for k, _label, _desc, pts in WIDTH_PRESETS:
        if k == key:
            return pts
    return DEFAULT_WIDTH_POINTS


def leave_edit_mode(context):
    """Starting another step ends the hairnet edit: back to Object Mode, hairnet deselected."""
    try:
        if context.mode != 'OBJECT':
            net = context.scene.hair_tool.hairnet
            eo = context.edit_object
            if eo is not None and eo == net:
                bpy.ops.object.mode_set(mode='OBJECT')
                if net is not None and net.name in context.view_layer.objects:
                    net.select_set(False)
    except Exception as exc:
        print("Maozao Hair: could not leave Edit Mode:", exc)


def _mode_ok(context):
    """OBJECT mode, or Edit Mode on the hairnet (the tool leaves it by itself)."""
    if context.mode == 'OBJECT':
        return True
    net = context.scene.hair_tool.hairnet
    return context.mode == 'EDIT_MESH' and net is not None and context.edit_object == net


def _width_shape_update(self, context):
    leave_edit_mode(context)
    try:
        reset_width_mapping(ensure_width_curve().mapping, preset_points(self.width_shape))
    except Exception as exc:
        print("Maozao Hair: width preset failed:", exc)


def _adjust_tab_update(self, context):
    if self.adjust_tab == 'VERTEX' and not self.adj_for_thickness:
        self.adj_strand = -1


def _row_width_get(self):
    try:
        obj = get_strands_object(bpy.context, create=False)
        rows = strand_row_indices(obj.data, self.adj_strand)
        r = min(max(self.adj_row, 1), len(rows)) - 1
        return strand_row_width(obj, rows[r])
    except Exception:
        return 0.0


def _row_width_set(self, value):
    try:
        ctx = bpy.context
        obj = get_strands_object(ctx, create=False)
        rows = strand_row_indices(obj.data, self.adj_strand)
        r = min(max(self.adj_row, 1), len(rows)) - 1
        scale_row_width(ctx, obj, rows[r], max(value, 1e-5), row_side_direction(obj, rows, r))
        obj.data.update()
        commit_strand_edit(obj, self.adj_strand)
    except Exception as exc:
        print("Maozao Hair: row width edit failed:", exc)


SHAPE_CHOICES = ['GLOBAL', 'DIAMOND', 'ROUND', 'TRAPEZOID']


def _ovr_get(self, key, default):
    try:
        obj = get_strands_object(bpy.context, create=False)
        return read_overrides(obj).get(str(self.adj_strand), {}).get(key, default)
    except Exception:
        return default


def _ovr_set(self, key, value):
    try:
        ctx = bpy.context
        obj = get_strands_object(ctx, create=False)
        if obj is None or self.adj_strand < 0:
            return
        d = read_overrides(obj)
        d.setdefault(str(self.adj_strand), {})[key] = value
        write_overrides(obj, d)
        if obj.modifiers.get(MOD_NAME):
            apply_thickness(ctx, create=False, weights=True)
    except Exception as exc:
        print("Maozao Hair: strand thickness edit failed:", exc)


def _str_shape_get(self):
    v = _ovr_get(self, 'shape', 'GLOBAL')
    return SHAPE_CHOICES.index(v) if v in SHAPE_CHOICES else 0


def _str_shape_set(self, value):
    _ovr_set(self, 'shape', SHAPE_CHOICES[value])


def _smooth_update(self, context):
    """Smooth toggle / slider: rebuild the strokes live so the result is visible right away."""
    leave_edit_mode(context)
    try:
        apply_smoothing_live(context)
    except Exception as exc:
        print("Maozao Hair: live smoothing failed:", exc)


def _thickness_mod_update(self, context):
    leave_edit_mode(context)
    apply_thickness(context, create=False, weights=True)


def sync_manual_from_sample(s):
    """Make the manual Max Width follow the sampled edge (numeric baseline)."""
    s.mid_width = s.sampled_width


def _sample_update(self, context):
    leave_edit_mode(context)
    if self.sample_done:
        sync_manual_from_sample(self)


def _thickness_weights_update(self, context):
    leave_edit_mode(context)
    apply_thickness(context, create=False, weights=True)


# ----------------------------------------------------------------------------
# Settings
# ----------------------------------------------------------------------------

def _mesh_poll(self, obj):
    return obj.type == 'MESH'


class HairToolSettings(PropertyGroup):
    hairnet: PointerProperty(
        name="Hairnet",
        description="Mesh surface strands are drawn onto (shape it like the hair volume)",
        type=bpy.types.Object,
        poll=_mesh_poll,
    )
    strands: PointerProperty(
        name="Ribbons",
        description="Mesh object that holds the drawn hair ribbons",
        type=bpy.types.Object,
    )

    # --- hairnet generator ---
    net_segments: IntProperty(
        name="Vertical Lines",
        description="Number of vertical grid lines around the hairnet",
        default=24, min=3, max=128,
    )
    net_dome_rings: IntProperty(
        name="Dome Rings",
        description="Number of horizontal rings on the rounded top part",
        default=8, min=1, max=64,
    )
    net_body_rings: IntProperty(
        name="Body Rings",
        description="Number of horizontal rings on the straight lower part",
        default=4, min=1, max=64,
    )
    net_radius: FloatProperty(
        name="Radius", description="Radius of the hairnet",
        default=0.1, min=0.001, soft_max=1.0, unit='LENGTH',
    )
    net_body_height: FloatProperty(
        name="Body Height", description="Height of the straight lower part",
        default=0.08, min=0.0, soft_max=1.0, unit='LENGTH',
    )

    # --- step 1: ribbon ---
    point_count: IntProperty(
        name="Rows per Strand",
        description="Number of vertex rows along each ribbon (root to tip)",
        default=8, min=2, max=64,
    )
    width_points: IntProperty(
        name="Width Points",
        description=("Vertices across the ribbon width. 3 = left edge, center, right edge (diamond / triangle). "
                     "Use 5 or more for Round or Trapezoid thickness shapes"),
        default=3, min=2, max=17,
    )
    mid_width: FloatProperty(
        name="Max Width",
        description="Full ribbon width where the width curve reaches 1 (the shape comes from the curve)",
        default=0.020, min=0.0, soft_max=0.1, unit='LENGTH', precision=4,
    )
    width_mode: EnumProperty(
        name="Width Source",
        items=[
            ('SAMPLE', "Sample", "Take the widest width from an existing edge you click on"),
            ('MANUAL', "Manual", "Type the widths directly"),
        ],
        default='SAMPLE',
    )
    sample_done: BoolProperty(
        name="Edge Sampled",
        description="True once an edge has been selected for width sampling",
        default=False,
    )
    sampled_width: FloatProperty(
        name="Sampled Edge Length",
        description="Length of the edge you sampled (world units)",
        default=0.02, min=0.0, soft_max=0.2, unit='LENGTH', precision=4,
        update=_sample_update,
    )
    mid_random: FloatProperty(
        name="Variation",
        description="Random width variation from strand to strand (0% = all the same width)",
        default=25.0, min=0.0, max=100.0, subtype='PERCENTAGE', precision=0,
    )
    seed: IntProperty(name="Seed", default=1, min=0)

    surface_offset: FloatProperty(
        name="Height above Hairnet",
        description=("How far the ribbons float above the hairnet surface. "
                     "0 = exactly on the hairnet (can flicker where they overlap)"),
        default=0.002, soft_min=-0.05, soft_max=0.05, unit='LENGTH', precision=4,
    )
    use_smooth: BoolProperty(
        name="Smooth",
        description="On: show the smoothed strokes. Off: show the strokes exactly as you drew them (updates all strands live)",
        default=True,
        update=_smooth_update,
    )
    smooth_amount: FloatProperty(
        name="Smoothness",
        description="How strongly the strokes are smoothed (100% = very smooth, ends stay in place). Updates all strands live",
        default=40.0, min=0.0, max=100.0, subtype='PERCENTAGE', precision=0,
        update=_smooth_update,
    )
    adjust_tab: EnumProperty(
        name="Adjust Mode",
        items=[
            ('VERTEX', "Vertex", "Move centerline rows or single vertices by dragging"),
            ('WIDTH', "Width", "Pick a strand, pick one of its rows, set that row's width"),
            ('CURVE', "Curve", "Pick a strand and shape its width along the strand with a curve"),
        ],
        default='VERTEX',
        update=_adjust_tab_update,
    )
    open_step: StringProperty(
        name="Open Step", description="Which step is expanded (only one at a time)", default="hairnet",
    )
    piece_name: StringProperty(
        name="Name",
        description="Name of the finished hair piece object (Blender adds .001, .002 ... when it already exists)",
        default="HairPiece",
    )
    adj_strand: IntProperty(name="Selected Strand", default=-1)
    adj_for_thickness: BoolProperty(default=False)
    str_shape: EnumProperty(
        name="Shape",
        description="Thickness profile of the selected strand only",
        items=[
            ('GLOBAL', "Same as Step 5", "Use the shape chosen in Step 5"),
            ('DIAMOND', "Diamond", "Pointed ridge in the middle"),
            ('ROUND', "Round", "Rounded cross-section"),
            ('TRAPEZOID', "Trapezoid", "Flat top with sloped sides"),
        ],
        get=_str_shape_get, set=_str_shape_set,
    )
    str_thickness: FloatProperty(
        name="Thickness", description="Maximum thickness of the selected strand only",
        get=lambda self: _ovr_get(self, 'thickness', self.thickness),
        set=lambda self, v: _ovr_set(self, 'thickness', v),
        min=0.0, soft_max=0.05, unit='LENGTH', precision=4,
    )
    str_edge: FloatProperty(
        name="Edge Thickness", description="Thickness at the edges of the selected strand (% of its thickness)",
        get=lambda self: _ovr_get(self, 'edge', self.edge_thickness),
        set=lambda self, v: _ovr_set(self, 'edge', v),
        min=0.0, max=100.0, subtype='PERCENTAGE', precision=0,
    )
    str_tip: FloatProperty(
        name="Thinner at Tip", description="How much the selected strand thins out towards its tip",
        get=lambda self: _ovr_get(self, 'tip', self.tip_thin),
        set=lambda self, v: _ovr_set(self, 'tip', v),
        min=0.0, max=100.0, subtype='PERCENTAGE', precision=0,
    )
    adj_row: IntProperty(name="Row", description="Which row (1 = root) of the selected strand",
                         default=1, min=1, max=64)
    adj_row_width: FloatProperty(
        name="Row Width",
        description="Width of the selected row of the selected strand (the row keeps its center)",
        get=_row_width_get, set=_row_width_set,
        min=0.0, soft_max=0.1, unit='LENGTH', precision=4,
    )
    adj_curve_max: FloatProperty(
        name="Max Width",
        description="Width where the curve below equals 1 (starts as the strand's widest row)",
        default=0.02, min=0.0, soft_max=0.1, unit='LENGTH', precision=4,
    )
    snap_to_net: BoolProperty(
        name="Snap to Hairnet",
        description=("On: dragged points stay locked on the hairnet surface. "
                     "Off: points move freely in the view plane, so they can leave the hairnet"),
        default=True,
    )
    smooth_adjusted: BoolProperty(
        name="Smooth Adjusted",
        description=("Also smooth the strands you edited by hand in Step 4 (the number on the right is how many "
                     "there are). Smoothing starts from the shape you left them in, so Smoothness 0% gives that "
                     "shape back. Turn off to leave hand-adjusted strands exactly as they are"),
        default=True,
        update=_smooth_update,
    )
    min_step: IntProperty(
        name="Stroke Spacing (px)",
        description=("How many pixels the mouse must move before a new point is recorded while drawing. "
                     "Small = follows your hand closely, large = rougher line"),
        default=4, min=1, max=50,
    )
    mirror_x: BoolProperty(
        name="Mirror X",
        description="Also create a mirrored strand across the world X axis",
        default=False,
    )
    only_selected: BoolProperty(
        name="Selected Only",
        description="Rebuild only ribbons with selected vertices; all if none",
        default=True,
    )

    # --- step 2: thickness ---
    thickness: FloatProperty(
        name="Thickness", description="Maximum thickness (at the ribbon center)",
        default=0.004, min=0.0, soft_max=0.05, unit='LENGTH', precision=4,
        update=_thickness_mod_update,
    )
    edge_thickness: FloatProperty(
        name="Edge Thickness",
        description="Thickness at the ribbon edges as a percentage of the maximum (0% = razor thin)",
        default=5.0, min=0.0, max=100.0, subtype='PERCENTAGE', precision=0,
        update=_thickness_mod_update,
    )
    thickness_shape: EnumProperty(
        name="Shape",
        description="Cross-section of the hair across its width",
        items=[
            ('DIAMOND', "Diamond", "Flat diamond: thickest in the middle, pointed edges"),
            ('ROUND', "Round", "Rounded, lens-like cross-section"),
            ('TRAPEZOID', "Trapezoid", "Flat top, sloped sides"),
            ('TRIANGLE', "Triangle", "Flat on the hairnet side, ridge on the outside"),
            ('INV_TRIANGLE', "Inverted Triangle", "Flat on the outside, ridge towards the hairnet"),
        ],
        default='TRIANGLE',
        update=_thickness_weights_update,
    )
    width_shape: EnumProperty(
        name="Shape",
        description="Starting shape of the width curve. Pick one, then fine-tune the points below",
        items=[(k, label, desc) for k, label, desc, _pts in WIDTH_PRESETS],
        default='DEFAULT',
        update=_width_shape_update,
    )
    tip_thin: FloatProperty(
        name="Thinner at Tip",
        description="How much the thickness fades towards the tip of each strand",
        default=50.0, min=0.0, max=100.0, subtype='PERCENTAGE', precision=0,
        update=_thickness_weights_update,
    )


# ----------------------------------------------------------------------------
# Math helpers
# ----------------------------------------------------------------------------

def smoothstep(x):
    x = max(0.0, min(1.0, x))
    return x * x * (3.0 - 2.0 * x)


# --- width curve (Blender's own curve editor, stored in a hidden node group) ---

WIDTH_TREE = "Maozao_HairWidth"
WIDTH_NODE = "WidthCurve"
def reset_width_mapping(mapping, points=None):
    """Put the width curve to a preset shape (default: root-thick-tip)."""
    points = points or DEFAULT_WIDTH_POINTS
    mapping.use_clip = True
    mapping.clip_min_x, mapping.clip_max_x = 0.0, 1.0
    mapping.clip_min_y, mapping.clip_max_y = 0.0, 1.0
    curve = mapping.curves[0]
    while len(curve.points) > 2:
        curve.points.remove(curve.points[-1])
    curve.points[0].location = points[0]
    curve.points[1].location = points[-1]
    for x, y in points[1:-1]:
        curve.points.new(x, y)
    mapping.update()


def get_width_node():
    tree = bpy.data.node_groups.get(WIDTH_TREE)
    return tree.nodes.get(WIDTH_NODE) if tree is not None else None


def ensure_width_curve():
    """Create the hidden width-curve datablock if needed (call from operators/timers, not draw)."""
    tree = bpy.data.node_groups.get(WIDTH_TREE)
    if tree is None or tree.bl_idname != 'ShaderNodeTree':
        tree = bpy.data.node_groups.new(WIDTH_TREE, 'ShaderNodeTree')
        tree.use_fake_user = True
    node = tree.nodes.get(WIDTH_NODE)
    if node is None:
        node = tree.nodes.new('ShaderNodeFloatCurve')
        node.name = WIDTH_NODE
        reset_width_mapping(node.mapping)
    return node


def _fallback_width(t):
    pts = DEFAULT_WIDTH_POINTS
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if t <= x1:
            f = 0.0 if x1 == x0 else (t - x0) / (x1 - x0)
            return y0 + (y1 - y0) * f
    return pts[-1][1]


def width_curve_function():
    """Return f(t) -> 0..1 width factor from the curve editor (t: 0 root, 1 tip)."""
    node = get_width_node()
    if node is None:
        return _fallback_width
    mapping = node.mapping
    mapping.initialize()
    curve = mapping.curves[0]
    return lambda t: mapping.evaluate(curve, t)


def smooth_polyline(pts, iters):
    pts = [p.copy() for p in pts]
    for _ in range(iters):
        if len(pts) < 3:
            break
        new = [pts[0]]
        for i in range(1, len(pts) - 1):
            new.append((pts[i - 1] + pts[i] * 2.0 + pts[i + 1]) * 0.25)
        new.append(pts[-1])
        pts = new
    return pts


def resample_multi(points, count, *extras):
    """Resample `points` to `count` rows evenly spaced by arc length.

    `extras` are same-length lists of Vectors interpolated with the same parameters.
    Returns [points, *extras] resampled.
    """
    n = len(points)
    lengths = [0.0]
    for a, b in zip(points, points[1:]):
        lengths.append(lengths[-1] + (b - a).length)
    total = lengths[-1]
    lists = [points] + list(extras)
    if n == 1 or total <= 1e-9:
        return [[l[0].copy() for _ in range(count)] for l in lists]
    out = [[] for _ in lists]
    j = 0
    for i in range(count):
        target = total * i / (count - 1)
        while j < n - 2 and lengths[j + 1] < target:
            j += 1
        seg = lengths[j + 1] - lengths[j]
        f = 0.0 if seg <= 1e-12 else (target - lengths[j]) / seg
        for k, l in enumerate(lists):
            out[k].append(l[j].lerp(l[j + 1], f))
    return out


def ribbon_sides(centers, normals):
    """Side vector per row: S = T x N (so the face normal S x T equals N)."""
    n = len(centers)
    sides = []
    for i in range(n):
        a = centers[max(i - 1, 0)]
        b = centers[min(i + 1, n - 1)]
        t = b - a
        if t.length < 1e-9:
            t = Vector((0, 0, -1))
        t.normalize()
        nrm = normals[i].copy()
        nrm = nrm - t * t.dot(nrm)
        if nrm.length < 1e-6:
            nrm = Vector((0, 0, 1)) - t * t.z
            if nrm.length < 1e-6:
                nrm = Vector((1, 0, 0))
        nrm.normalize()
        s = t.cross(nrm)
        if s.length < 1e-9:
            s = Vector((1, 0, 0))
        s.normalize()
        sides.append(s)
    return sides


def max_width(s):
    """Full width at curve value 1, according to the Width Source option."""
    if s.width_mode == 'SAMPLE' and s.sample_done:
        return s.sampled_width
    return s.mid_width


def strand_widths(s, count, rng):
    scale = max_width(s) * (1.0 + (rng.random() * 2.0 - 1.0) * s.mid_random / 100.0)
    scale = max(scale, 0.0)
    f = width_curve_function()
    # kept above zero so every face stays a quad
    return [max(scale * f(i / (count - 1)), 1e-5) for i in range(count)]


def nearest_edge(obj, local_loc, poly_index):
    """Edge of polygon `poly_index` closest to `local_loc`: (vertex0, vertex1, world length)."""
    me = obj.data
    poly = me.polygons[poly_index]
    mw = obj.matrix_world
    best = None
    for ek in poly.edge_keys:
        a = me.vertices[ek[0]].co
        b = me.vertices[ek[1]].co
        ab = b - a
        denom = ab.length_squared
        t = 0.0 if denom < 1e-18 else max(0.0, min(1.0, (local_loc - a).dot(ab) / denom))
        d = (local_loc - (a + ab * t)).length
        if best is None or d < best[0]:
            best = (d, ek[0], ek[1])
    _d, v0, v1 = best
    length = ((mw @ me.vertices[v0].co) - (mw @ me.vertices[v1].co)).length
    return v0, v1, length


def nearest_edge_length(obj, local_loc, poly_index):
    """World-space length of the edge of polygon `poly_index` closest to `local_loc`."""
    return nearest_edge(obj, local_loc, poly_index)[2]


# --- viewport preview: hovered hairnet edge while sampling, stroke while drawing ---

_HOVER = {"edge": None}          # (v0, v1) while the sample tool is hovering
_STROKE = {"pts": []}            # world-space stroke being drawn (live preview)
_TOOL = {"token": 0}             # only the most recently started modal tool stays alive
_DRAW = {"handle": None, "failed": False}
STROKE_COLOR = (0.1, 0.85, 1.0, 1.0)         # cyan
EDGE_HOVER_COLOR = (1.0, 0.9, 0.2, 1.0)      # yellow preview


def viewport_region_at(area, event):
    """The 3D viewport region under the mouse, or None when the mouse is over the sidebar,
    toolbar or a header. (With Region Overlap the viewport region also lies under the sidebar,
    so a plain rectangle test would swallow clicks meant for the UI.)"""
    mx, my = event.mouse_x, event.mouse_y
    for r in area.regions:
        if r.type != 'WINDOW' and r.width > 1 and r.height > 1:
            if r.x <= mx < r.x + r.width and r.y <= my < r.y + r.height:
                return None
    for r in area.regions:
        if r.type == 'WINDOW' and r.x <= mx < r.x + r.width and r.y <= my < r.y + r.height:
            return r
    return None


def _new_tool_token():
    _TOOL["token"] += 1
    return _TOOL["token"]


_ACTIVE = {"name": None, "token": -1}     # which interactive tool is running (for the pressed-button look)


def tool_active(name):
    return _ACTIVE["name"] == name and _ACTIVE["token"] == _TOOL["token"]


def _set_active(context, name, token):
    _ACTIVE["name"], _ACTIVE["token"] = name, token
    if context.area is not None:
        context.area.tag_redraw()


def _toggle_off(context, name):
    """Pressing the (highlighted) button of a running tool again switches the tool off."""
    if not tool_active(name):
        return False
    _new_tool_token()                    # the running modal notices and stops itself
    _ACTIVE["name"] = None
    _STROKE["pts"] = []
    _HOVER["edge"] = None
    if context.area is not None:
        context.area.header_text_set(None)
        context.area.tag_redraw()
    return True


def _wrap_tool(cls):
    """Clear the 'tool running' state whenever the modal operator finishes or is cancelled."""
    def done(self, context, r):
        if r is None or (isinstance(r, set) and r & {'FINISHED', 'CANCELLED'}):
            if _ACTIVE["token"] == getattr(self, "token", None):
                _ACTIVE["name"] = None
            if context.area is not None:
                context.area.tag_redraw()
        return r

    orig_modal = cls.modal

    def modal(self, context, event):
        return done(self, context, orig_modal(self, context, event))
    cls.modal = modal
    if hasattr(cls, "cancel"):
        orig_cancel = cls.cancel

        def cancel(self, context):
            return done(self, context, orig_cancel(self, context))
        cls.cancel = cancel
    return cls


def _edge_world(net, v0, v1):
    me = net.data
    if not (0 <= v0 < len(me.vertices) and 0 <= v1 < len(me.vertices)):
        return None
    mw = net.matrix_world
    return mw @ me.vertices[v0].co, mw @ me.vertices[v1].co


def _draw_edge_highlight():
    if _DRAW["failed"]:
        return
    try:
        context = bpy.context
        s = getattr(context.scene, "hair_tool", None)
        net = s.hairnet if s else None
        if net is None or net.type != 'MESH' or net.name not in context.view_layer.objects:
            # hairnet was deleted from the scene: forget any leftover previews
            _HOVER["edge"] = None
            _STROKE["pts"] = []
            return
        if net.hide_get():
            return
        edges = []
        if _HOVER["edge"] is not None:
            edges.append((_HOVER["edge"], EDGE_HOVER_COLOR))
        stroke = _STROKE["pts"]
        if not edges and len(stroke) < 2:
            return
        region = context.region
        shader = gpu.shader.from_builtin('POLYLINE_UNIFORM_COLOR')
        shader.uniform_float("viewportSize", (region.width, region.height))
        shader.uniform_float("lineWidth", 5.0)
        gpu.state.blend_set('ALPHA')
        gpu.state.depth_test_set('NONE')
        for (v0, v1), color in edges:
            pts = _edge_world(net, v0, v1)
            if pts is None:
                continue
            batch = batch_for_shader(shader, 'LINES', {"pos": [tuple(pts[0]), tuple(pts[1])]})
            shader.uniform_float("color", color)
            batch.draw(shader)
        if len(stroke) >= 2:
            shader.uniform_float("lineWidth", 3.0)
            batch = batch_for_shader(shader, 'LINE_STRIP', {"pos": [tuple(p) for p in stroke]})
            shader.uniform_float("color", STROKE_COLOR)
            batch.draw(shader)
        gpu.state.depth_test_set('NONE')
        gpu.state.blend_set('NONE')
    except Exception as exc:       # never spam the console from a draw callback
        _DRAW["failed"] = True
        print("Maozao Hair: edge highlight disabled:", exc)


def grid_from_ribbon(centers, sides, widths, cols):
    """rows x cols grid of positions across the ribbon."""
    grid = []
    for c, s, w in zip(centers, sides, widths):
        row = []
        for k in range(cols):
            u = -1.0 + 2.0 * k / (cols - 1)
            row.append(c + s * (w * 0.5 * u))
        grid.append(row)
    return grid


# ----------------------------------------------------------------------------
# Ribbon mesh storage
# ----------------------------------------------------------------------------

RIBBON_PROP = "maozao_ribbons"        # on a hairnet: name of the ribbon object that belongs to it
FINISHED_PROP = "maozao_finished"
IS_RIBBONS_PROP = "maozao_is_ribbons"  # on a ribbon object
LEGACY_RAW = "Hair_RawStrokes"
LEGACY_BASE = "Hair_AdjustedBase"


def _claimed_ribbon_names():
    return {o.get(RIBBON_PROP) for o in bpy.data.objects if o.get(RIBBON_PROP)}


def _ribbon_data_names(ribbons_name):
    return ribbons_name + "_Raw", ribbons_name + "_Base"


def get_strands_object(context, create=True):
    """The ribbon object that belongs to the current hairnet (every hairnet has its own)."""
    s = context.scene.hair_tool
    net = s.hairnet
    if net is None or net.type != 'MESH':
        # no hairnet chosen: nothing to attach ribbons to
        obj = s.strands
        if obj is not None and obj.type == 'MESH' and obj.name in bpy.data.objects:
            return obj
        return None
    name = net.get(RIBBON_PROP)
    obj = bpy.data.objects.get(name) if name else None
    if obj is not None and obj.type == 'MESH':
        if s.strands != obj:
            s.strands = obj
        return obj
    # a ribbon object from before hairnets had their own: adopt it if nobody else owns it
    legacy = bpy.data.objects.get(STRANDS_NAME)
    if (legacy is not None and legacy.type == 'MESH' and not legacy.get(FINISHED_PROP)
            and STRANDS_NAME not in _claimed_ribbon_names()):
        net[RIBBON_PROP] = legacy.name
        legacy[IS_RIBBONS_PROP] = 1
        raw, base = _ribbon_data_names(legacy.name)
        for old, new in ((LEGACY_RAW, raw), (LEGACY_BASE, base)):
            me = bpy.data.meshes.get(old)
            if me is not None and bpy.data.meshes.get(new) is None:
                me.name = new
        s.strands = legacy
        return legacy
    if not create:
        if s.strands is not None:
            s.strands = None
        return None
    base_name = f"{net.name}_Ribbons"
    me = bpy.data.meshes.new(base_name)
    obj = bpy.data.objects.new(base_name, me)
    context.collection.objects.link(obj)
    obj[IS_RIBBONS_PROP] = 1
    net[RIBBON_PROP] = obj.name
    for nm in _ribbon_data_names(obj.name):      # never inherit leftovers of a deleted ribbon object
        old = bpy.data.meshes.get(nm)
        if old is not None:
            old.clear_geometry()
    s.strands = obj
    return obj


def orphan_ribbon_objects():
    """Ribbon objects whose hairnet no longer exists (deleted hairnets leave them behind)."""
    claimed = _claimed_ribbon_names()
    return [o for o in bpy.data.objects
            if o.type == 'MESH' and o.get(IS_RIBBONS_PROP) and o.name not in claimed]


_COUNT_CACHE = {"key": None, "count": 0}


def ribbon_count(context):
    """Number of ribbons stored in the ribbon object (cached by vertex count)."""
    obj = get_strands_object(context, create=False)
    if obj is None:
        return 0
    me = obj.data
    key = (obj.name, len(me.vertices))
    if _COUNT_CACHE["key"] != key:
        attr = me.attributes.get(ATTR_STRAND)
        _COUNT_CACHE["count"] = len({d.value for d in attr.data}) if attr is not None else 0
        _COUNT_CACHE["key"] = key
    return _COUNT_CACHE["count"]


_STRAY_CACHE = {"key": None, "value": 0}


def stray_ribbon_count(context):
    """Ribbons whose vertices are far from the hairnet (e.g. the hairnet was scaled or moved
    after they were drawn). Cached by vertex count + hairnet transform."""
    s = context.scene.hair_tool
    net = s.hairnet
    obj = get_strands_object(context, create=False)
    if net is None or net.type != 'MESH' or obj is None or len(obj.data.vertices) == 0:
        return 0
    me = obj.data
    key = (obj.name, len(me.vertices), net.name, tuple(round(v, 5) for row in net.matrix_world for v in row))
    if _STRAY_CACHE["key"] == key:
        return _STRAY_CACHE["value"]
    mw = obj.matrix_world
    nmw = net.matrix_world
    corners = [nmw @ Vector(c) for c in net.bound_box]
    lo = Vector((min(c[i] for c in corners) for i in range(3)))
    hi = Vector((max(c[i] for c in corners) for i in range(3)))
    margin = (hi - lo).length * 0.25
    a_sid = me.attributes.get(ATTR_STRAND)
    stray = set()
    if a_sid is not None:
        for i, v in enumerate(me.vertices):
            p = mw @ v.co
            if any(p[k] < lo[k] - margin or p[k] > hi[k] + margin for k in range(3)):
                stray.add(a_sid.data[i].value)
    _STRAY_CACHE["key"], _STRAY_CACHE["value"] = key, len(stray)
    return len(stray)


def ensure_strands_visible(context, obj):
    """Make sure the ribbon object can actually be seen (not hidden / not in a dead collection)."""
    if obj.name not in context.view_layer.objects:
        # not part of this view layer (collection excluded or unlinked): link it to the active collection
        if obj.name not in context.collection.objects:
            context.collection.objects.link(obj)
    try:
        obj.hide_set(False)
    except RuntimeError:
        pass
    obj.hide_viewport = False
    obj.hide_render = False


def _layers(bm):
    def get_or_new(coll, name):
        return coll.get(name) or coll.new(name)
    return (
        get_or_new(bm.verts.layers.int, ATTR_STRAND),
        get_or_new(bm.verts.layers.int, ATTR_ROW),
        get_or_new(bm.verts.layers.int, ATTR_COL),
        get_or_new(bm.verts.layers.float, ATTR_U),
        get_or_new(bm.verts.layers.float, ATTR_T),
    )


def _add_grid(bm, layers, grid, strand_id):
    l_sid, l_row, l_col, l_u, l_t = layers
    rows = len(grid)
    cols = len(grid[0])
    verts = []
    for r, row in enumerate(grid):
        vrow = []
        for c, p in enumerate(row):
            v = bm.verts.new(p)
            v[l_sid] = strand_id
            v[l_row] = r
            v[l_col] = c
            v[l_u] = -1.0 + 2.0 * c / (cols - 1)
            v[l_t] = r / (rows - 1)
            vrow.append(v)
        verts.append(vrow)
    for r in range(rows - 1):
        for c in range(cols - 1):
            bm.faces.new((verts[r][c], verts[r][c + 1], verts[r + 1][c + 1], verts[r + 1][c]))


def _next_strand_id(me):
    attr = me.attributes.get(ATTR_STRAND)
    if attr is None or len(me.vertices) == 0:
        return 0
    return max(d.value for d in attr.data) + 1


def create_strand(context, world_points, world_normals, rng=None):
    """Create one flat ribbon from a drawn centerline given in world space."""
    s = context.scene.hair_tool
    obj = get_strands_object(context)
    me = obj.data
    ensure_width_curve()
    ensure_strands_visible(context, obj)
    sid = _next_strand_id(me)
    rng = rng or random.Random(s.seed + sid)

    mw = obj.matrix_world
    inv = mw.inverted()
    n_mat = mw.to_3x3().transposed()
    pts = [inv @ p for p in world_points]
    nrm = [(n_mat @ n).normalized() for n in world_normals]

    append_raw(sid, pts, nrm)          # keep the stroke as drawn, so Smooth can be toggled later
    iters = smooth_iterations(s)
    pts = smooth_polyline(pts, iters)
    centers, normals = resample_multi(pts, s.point_count, nrm)
    normals = [n.normalized() if n.length > 1e-9 else Vector((0, 0, 1)) for n in normals]
    sides = ribbon_sides(centers, normals)
    widths = strand_widths(s, s.point_count, rng)
    cols = s.width_points
    grid = grid_from_ribbon(centers, sides, widths, cols)

    bm = bmesh.new()
    bm.from_mesh(me)
    layers = _layers(bm)
    _add_grid(bm, layers, grid, sid)
    bm.to_mesh(me)
    bm.free()
    me.update()
    if obj.modifiers.get(MOD_NAME):
        update_thickness_weights(obj, s)
    return obj


def smooth_iterations(s):
    return round(s.smooth_amount / 100.0 * 40) if s.use_smooth else 0


# --- original (unsmoothed) strokes, kept so Smooth can be switched on and off live ---

ATTR_RAW_N = "hair_normal"


def raw_name():
    obj = get_strands_object(bpy.context, create=False)
    return _ribbon_data_names(obj.name if obj else STRANDS_NAME)[0]


def base_name():
    obj = get_strands_object(bpy.context, create=False)
    return _ribbon_data_names(obj.name if obj else STRANDS_NAME)[1]


def get_raw_mesh(create=False):
    me = bpy.data.meshes.get(raw_name())
    if me is None and create:
        me = bpy.data.meshes.new(raw_name())
        me.use_fake_user = True      # data only, no object; survives save / reload
    return me


def append_raw(sid, pts, nrm):
    me = get_raw_mesh(create=True)
    bm = bmesh.new()
    bm.from_mesh(me)
    l_sid = bm.verts.layers.int.get(ATTR_STRAND) or bm.verts.layers.int.new(ATTR_STRAND)
    l_n = bm.verts.layers.float_vector.get(ATTR_RAW_N) or bm.verts.layers.float_vector.new(ATTR_RAW_N)
    for p, n in zip(pts, nrm):
        v = bm.verts.new(p)
        v[l_sid] = sid
        v[l_n] = n
    bm.to_mesh(me)
    bm.free()


def read_raw():
    """{strand_id: (points, normals)} in the ribbon object's local space."""
    me = get_raw_mesh(create=False)
    if me is None:
        return {}
    a_sid = me.attributes.get(ATTR_STRAND)
    a_n = me.attributes.get(ATTR_RAW_N)
    if a_sid is None or a_n is None:
        return {}
    out = {}
    for i, v in enumerate(me.vertices):
        pts, nrm = out.setdefault(a_sid.data[i].value, ([], []))
        pts.append(v.co.copy())
        nrm.append(Vector(a_n.data[i].vector))
    return out


def clear_raw():
    for name in (raw_name(), base_name()):
        me = bpy.data.meshes.get(name)
        if me is not None:
            me.clear_geometry()


def read_adjusted_base():
    me = bpy.data.meshes.get(base_name())
    return _collect_grids(me) if me is not None and len(me.vertices) else {}


def store_adjusted_base(new_grids):
    """Remember the hand-edited shape of these strands; Smooth starts from it."""
    me = bpy.data.meshes.get(base_name())
    if me is None:
        me = bpy.data.meshes.new(base_name())
        me.use_fake_user = True
    grids = read_adjusted_base()
    grids.update(new_grids)
    _write_grids(me, grids)


def adjusted_strand_count(context):
    obj = get_strands_object(context, create=False)
    if obj is None or len(obj.data.vertices) == 0:
        return 0
    return len(set(read_adjusted_base()) & set(_collect_grids(obj.data)))


def _write_grids(me, grids):
    """Replace the ribbon mesh content with the given {strand_id: grid}."""
    bm = bmesh.new()
    layers = _layers(bm)
    for sid, grid in sorted(grids.items()):
        _add_grid(bm, layers, grid, sid)
    me.clear_geometry()
    bm.to_mesh(me)
    bm.free()
    me.update()


def apply_smoothing_live(context):
    """Re-shape every strand from its original stroke using the current Smooth settings.

    Rows, width points and widths of each strand are kept; only the path changes.
    """
    if context.mode != 'OBJECT':
        return 0
    s = context.scene.hair_tool
    obj = get_strands_object(context, create=False)
    if obj is None:
        return 0
    me = obj.data
    grids = _collect_grids(me)
    raw = read_raw()
    base = read_adjusted_base() if s.smooth_adjusted else {}
    if not grids or (not raw and not base):
        return 0
    iters = smooth_iterations(s)
    out, count = {}, 0
    for sid, grid in grids.items():
        stroke = raw.get(sid)
        if stroke is None and sid in base and len(base[sid]) == len(grid)                 and len(base[sid][0]) == len(grid[0]):
            # hand-edited strand: smooth each column of its saved shape, then lock back on the hairnet
            g0 = base[sid]
            cols = len(g0[0])
            # a column has only a few rows, so scale the strength to the row count
            # (the raw stroke has dozens of points and can take many more passes)
            t = (s.smooth_amount / 100.0) * len(g0) * 0.5 if s.use_smooth else 0.0
            n, frac = int(t), t - int(t)
            sm = []
            for c in range(cols):
                col = [row[c] for row in g0]
                a_ = smooth_polyline(col, n)
                b_ = smooth_polyline(col, n + 1)
                sm.append([pa.lerp(pb, frac) for pa, pb in zip(a_, b_)])
            net = s.hairnet
            mw = obj.matrix_world
            inv = mw.inverted()
            rows_out = []
            for r in range(len(g0)):
                row = []
                for c in range(cols):
                    p = sm[c][r]
                    if t > 0 and net is not None and s.snap_to_net:
                        p = inv @ snap_to_hairnet(net, mw @ p, s.surface_offset)
                    row.append(p)
                rows_out.append(row)
            out[sid] = rows_out
            count += 1
            continue
        if stroke is None:
            out[sid] = grid                 # older strand without a stored stroke: leave as is
            continue
        pts, nrm = stroke
        rows, cols = len(grid), len(grid[0])
        widths = [(row[-1] - row[0]).length for row in grid]
        centers, normals = resample_multi(smooth_polyline(pts, iters), rows, nrm)
        normals = [n.normalized() if n.length > 1e-9 else Vector((0, 0, 1)) for n in normals]
        out[sid] = grid_from_ribbon(centers, ribbon_sides(centers, normals), widths, cols)
        count += 1
    _write_grids(me, out)
    if obj.modifiers.get(MOD_NAME):
        update_thickness_weights(obj, s)
    return count


def _collect_grids(me):
    """Return {strand_id: rows x cols positions}, dropping strands with missing vertices."""
    a_sid = me.attributes.get(ATTR_STRAND)
    if a_sid is None:
        return {}
    a_row = me.attributes[ATTR_ROW]
    a_col = me.attributes[ATTR_COL]
    cells = {}
    for i, v in enumerate(me.vertices):
        sid = a_sid.data[i].value
        cells.setdefault(sid, {})[(a_row.data[i].value, a_col.data[i].value)] = v.co.copy()
    grids = {}
    for sid, d in cells.items():
        rows = max(r for r, _ in d) + 1
        cols = max(c for _, c in d) + 1
        if len(d) != rows * cols or rows < 2 or cols < 2:
            continue
        grids[sid] = [[d[(r, c)] for c in range(cols)] for r in range(rows)]
    return grids


def _selected_strand_ids(me):
    a_sid = me.attributes.get(ATTR_STRAND)
    if a_sid is None:
        return set()
    return {a_sid.data[i].value for i, v in enumerate(me.vertices) if v.select}


def rebuild_strands(context, only_selected):
    """Re-resample rows and re-apply the width profile on existing ribbons."""
    s = context.scene.hair_tool
    obj = get_strands_object(context, create=False)
    if obj is None:
        return 0
    me = obj.data
    ensure_width_curve()
    grids = _collect_grids(me)
    if not grids:
        return 0
    selected = _selected_strand_ids(me) if only_selected else set()
    targets = selected if selected else set(grids)

    new_cols = s.width_points
    out = {}
    count = 0
    for sid, grid in sorted(grids.items()):
        if sid not in targets:
            out[sid] = grid
            continue
        cols = len(grid[0])
        centers, sides = [], []
        prev = Vector((1, 0, 0))
        for row in grid:
            centers.append(sum(row, Vector()) / cols)
            sv = row[-1] - row[0]
            if sv.length > 1e-7:
                prev = sv.normalized()
            sides.append(prev.copy())
        centers, sides = resample_multi(centers, s.point_count, sides)
        sides = [sv.normalized() if sv.length > 1e-9 else Vector((1, 0, 0)) for sv in sides]
        widths = strand_widths(s, s.point_count, random.Random(s.seed + sid))
        out[sid] = grid_from_ribbon(centers, sides, widths, new_cols)
        count += 1

    bm = bmesh.new()
    layers = _layers(bm)
    for sid, grid in sorted(out.items()):
        _add_grid(bm, layers, grid, sid)
    me.clear_geometry()
    bm.to_mesh(me)
    bm.free()
    me.update()
    if obj.modifiers.get(MOD_NAME):
        update_thickness_weights(obj, s)
    return count


# ----------------------------------------------------------------------------
# Thickness (vertex-group driven Solidify)
# ----------------------------------------------------------------------------

# shape name -> (weight at |u| (0 = center, 1 = edge), solidify offset)
# offset 0 = symmetric, +1 = grows along the normal (away from the head), -1 = towards the head
THICKNESS_SHAPES = {
    'DIAMOND': (lambda u: 1.0 - u, 0.0),
    'ROUND': (lambda u: math.sqrt(max(0.0, 1.0 - u * u)), 0.0),
    'TRAPEZOID': (lambda u: min(1.0, (1.0 - u) / 0.5), 0.0),
    'TRIANGLE': (lambda u: 1.0 - u, 1.0),
    'INV_TRIANGLE': (lambda u: 1.0 - u, -1.0),
}


OVR_KEY = "maozao_thickness"


def read_overrides(obj):
    try:
        return json.loads(obj.get(OVR_KEY, "{}"))
    except Exception:
        return {}


def write_overrides(obj, d):
    if d:
        obj[OVR_KEY] = json.dumps(d)
    elif OVR_KEY in obj:
        del obj[OVR_KEY]


def strand_thickness_params(s, ovr):
    """(profile function, thickness, edge fraction, tip fraction) for a strand."""
    shape_key = ovr.get('shape', 'GLOBAL')
    if shape_key not in THICKNESS_SHAPES:
        shape_key = s.thickness_shape
    return (THICKNESS_SHAPES[shape_key][0],
            ovr.get('thickness', s.thickness),
            ovr.get('edge', s.edge_thickness) / 100.0,
            ovr.get('tip', s.tip_thin) / 100.0)


def effective_max_thickness(obj, s):
    ovr = read_overrides(obj)
    return max([s.thickness] + [v['thickness'] for v in ovr.values() if 'thickness' in v])


def update_thickness_weights(obj, s):
    """Vertex weight = strand thickness at this point / modifier thickness.

    The Solidify modifier uses the largest thickness of all strands, with an edge factor of 0,
    so each strand's own thickness, shape, edge and tip settings are all encoded in its weights.
    """
    me = obj.data
    a_u = me.attributes.get(ATTR_U)
    a_t = me.attributes.get(ATTR_T)
    a_s = me.attributes.get(ATTR_STRAND)
    if a_u is None or a_t is None:
        return False
    vg = obj.vertex_groups.get(VGROUP_NAME) or obj.vertex_groups.new(name=VGROUP_NAME)
    ovr_all = read_overrides(obj)
    t_mod = max(effective_max_thickness(obj, s), 1e-9)
    cache = {}
    for i in range(len(me.vertices)):
        sid = a_s.data[i].value if a_s is not None else 0
        if sid not in cache:
            cache[sid] = strand_thickness_params(s, ovr_all.get(str(sid), {}))
        shape, thick, edge, tip = cache[sid]
        u = abs(a_u.data[i].value)
        t = a_t.data[i].value
        profile = max(0.0, min(1.0, shape(u)))
        fade = 1.0 - tip * smoothstep(t) ** 2        # 100% tip -> the whole cross-section closes to a point
        w = thick * (edge + (1.0 - edge) * profile) * fade / t_mod
        vg.add([i], max(0.0, min(1.0, w)), 'REPLACE')
    mod = obj.modifiers.get(MOD_NAME)
    if mod is not None:
        mod.thickness = t_mod
        mod.thickness_vertex_group = 0.0
    me.update()
    obj.update_tag()
    return True


def apply_thickness(context, create, weights):
    s = context.scene.hair_tool
    obj = get_strands_object(context, create=False)
    if obj is None:
        return None
    mod = obj.modifiers.get(MOD_NAME)
    if mod is None:
        if not create:
            return None
        mod = obj.modifiers.new(MOD_NAME, 'SOLIDIFY')
        weights = True
    if weights:
        if not update_thickness_weights(obj, s):
            return None
    mod.solidify_mode = 'EXTRUDE'
    mod.offset = THICKNESS_SHAPES.get(s.thickness_shape, THICKNESS_SHAPES['DIAMOND'])[1]
    mod.use_rim = True
    mod.use_even_offset = True
    mod.thickness = effective_max_thickness(obj, s)
    mod.vertex_group = VGROUP_NAME
    mod.thickness_vertex_group = 0.0
    return mod


# ----------------------------------------------------------------------------
# Hairnet
# ----------------------------------------------------------------------------

def raycast_hairnet(context, region, rv3d, coord, offset):
    """Raycast mouse coord onto the hairnet. Returns (world position, world normal) or None."""
    s = context.scene.hair_tool
    net = s.hairnet
    origin = view3d_utils.region_2d_to_origin_3d(region, rv3d, coord)
    direction = view3d_utils.region_2d_to_vector_3d(region, rv3d, coord)
    mw = net.matrix_world
    inv = mw.inverted()
    o = inv @ origin
    d = (inv.to_3x3() @ direction).normalized()
    ok, loc, nrm, _idx = net.ray_cast(o, d, depsgraph=context.view_layer.depsgraph)
    if not ok:
        return None
    world_loc = mw @ loc
    world_nrm = (inv.to_3x3().transposed() @ nrm).normalized()
    # keep the normal facing the viewer so ribbons never flip inside-out
    if world_nrm.dot(direction) > 0:
        world_nrm = -world_nrm
    return world_loc + world_nrm * offset, world_nrm


def build_hairnet_mesh(mesh, segments, dome_rings, body_rings, radius, body_height):
    """Bird-cage hairnet: straight cylinder body + rounded dome, open at the bottom.

    Origin sits at mid-height. Vertical lines = `segments`, horizontal rings =
    body_rings (straight part, incl. the open bottom edge) + dome_rings (up to the pole).
    """
    total_h = body_height + radius
    z0 = -total_h / 2.0

    profile = []
    for i in range(body_rings):
        f = i / body_rings
        profile.append((radius, z0 + body_height * f))
    for j in range(dome_rings):
        a = (math.pi / 2.0) * (j / dome_rings)
        profile.append((radius * math.cos(a), z0 + body_height + radius * math.sin(a)))
    pole_z = z0 + total_h

    bm = bmesh.new()
    rings = []
    for r, z in profile:
        rings.append([
            bm.verts.new((r * math.cos(2 * math.pi * k / segments),
                          r * math.sin(2 * math.pi * k / segments), z))
            for k in range(segments)
        ])
    pole = bm.verts.new((0.0, 0.0, pole_z))

    for a, b in zip(rings, rings[1:]):
        for k in range(segments):
            k2 = (k + 1) % segments
            bm.faces.new((a[k], a[k2], b[k2], b[k]))
    for k in range(segments):
        k2 = (k + 1) % segments
        bm.faces.new((rings[-1][k], rings[-1][k2], pole))

    bmesh.ops.recalc_face_normals(bm, faces=bm.faces[:])
    bm.to_mesh(mesh)
    bm.free()
    for p in mesh.polygons:
        p.use_smooth = True
    mesh.update()


def _build_from_settings(mesh, s):
    build_hairnet_mesh(mesh, s.net_segments, s.net_dome_rings, s.net_body_rings,
                       s.net_radius, s.net_body_height)


# ----------------------------------------------------------------------------
# Operators
# ----------------------------------------------------------------------------

class HAIR_OT_add_hairnet(Operator):
    bl_idname = "hair.add_hairnet"
    bl_label = "Add Hairnet"
    bl_description = "Add a bird-cage hairnet at the 3D cursor using the settings below. Reshape it in Edit Mode like any mesh"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        if context.mode != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')
        s = context.scene.hair_tool
        mesh = bpy.data.meshes.new("Hairnet")
        _build_from_settings(mesh, s)
        net = bpy.data.objects.new("Hairnet", mesh)
        net.location = context.scene.cursor.location
        context.collection.objects.link(net)
        net.display_type = 'WIRE'
        net.hide_render = True
        for o in context.selected_objects:
            o.select_set(False)
        net.select_set(True)
        context.view_layer.objects.active = net
        s.hairnet = net
        return {'FINISHED'}


class HAIR_OT_regenerate_hairnet(Operator):
    bl_idname = "hair.regenerate_hairnet"
    bl_label = "Regenerate Hairnet"
    bl_description = "Rebuild the hairnet mesh from the settings. Manual shape edits are lost"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        net = context.scene.hair_tool.hairnet
        return net is not None and _mode_ok(context)

    def invoke(self, context, event):
        leave_edit_mode(context)
        return context.window_manager.invoke_confirm(
            self, event, message="Rebuild the hairnet? Manual shape edits will be lost.")

    def execute(self, context):
        net = context.scene.hair_tool.hairnet
        _build_from_settings(net.data, context.scene.hair_tool)
        return {'FINISHED'}


class HAIR_OT_toggle_hairnet(Operator):
    bl_idname = "hair.toggle_hairnet"
    bl_label = "Show / Hide Hairnet"
    bl_description = "Show or hide the hairnet in the viewport (drawing still works while hidden)"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.scene.hair_tool.hairnet is not None

    def execute(self, context):
        net = context.scene.hair_tool.hairnet
        net.hide_set(not net.hide_get())
        return {'FINISHED'}


class HAIR_OT_edit_hairnet(Operator):
    bl_idname = "hair.edit_hairnet"
    bl_label = "Edit Hairnet"
    bl_description = "Select the hairnet and enter Edit Mode to reshape it"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.scene.hair_tool.hairnet is not None

    def execute(self, context):
        net = context.scene.hair_tool.hairnet
        if context.mode == 'EDIT_MESH' and context.edit_object == net:
            leave_edit_mode(context)          # pressing the highlighted button again ends the edit
            return {'FINISHED'}
        if context.mode != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')
        net.hide_set(False)
        for o in context.selected_objects:
            o.select_set(False)
        net.select_set(True)
        context.view_layer.objects.active = net
        bpy.ops.object.mode_set(mode='EDIT')
        return {'FINISHED'}


PIECES_COLLECTION = "Hair Pieces"
CREATE_WARNING = ("Once created, this becomes a plain mesh object. None of the earlier steps (Steps 1-7) "
                  "can edit it any more, and this cannot be reversed (only Undo works right after). Continue?")




def _finish_piece(context, piece):
    """Turn a ribbon object into a plain finished object: no tool data, own collection, own name."""
    s = context.scene.hair_tool
    write_overrides(piece, {})
    if IS_RIBBONS_PROP in piece:
        del piece[IS_RIBBONS_PROP]
    if RIBBON_PROP in piece:
        del piece[RIBBON_PROP]
    piece[FINISHED_PROP] = 1                     # a finished object is never adopted by the tool again
    name = (s.piece_name or "HairPiece").strip() or "HairPiece"
    piece.name = name
    piece.data.name = piece.name
    coll = bpy.data.collections.get(PIECES_COLLECTION)
    if coll is None:
        coll = bpy.data.collections.new(PIECES_COLLECTION)
    if coll not in list(context.scene.collection.children):
        context.scene.collection.children.link(coll)
    for c in list(piece.users_collection):
        c.objects.unlink(piece)
    coll.objects.link(piece)
    piece.hide_set(False)
    return piece


def create_object_from_all(context):
    """The whole ribbon object becomes the finished object; the hairnet starts a fresh one."""
    s = context.scene.hair_tool
    obj = get_strands_object(context, create=False)
    net = s.hairnet
    for nm in _ribbon_data_names(obj.name):
        me = bpy.data.meshes.get(nm)
        if me is not None:
            bpy.data.meshes.remove(me)
    if net is not None and RIBBON_PROP in net:
        del net[RIBBON_PROP]
    _finish_piece(context, obj)
    s.strands = None
    s.adj_strand = -1
    return obj


def create_object_from_strands(context, sids):
    """Copy the chosen strands into a new finished object and remove them from the working ribbons."""
    obj = get_strands_object(context, create=False)
    piece = obj.copy()
    piece.data = obj.data.copy()
    context.collection.objects.link(piece)
    bm = bmesh.new()
    bm.from_mesh(piece.data)
    layer = bm.verts.layers.int.get(ATTR_STRAND)
    doomed = [v for v in bm.verts if v[layer] not in sids]
    if doomed:
        bmesh.ops.delete(bm, geom=doomed, context='VERTS')
    bm.to_mesh(piece.data)
    bm.free()
    piece.data.update()
    delete_strands(obj, set(sids))          # also drops their raw strokes / adjusted base / overrides
    _finish_piece(context, piece)
    context.scene.hair_tool.adj_strand = -1
    return piece


class HAIR_OT_create_object(Operator):
    bl_idname = "hair.create_object"
    bl_label = "Create as One"
    bl_description = ("Finish ALL ribbons of this hairnet as one object (kept in the 'Hair Pieces' collection). "
                      "The next strands you draw start a new, separate object")
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = get_strands_object(context, create=False)
        return _mode_ok(context) and obj is not None and len(obj.data.vertices) > 0

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(
            self, event, title="Create as One", message=CREATE_WARNING, confirm_text="Create")

    def execute(self, context):
        leave_edit_mode(context)
        obj = create_object_from_all(context)
        _ADJ["hover"], _ADJ["active"], _ADJ["dots"], _ADJ["sel"] = [], [], [], []
        self.report({'INFO'}, f"Object '{obj.name}' created - the next strands go into a new object")
        return {'FINISHED'}


class HAIR_OT_separate_all(Operator):
    bl_idname = "hair.separate_all"
    bl_label = "Separate All"
    bl_description = ("Turn EVERY strand into its own plain object (one object per strand, all kept in the "
                      "'Hair Pieces' collection)")
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = get_strands_object(context, create=False)
        return _mode_ok(context) and obj is not None and len(obj.data.vertices) > 0

    def invoke(self, context, event):
        leave_edit_mode(context)
        return context.window_manager.invoke_confirm(
            self, event, title="Separate All", message=CREATE_WARNING, confirm_text="Create")

    def execute(self, context):
        leave_edit_mode(context)
        obj = get_strands_object(context, create=False)
        if obj is None:
            return {'CANCELLED'}
        sids = sorted(set(_collect_grids(obj.data)))
        for sid in sids:
            create_object_from_strands(context, {sid})
        _ADJ["hover"], _ADJ["active"], _ADJ["dots"], _ADJ["sel"] = [], [], [], []
        context.scene.hair_tool.adj_strand = -1
        self.report({'INFO'}, f"Created {len(sids)} separate objects")
        return {'FINISHED'}


class HAIR_OT_create_separate_do(Operator):
    bl_idname = "hair.create_separate_do"
    bl_label = "Create as Group"
    bl_description = "Turn the picked ribbons into one plain object (asks for confirmation)"
    bl_options = {'REGISTER', 'UNDO', 'INTERNAL'}

    sids: StringProperty(default="")

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(
            self, event, title="Create as Group", message=CREATE_WARNING, confirm_text="Create")

    def execute(self, context):
        sids = {int(i) for i in self.sids.split(",") if i.strip()}
        if not sids or get_strands_object(context, create=False) is None:
            return {'CANCELLED'}
        piece = create_object_from_strands(context, sids)
        self.report({'INFO'}, f"Object '{piece.name}' created from {len(sids)} ribbon(s)")
        return {'FINISHED'}


class HAIR_OT_create_separate(Operator):
    bl_idname = "hair.create_separate"
    bl_label = "Create as Group"
    bl_description = ("Click the ribbons you want (click again to deselect), then press Enter: they become their own "
                      "object and the rest stay here. In Edit Mode, the ribbons with selected vertices are used")
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = get_strands_object(context, create=False)
        if obj is None or len(obj.data.vertices) == 0:
            return False
        if context.mode == 'OBJECT':
            return context.area is not None and context.area.type == 'VIEW_3D'
        return context.mode == 'EDIT_MESH' and context.edit_object == obj

    def _create(self, context, sids):
        bpy.ops.hair.create_separate_do('INVOKE_DEFAULT', sids=",".join(str(i) for i in sorted(sids)))

    def execute(self, context):          # Edit Mode: use the selected vertices
        obj = get_strands_object(context, create=False)
        if context.mode != 'EDIT_MESH':
            return {'CANCELLED'}
        bm = bmesh.from_edit_mesh(obj.data)
        layer = bm.verts.layers.int.get(ATTR_STRAND)
        sids = {v[layer] for v in bm.verts if v.select} if layer is not None else set()
        if not sids:
            self.report({'WARNING'}, "Nothing selected - select ribbon vertices first")
            return {'CANCELLED'}
        bpy.ops.object.mode_set(mode='OBJECT')
        self._create(context, sids)
        return {'FINISHED'}

    def invoke(self, context, event):
        if _toggle_off(context, "separate"):
            return {'CANCELLED'}
        if context.mode == 'EDIT_MESH':
            return self.execute(context)
        self.area = context.area
        self.token = _new_tool_token()
        _set_active(context, "separate", self.token)
        self.sel = set()
        _HOVER["edge"] = None
        _STROKE["pts"] = []
        _ADJ["hover"], _ADJ["active"], _ADJ["dots"], _ADJ["sel"] = [], [], [], []
        context.window_manager.modal_handler_add(self)
        self._header()
        return {'RUNNING_MODAL'}

    def _header(self):
        self.area.header_text_set(
            f"Create as group: click ribbons ({len(self.sel)} selected) | A = all | "
            "Enter = create | RMB/Esc = cancel | Alt/MMB/Wheel = navigate")

    def _end(self):
        _ADJ["hover"], _ADJ["sel"] = [], []
        self.area.header_text_set(None)
        self.area.tag_redraw()

    def _redraw_selection(self, context):
        obj = get_strands_object(context, create=False)
        _ADJ["sel"] = [strand_outline(obj, sid) for sid in self.sel]
        self._header()
        self.area.tag_redraw()

    def modal(self, context, event):
        if self.token != _TOOL["token"]:
            _ADJ["hover"], _ADJ["sel"] = [], []
            return {'CANCELLED', 'PASS_THROUGH'}
        if (event.alt or event.type in {'MIDDLEMOUSE', 'WHEELUPMOUSE', 'WHEELDOWNMOUSE',
                                        'TRACKPADPAN', 'TRACKPADZOOM', 'MOUSEROTATE'}
                or event.type.startswith('NUMPAD') or event.type.startswith('NDOF')):
            return {'PASS_THROUGH'}
        if event.type in {'ESC', 'RIGHTMOUSE'} and event.value == 'PRESS':
            self._end()
            return {'CANCELLED'}
        obj = get_strands_object(context, create=False)
        if obj is None or len(obj.data.vertices) == 0:
            self._end()
            return {'CANCELLED'}
        if event.type in {'RET', 'NUMPAD_ENTER'} and event.value == 'PRESS':
            if not self.sel:
                self.report({'WARNING'}, "Click at least one ribbon first")
                return {'RUNNING_MODAL'}
            sids = set(self.sel)
            self._end()
            self._create(context, sids)
            return {'FINISHED'}
        if event.type == 'A' and event.value == 'PRESS':
            all_ids = {k for k, _v in _collect_grids(obj.data).items()}
            self.sel = set() if self.sel == all_ids else all_ids
            self._redraw_selection(context)
            return {'RUNNING_MODAL'}
        if event.type == 'MOUSEMOVE':
            if viewport_region_at(self.area, event) is None:
                return {'PASS_THROUGH'}
            _ADJ["hover"] = pick_ribbon(context, self.area, event)[1]
            self.area.tag_redraw()
            return {'RUNNING_MODAL'}
        if event.type == 'LEFTMOUSE' and event.value == 'PRESS':
            if viewport_region_at(self.area, event) is None:
                return {'PASS_THROUGH'}
            sid, _o = pick_ribbon(context, self.area, event)
            if sid is not None:
                self.sel.symmetric_difference_update({sid})
                self._redraw_selection(context)
            return {'RUNNING_MODAL'}
        return {'PASS_THROUGH'}

    def cancel(self, context):
        self._end()


class HAIR_OT_clean_orphans(Operator):
    bl_idname = "hair.clean_orphans"
    bl_label = "Delete Orphan Ribbons"
    bl_description = "Delete ribbon objects whose hairnet was deleted, together with their stored data"
    bl_options = {'REGISTER', 'UNDO'}

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        n = 0
        for o in orphan_ribbon_objects():
            for nm in _ribbon_data_names(o.name):
                me = bpy.data.meshes.get(nm)
                if me is not None:
                    bpy.data.meshes.remove(me)
            me = o.data
            bpy.data.objects.remove(o)
            if me is not None and me.users == 0:
                bpy.data.meshes.remove(me)
            n += 1
        self.report({'INFO'}, f"Deleted {n} orphan ribbon object(s)")
        return {'FINISHED'}


class HAIR_OT_set_hairnet(Operator):
    bl_idname = "hair.set_hairnet"
    bl_label = "Use Active as Hairnet"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and context.active_object.type == 'MESH'

    def execute(self, context):
        net = context.active_object
        net.hide_render = True
        context.scene.hair_tool.hairnet = net
        return {'FINISHED'}


class HAIR_OT_draw_strands(Operator):
    bl_idname = "hair.draw_strands"
    bl_label = "Draw Centerline"
    bl_description = (
        "Drag with the left mouse button on the hairnet to draw a strand centerline. "
        "Alt/Middle mouse/Wheel navigate. Right click, Esc or Enter to finish"
    )
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.area is not None and context.area.type == 'VIEW_3D'

    def invoke(self, context, event):
        if _toggle_off(context, "draw"):
            return {'CANCELLED'}
        s = context.scene.hair_tool
        if s.hairnet is None:
            self.report({'ERROR'}, "Set a hairnet first (Add Hairnet or Use Active as Hairnet)")
            return {'CANCELLED'}
        leave_edit_mode(context)
        if s.width_mode == 'SAMPLE' and not s.sample_done:
            self.report({'ERROR'}, "Select an edge for the width first (or switch Width Source to Manual)")
            return {'CANCELLED'}
        self.area = context.area
        self.stroke = []        # world-space points
        self.normals = []       # world-space hairnet normals
        self.last_px = None
        self.drawing = False
        self.drawn = 0
        self.token = _new_tool_token()    # any older Draw/Sample modal stops itself
        _set_active(context, "draw", self.token)
        _HOVER["edge"] = None
        _STROKE["pts"] = []
        context.window_manager.modal_handler_add(self)
        self._set_header(context)
        return {'RUNNING_MODAL'}

    def _set_header(self, context):
        self.area.header_text_set(
            "Hair draw: LMB drag on hairnet = centerline | Alt/MMB/Wheel = navigate | RMB/Esc/Enter = finish"
        )

    def _finish(self, context):
        self.area.header_text_set(None)
        _STROKE["pts"] = []
        self.area.tag_redraw()
        return {'FINISHED'} if self.drawn else {'CANCELLED'}

    def _window_region(self, event):
        return viewport_region_at(self.area, event)

    def _sample(self, context, event, region):
        s = context.scene.hair_tool
        rv3d = self.area.spaces.active.region_3d
        coord = (event.mouse_x - region.x, event.mouse_y - region.y)
        if self.last_px is not None:
            dx = coord[0] - self.last_px[0]
            dy = coord[1] - self.last_px[1]
            if dx * dx + dy * dy < s.min_step ** 2:
                return
        hit = raycast_hairnet(context, region, rv3d, coord, s.surface_offset)
        if hit is not None:
            self.stroke.append(hit[0])
            self.normals.append(hit[1])
            self.last_px = coord
            _STROKE["pts"] = self.stroke      # live cyan preview of the stroke
            self.area.tag_redraw()

    def _commit(self, context):
        s = context.scene.hair_tool
        count = len(self.stroke)
        if count >= 2:
            try:
                create_strand(context, self.stroke, self.normals)
                self.drawn += 1
                if s.mirror_x:
                    create_strand(
                        context,
                        [Vector((-p.x, p.y, p.z)) for p in self.stroke],
                        [Vector((-n.x, n.y, n.z)) for n in self.normals],
                    )
                bpy.ops.ed.undo_push(message="Draw hair strand")
                obj = get_strands_object(context, create=False)
                total = len({d.value for d in obj.data.attributes[ATTR_STRAND].data}) if obj else 0
                self.report({'INFO'}, f"Strand created ({total} total)")
            except Exception as exc:
                self.report({'ERROR'}, f"Could not create strand: {exc}")
        else:
            self.report({'WARNING'},
                        "Stroke too short or not on the hairnet - drag across the hairnet surface")
        _STROKE["pts"] = []
        self.stroke = []
        self.normals = []
        self.last_px = None
        self.drawing = False
        context.area.tag_redraw()

    def modal(self, context, event):
        # a newer Draw / Sample tool was started: stop this one but let the event through
        if self.token != _TOOL["token"]:
            _STROKE["pts"] = []
            return {'CANCELLED', 'PASS_THROUGH'}

        # Let navigation through (Alt covers Industry Compatible keymap)
        if (event.alt or event.type in {'MIDDLEMOUSE', 'WHEELUPMOUSE', 'WHEELDOWNMOUSE',
                                        'TRACKPADPAN', 'TRACKPADZOOM', 'MOUSEROTATE'}
                or event.type.startswith('NUMPAD') or event.type.startswith('NDOF')):
            return {'PASS_THROUGH'}

        if event.type in {'ESC', 'RET', 'NUMPAD_ENTER'} and event.value == 'PRESS':
            if self.drawing and event.type == 'ESC':
                self.stroke = []
                self.normals = []
                _STROKE["pts"] = []
                self.drawing = False
                self.area.tag_redraw()
                return {'RUNNING_MODAL'}
            return self._finish(context)

        if event.type == 'RIGHTMOUSE' and event.value == 'PRESS':
            return self._finish(context)

        if event.type == 'LEFTMOUSE':
            if event.value == 'PRESS':
                region = self._window_region(event)
                if region is None:
                    return {'PASS_THROUGH'}
                self.drawing = True
                self.stroke = []
                self.normals = []
                self.last_px = None
                self._sample(context, event, region)
                return {'RUNNING_MODAL'}
            if event.value == 'RELEASE' and self.drawing:
                self._commit(context)
                return {'RUNNING_MODAL'}

        if event.type == 'MOUSEMOVE' and self.drawing:
            region = self._window_region(event)
            if region is not None:
                self._sample(context, event, region)
            return {'RUNNING_MODAL'}

        return {'PASS_THROUGH'}

    def cancel(self, context):
        self.area.header_text_set(None)
        _STROKE["pts"] = []


class HAIR_OT_sample_width(Operator):
    bl_idname = "hair.sample_width"
    bl_label = "Sample Width from Edge"
    bl_description = (
        "Click on the hairnet: the edge nearest to the click becomes the widest width of new strands. "
        "Alt/Middle mouse/Wheel navigate. Esc or right click cancels"
    )
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.area is not None and context.area.type == 'VIEW_3D'

    def invoke(self, context, event):
        if _toggle_off(context, "sample"):
            return {'CANCELLED'}
        s = context.scene.hair_tool
        if s.hairnet is None:
            self.report({'ERROR'}, "Set a hairnet first")
            return {'CANCELLED'}
        leave_edit_mode(context)
        self.area = context.area
        self.area.header_text_set("Sample width: click a hairnet edge | Alt/MMB/Wheel = navigate | RMB/Esc = cancel")
        self.token = _new_tool_token()    # any older Draw/Sample modal stops itself
        _set_active(context, "sample", self.token)
        _STROKE["pts"] = []
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def _window_region(self, event):
        return viewport_region_at(self.area, event)

    def _pick(self, context, event, region):
        s = context.scene.hair_tool
        net = s.hairnet
        rv3d = self.area.spaces.active.region_3d
        coord = (event.mouse_x - region.x, event.mouse_y - region.y)
        origin = view3d_utils.region_2d_to_origin_3d(region, rv3d, coord)
        direction = view3d_utils.region_2d_to_vector_3d(region, rv3d, coord)
        inv = net.matrix_world.inverted()
        ok, loc, _nrm, idx = net.ray_cast(inv @ origin, (inv.to_3x3() @ direction).normalized(),
                                          depsgraph=context.view_layer.depsgraph)
        if not ok:
            return None
        return nearest_edge(net, loc, idx)   # (v0, v1, length)

    def _end(self):
        _HOVER["edge"] = None
        self.area.header_text_set(None)
        self.area.tag_redraw()

    def modal(self, context, event):
        if self.token != _TOOL["token"]:
            _HOVER["edge"] = None
            return {'CANCELLED', 'PASS_THROUGH'}
        if (event.alt or event.type in {'MIDDLEMOUSE', 'WHEELUPMOUSE', 'WHEELDOWNMOUSE',
                                        'TRACKPADPAN', 'TRACKPADZOOM', 'MOUSEROTATE'}
                or event.type.startswith('NUMPAD') or event.type.startswith('NDOF')):
            return {'PASS_THROUGH'}
        if (event.type == 'ESC' or event.type == 'RIGHTMOUSE') and event.value == 'PRESS':
            self._end()
            return {'CANCELLED'}

        if event.type == 'MOUSEMOVE':
            region = self._window_region(event)
            hit = self._pick(context, event, region) if region is not None else None
            new = (hit[0], hit[1]) if hit else None
            if new != _HOVER["edge"]:
                _HOVER["edge"] = new          # live yellow preview of the edge under the mouse
                self.area.tag_redraw()
            return {'PASS_THROUGH'}

        if event.type == 'LEFTMOUSE' and event.value == 'PRESS':
            region = self._window_region(event)
            if region is None:
                return {'PASS_THROUGH'}
            hit = self._pick(context, event, region)
            if hit is None:
                return {'RUNNING_MODAL'}   # missed the hairnet, keep waiting
            v0, v1, length = hit
            s = context.scene.hair_tool
            s.sampled_width = length
            s.sample_done = True
            s.width_mode = 'SAMPLE'
            sync_manual_from_sample(s)   # manual numbers now start from this edge size
            self._end()   # the yellow hover preview disappears once the edge is picked
            self.report({'INFO'}, f"Sampled edge length: {length * 1000:.2f} mm")
            return {'FINISHED'}
        return {'PASS_THROUGH'}

    def cancel(self, context):
        self._end()


# ----------------------------------------------------------------------------
# Step 4: Adjust (hand-edit ribbons while keeping them locked on the hairnet)
# ----------------------------------------------------------------------------

_ADJ = {"hover": [], "active": [], "dots": [], "sel": [], "box": None,
        "handle": None, "box_handle": None, "failed": False}   # world-space points
ADJ_HOVER_COLOR = (1.0, 0.9, 0.2, 1.0)    # yellow
ADJ_ACTIVE_COLOR = (1.0, 0.45, 0.0, 1.0)  # orange
ADJ_DOT_COLOR = (0.2, 0.9, 1.0, 1.0)      # cyan: every point you can grab


def snap_to_hairnet(net, world_pos, offset):
    """Closest point on the hairnet surface to world_pos, lifted along the normal by `offset`."""
    mw = net.matrix_world
    inv = mw.inverted()
    ok, loc, nrm, _idx = net.closest_point_on_mesh(inv @ world_pos)
    if not ok:
        return world_pos
    wl = mw @ loc
    wn = (inv.to_3x3().transposed() @ nrm).normalized()
    side = 1.0 if (world_pos - wl).dot(wn) >= 0.0 else -1.0
    return wl + wn * (offset * side)


def ribbon_rows(me):
    """{(strand, row): [vertex indices ordered by column]} for the ribbon mesh."""
    a_sid = me.attributes.get(ATTR_STRAND)
    if a_sid is None:
        return {}
    a_row = me.attributes[ATTR_ROW]
    a_col = me.attributes[ATTR_COL]
    tmp = {}
    for i in range(len(me.vertices)):
        tmp.setdefault((a_sid.data[i].value, a_row.data[i].value), []).append((a_col.data[i].value, i))
    return {k: [i for _c, i in sorted(v)] for k, v in tmp.items()}


def drop_raw(sids):
    """Forget the original strokes of hand-edited strands (Smooth must not overwrite the edits)."""
    me = get_raw_mesh(create=False)
    if me is None or len(me.vertices) == 0:
        return
    bm = bmesh.new()
    bm.from_mesh(me)
    layer = bm.verts.layers.int.get(ATTR_STRAND)
    if layer is None:
        bm.free()
        return
    doomed = [v for v in bm.verts if v[layer] in sids]
    if doomed:
        bmesh.ops.delete(bm, geom=doomed, context='VERTS')
        bm.to_mesh(me)
    bm.free()


def snap_all_to_hairnet(context):
    s = context.scene.hair_tool
    obj = get_strands_object(context, create=False)
    net = s.hairnet
    if obj is None or net is None:
        return 0
    me = obj.data
    mw = obj.matrix_world
    inv = mw.inverted()
    for v in me.vertices:
        v.co = inv @ snap_to_hairnet(net, mw @ v.co, s.surface_offset)
    me.update()
    return len(me.vertices)


def strand_row_indices(me, sid):
    """Vertex indices of one strand: a list of rows, each ordered by column."""
    n = len(me.vertices)
    a_s = me.attributes.get(ATTR_STRAND)
    if n == 0 or a_s is None:
        return []
    sids, rows, cols = [0] * n, [0] * n, [0] * n
    a_s.data.foreach_get("value", sids)
    me.attributes[ATTR_ROW].data.foreach_get("value", rows)
    me.attributes[ATTR_COL].data.foreach_get("value", cols)
    cells = {}
    for i in range(n):
        if sids[i] == sid:
            cells.setdefault(rows[i], []).append((cols[i], i))
    return [[i for _c, i in sorted(cells[r])] for r in sorted(cells)]


def strand_row_width(obj, idxs):
    mw, me = obj.matrix_world, obj.data
    return ((mw @ me.vertices[idxs[0]].co) - (mw @ me.vertices[idxs[-1]].co)).length


def row_side_direction(obj, rows, r):
    """Unit vector across row r (first column minus last), borrowed from the nearest row that has width."""
    mw, me = obj.matrix_world, obj.data
    for d in range(len(rows)):
        for k in (r - d, r + d):
            if 0 <= k < len(rows):
                idxs = rows[k]
                v = (mw @ me.vertices[idxs[0]].co) - (mw @ me.vertices[idxs[-1]].co)
                if v.length > 1e-7:
                    return v.normalized()
    return None


def scale_row_width(context, obj, idxs, new_width, fallback_dir=None):
    """Scale one row about its center so its edge-to-edge width becomes new_width.

    With Snap to Hairnet on, snapping bends the row a little, so the scale is repeated
    a few times until the measured width matches.
    """
    s = context.scene.hair_tool
    me, mw = obj.data, obj.matrix_world
    inv = mw.inverted()
    snap = s.snap_to_net and s.hairnet is not None
    for _ in range(4 if snap else 1):
        pts = [mw @ me.vertices[i].co for i in idxs]
        center = sum(pts, Vector()) / len(pts)
        old = (pts[0] - pts[-1]).length
        if old < 1e-9:
            if fallback_dir is None:
                return
            # zero-width row (e.g. a sharp tip): there is no side direction to scale, so lay the row
            # out along the direction borrowed from a neighbouring row
            n = len(idxs)
            targets = [center + fallback_dir * (new_width * 0.5 * (1.0 - 2.0 * c / (n - 1))) for c in range(n)]
        elif abs(old - new_width) < 1e-6:
            return
        else:
            k = new_width / old
            targets = [center + (p - center) * k for p in pts]
        for i, q in zip(idxs, targets):
            if snap:
                q = snap_to_hairnet(s.hairnet, q, s.surface_offset)
            me.vertices[i].co = inv @ q


def commit_strand_edit(obj, sid):
    """A strand was edited by hand: remember its shape as the base for Smooth."""
    drop_raw({sid})
    grid = _collect_grids(obj.data).get(sid)
    if grid:
        store_adjusted_base({sid: grid})


def pick_ribbon(context, area, event):
    """(strand id, outline points) of the ribbon face under the mouse nearest to the viewer."""
    region = viewport_region_at(area, event)
    if region is None:
        return None, []
    rv3d = area.spaces.active.region_3d
    obj = get_strands_object(context, create=False)
    if obj is None:
        return None, []
    me, mw = obj.data, obj.matrix_world
    a_sid = me.attributes.get(ATTR_STRAND)
    if a_sid is None:
        return None, []
    mouse = Vector((event.mouse_x - region.x, event.mouse_y - region.y))
    view = rv3d.view_matrix
    proj = {}
    for v in me.vertices:
        w = mw @ v.co
        proj[v.index] = (view3d_utils.location_3d_to_region_2d(region, rv3d, w), (view @ w).z)
    best, best_z = None, -1e30
    for poly in me.polygons:
        pts = [proj[i][0] for i in poly.vertices]
        if any(p is None for p in pts):
            continue
        if _point_in_poly(mouse, pts):
            z = sum(proj[i][1] for i in poly.vertices) / len(poly.vertices)
            if z > best_z:                      # camera looks down -Z: larger z = closer
                best, best_z = a_sid.data[poly.vertices[0]].value, z
    if best is None:
        return None, []
    return best, strand_outline(obj, best)


def strand_outline(obj, sid):
    rows = strand_row_indices(obj.data, sid)
    if not rows:
        return []
    mw, me = obj.matrix_world, obj.data
    out = [mw @ me.vertices[r[0]].co for r in rows] + [mw @ me.vertices[r[-1]].co for r in reversed(rows)]
    out.append(out[0])
    return out


# --- width curve of ONE strand (separate from the Step 2 curve used for new strands) ---

STRAND_CURVE_TREE = "Maozao_HairStrandCurve"
STRAND_CURVE_NODE = "StrandCurve"


def get_strand_curve_node():
    tree = bpy.data.node_groups.get(STRAND_CURVE_TREE)
    return tree.nodes.get(STRAND_CURVE_NODE) if tree is not None else None


def ensure_strand_curve():
    tree = bpy.data.node_groups.get(STRAND_CURVE_TREE)
    if tree is None or tree.bl_idname != 'ShaderNodeTree':
        tree = bpy.data.node_groups.new(STRAND_CURVE_TREE, 'ShaderNodeTree')
        tree.use_fake_user = True
    node = tree.nodes.get(STRAND_CURVE_NODE)
    if node is None:
        node = tree.nodes.new('ShaderNodeFloatCurve')
        node.name = STRAND_CURVE_NODE
        reset_width_mapping(node.mapping, [(0.0, 1.0), (1.0, 1.0)])
    return node


def load_strand_curve(context):
    """Fill the curve editor with the selected strand's current width profile."""
    s = context.scene.hair_tool
    obj = get_strands_object(context, create=False)
    if obj is None or s.adj_strand < 0:
        return False
    rows = strand_row_indices(obj.data, s.adj_strand)
    if len(rows) < 2:
        return False
    widths = [strand_row_width(obj, r) for r in rows]
    top = max(max(widths), 1e-6)
    pts = []
    for k in range(6):
        pos = k / 5.0 * (len(widths) - 1)
        a = int(pos)
        b = min(a + 1, len(widths) - 1)
        w = widths[a] + (widths[b] - widths[a]) * (pos - a)
        pts.append((k / 5.0, max(0.0, min(1.0, w / top))))
    node = ensure_strand_curve()
    reset_width_mapping(node.mapping, pts)
    s.adj_curve_max = top
    _LIVE["sig"] = _strand_curve_signature(context)     # loaded, not edited: do not re-apply
    return True


def apply_strand_curve(context):
    s = context.scene.hair_tool
    obj = get_strands_object(context, create=False)
    node = get_strand_curve_node()
    if obj is None or node is None or s.adj_strand < 0:
        return 0
    rows = strand_row_indices(obj.data, s.adj_strand)
    if len(rows) < 2:
        return 0
    mapping = node.mapping
    mapping.initialize()
    curve = mapping.curves[0]
    for r, idxs in enumerate(rows):
        w = max(1e-5, s.adj_curve_max * mapping.evaluate(curve, r / (len(rows) - 1)))
        scale_row_width(context, obj, idxs, w, row_side_direction(obj, rows, r))
    obj.data.update()
    commit_strand_edit(obj, s.adj_strand)
    return len(rows)


_LIVE = {"sig": None}


def _strand_curve_signature(context):
    s = context.scene.hair_tool
    node = get_strand_curve_node()
    if node is None:
        return None
    pts = tuple((round(p.location[0], 5), round(p.location[1], 5), p.handle_type)
                for p in node.mapping.curves[0].points)
    return (s.adj_strand, round(s.adj_curve_max, 6), pts)


def _live_curve_timer():
    """While the Curve tab is open, apply curve edits to the selected strand as they happen."""
    try:
        ctx = bpy.context
        s = ctx.scene.hair_tool
        if s.adjust_tab != 'CURVE' or s.adj_strand < 0 or ctx.mode != 'OBJECT':
            _LIVE["sig"] = None
            return 0.2
        sig = _strand_curve_signature(ctx)
        if sig is None:
            return 0.2
        if _LIVE["sig"] is None:
            _LIVE["sig"] = sig            # first look: nothing to apply yet
        elif sig != _LIVE["sig"]:
            _LIVE["sig"] = sig
            apply_strand_curve(ctx)
            for win in ctx.window_manager.windows:
                for area in win.screen.areas:
                    area.tag_redraw()
    except Exception:
        pass
    return 0.1


def _selected_strand_overlay(context):
    """(outline points, selected row points) for the strand picked in the Width / Curve tabs."""
    s = context.scene.hair_tool
    if s.adj_strand < 0 or (s.adjust_tab == 'VERTEX' and not s.adj_for_thickness):
        return None, None
    obj = get_strands_object(context, create=False)
    if obj is None or len(obj.data.vertices) == 0:
        return None, None
    rows = strand_row_indices(obj.data, s.adj_strand)
    if not rows:
        return None, None
    mw, me = obj.matrix_world, obj.data
    outline = strand_outline(obj, s.adj_strand)
    row = None
    if s.adjust_tab == 'WIDTH' and not s.adj_for_thickness:
        r = min(max(s.adj_row, 1), len(rows)) - 1
        row = [mw @ me.vertices[i].co for i in rows[r]]
    return outline, row


def _draw_box_overlay():
    box = _ADJ["box"]
    if not box:
        return
    try:
        (x0, y0), (x1, y1) = box
        region = bpy.context.region
        gpu.state.blend_set('ALPHA')
        line = gpu.shader.from_builtin('POLYLINE_UNIFORM_COLOR')
        line.uniform_float("viewportSize", (region.width, region.height))
        line.uniform_float("lineWidth", 1.5)
        line.uniform_float("color", (1.0, 1.0, 1.0, 0.9))
        pts = [(x0, y0, 0), (x1, y0, 0), (x1, y1, 0), (x0, y1, 0), (x0, y0, 0)]
        batch_for_shader(line, 'LINE_STRIP', {"pos": pts}).draw(line)
        gpu.state.blend_set('NONE')
    except Exception:
        _ADJ["box"] = None


def _draw_adjust_overlay():
    if _ADJ["failed"]:
        return
    try:
        hover, active, dots = _ADJ["hover"], _ADJ["active"], _ADJ["dots"]
        sel_groups = _ADJ["sel"]
        sel_outline, sel_row = _selected_strand_overlay(bpy.context)
        if not hover and not active and not dots and not sel_outline and not sel_groups:
            return
        ribbons = get_strands_object(bpy.context, create=False)
        if ribbons is None or len(ribbons.data.vertices) == 0:
            # ribbons were cleared / deleted: forget the grab points
            _ADJ["hover"], _ADJ["active"], _ADJ["dots"], _ADJ["sel"] = [], [], [], []
            return
        region = bpy.context.region
        gpu.state.blend_set('ALPHA')
        gpu.state.depth_test_set('NONE')
        line = gpu.shader.from_builtin('POLYLINE_UNIFORM_COLOR')
        line.uniform_float("viewportSize", (region.width, region.height))
        line.uniform_float("lineWidth", 3.0)
        pt = gpu.shader.from_builtin('UNIFORM_COLOR')
        if sel_outline:
            line.uniform_float("color", ADJ_ACTIVE_COLOR)
            batch_for_shader(line, 'LINE_STRIP', {"pos": [tuple(p) for p in sel_outline]}).draw(line)
        if sel_row:
            line.uniform_float("lineWidth", 5.0)
            line.uniform_float("color", ADJ_HOVER_COLOR)
            batch_for_shader(line, 'LINE_STRIP', {"pos": [tuple(p) for p in sel_row]}).draw(line)
            gpu.state.point_size_set(12.0)
            pt.uniform_float("color", ADJ_HOVER_COLOR)
            batch_for_shader(pt, 'POINTS', {"pos": [tuple(p) for p in sel_row]}).draw(pt)
            line.uniform_float("lineWidth", 3.0)
        if dots:
            gpu.state.point_size_set(6.0)
            pt.uniform_float("color", ADJ_DOT_COLOR)
            batch_for_shader(pt, 'POINTS', {"pos": [tuple(p) for p in dots]}).draw(pt)
        gpu.state.point_size_set(11.0)
        for grp in sel_groups:                      # selected points / rows stay orange
            if len(grp) >= 2:
                line.uniform_float("color", ADJ_ACTIVE_COLOR)
                batch_for_shader(line, 'LINE_STRIP', {"pos": [tuple(p) for p in grp]}).draw(line)
            pt.uniform_float("color", ADJ_ACTIVE_COLOR)
            batch_for_shader(pt, 'POINTS', {"pos": [tuple(p) for p in grp]}).draw(pt)
        for pts, color in ((hover, ADJ_HOVER_COLOR), (active, ADJ_ACTIVE_COLOR)):
            if not pts:
                continue
            if len(pts) >= 2:
                line.uniform_float("color", color)
                batch_for_shader(line, 'LINE_STRIP', {"pos": [tuple(p) for p in pts]}).draw(line)
            pt.uniform_float("color", color)
            batch_for_shader(pt, 'POINTS', {"pos": [tuple(p) for p in pts]}).draw(pt)
        gpu.state.blend_set('NONE')
    except Exception as exc:
        _ADJ["failed"] = True
        print("Maozao Hair: adjust overlay disabled:", exc)


class HAIR_OT_adjust(Operator):
    bl_idname = "hair.adjust_strands"
    bl_label = "Adjust Ribbons"
    bl_description = ("Select points like in Edit Mode (click, Shift+click to add / remove, drag on empty space "
                      "for a box, A for all) and drag them. They stay locked on the hairnet while Snap is On")
    bl_options = {'REGISTER', 'UNDO'}

    mode: EnumProperty(
        name="Mode",
        items=[
            ('CENTER', "Move Centerline", "Select and drag centerline rows; their two edges follow"),
            ('WIDTH', "Adjust Width", "Select and drag single vertices"),
        ],
        default='CENTER',
    )

    @classmethod
    def poll(cls, context):
        return context.area is not None and context.area.type == 'VIEW_3D'

    def invoke(self, context, event):
        if _toggle_off(context, f"adjust_{self.mode}"):
            return {'CANCELLED'}
        s = context.scene.hair_tool
        if s.hairnet is None:
            self.report({'ERROR'}, "Set a hairnet first")
            return {'CANCELLED'}
        leave_edit_mode(context)
        obj = get_strands_object(context, create=False)
        if obj is None or len(obj.data.vertices) == 0:
            self.report({'ERROR'}, "No ribbons yet - draw a centerline first (Step 3)")
            return {'CANCELLED'}
        self.area = context.area
        self.token = _new_tool_token()
        _set_active(context, f"adjust_{self.mode}", self.token)
        self.selected = set()
        self.focus = None            # only this strand shows its points
        self.grab = None
        self.press = None
        self.box_start = None
        _HOVER["edge"] = None
        _STROKE["pts"] = []
        _ADJ["hover"], _ADJ["active"], _ADJ["dots"], _ADJ["sel"], _ADJ["box"] = [], [], [], [], None
        context.window_manager.modal_handler_add(self)
        self._header()
        self._refresh(context)
        return {'RUNNING_MODAL'}

    def _header(self):
        what = "rows" if self.mode == 'CENTER' else "vertices"
        self.area.header_text_set(
            f"Adjust {what}: hover a strand to show its points | click / Shift+click / box-drag to select, drag to move | A = all of this strand | "
            "Alt/MMB/Wheel = navigate | RMB/Esc/Enter = finish")

    def _end(self):
        _ADJ["hover"], _ADJ["active"], _ADJ["dots"], _ADJ["sel"], _ADJ["box"] = [], [], [], [], None
        self.area.header_text_set(None)
        self.area.tag_redraw()

    def _window_region(self, event):
        return viewport_region_at(self.area, event)

    def _candidates(self, context):
        """{key: (world anchor, [vertex indices])}: one per row (Center) or per vertex (Width)."""
        obj = get_strands_object(context, create=False)
        me = obj.data
        mw = obj.matrix_world
        out = {}
        self.key_sid = {}
        for key, idxs in ribbon_rows(me).items():
            if self.mode == 'CENTER':
                out[key] = (sum((mw @ me.vertices[i].co for i in idxs), Vector()) / len(idxs), idxs)
                self.key_sid[key] = key[0]
            else:
                for i in idxs:
                    out[i] = (mw @ me.vertices[i].co, [i])
                    self.key_sid[i] = key[0]
        return out

    def _refresh(self, context):
        self.cands = self._candidates(context)
        self.selected &= set(self.cands)
        obj = get_strands_object(context, create=False)
        mw, me = obj.matrix_world, obj.data
        if self.focus is not None and self.focus not in set(self.key_sid.values()):
            self.focus = None
        _ADJ["dots"] = [pos for k, (pos, _i) in self.cands.items() if self.key_sid[k] == self.focus]
        _ADJ["sel"] = [[mw @ me.vertices[i].co for i in self.cands[k][1]] for k in self.selected]
        self.area.tag_redraw()

    def _pick(self, event, region):
        rv3d = self.area.spaces.active.region_3d
        mouse = Vector((event.mouse_x - region.x, event.mouse_y - region.y))
        best, best_d = None, 30.0           # pick radius in pixels
        for key, (pos, _idxs) in self.cands.items():
            if self.key_sid[key] != self.focus and key not in self.selected:
                continue                    # only the focused strand (and anything selected) can be picked
            p2 = view3d_utils.location_3d_to_region_2d(region, rv3d, pos)
            if p2 is None:
                continue
            d = (p2 - mouse).length
            if d < best_d:
                best, best_d = key, d
        return best

    def _row_points(self, context, idxs):
        obj = get_strands_object(context, create=False)
        mw = obj.matrix_world
        return [mw @ obj.data.vertices[i].co for i in idxs]

    def _start_grab(self, context, key):
        obj = get_strands_object(context, create=False)
        mw = obj.matrix_world
        items = [self.cands[k][1] for k in self.selected]
        orig = {i: mw @ obj.data.vertices[i].co for idxs in items for i in idxs}
        self.grab = {"anchor": self.cands[key][0], "items": items, "orig": orig, "moved": False}

    def _drag(self, context, event, region):
        s = context.scene.hair_tool
        obj = get_strands_object(context, create=False)
        me, mw = obj.data, obj.matrix_world
        inv = mw.inverted()
        rv3d = self.area.spaces.active.region_3d
        coord = (event.mouse_x - region.x, event.mouse_y - region.y)
        g = self.grab
        if s.snap_to_net:
            hit = raycast_hairnet(context, region, rv3d, coord, s.surface_offset)
            if hit is None:
                return
            target = hit[0]
        else:
            # free move: stay at the depth of the grabbed point, follow the mouse in the view plane
            target = view3d_utils.region_2d_to_location_3d(region, rv3d, coord, g["anchor"])
            if target is None:
                return
        delta = target - g["anchor"]
        if delta.length > 1e-6:
            g["moved"] = True
        for idxs in g["items"]:
            for i in idxs:
                p = g["orig"][i] + delta
                if s.snap_to_net:
                    p = snap_to_hairnet(s.hairnet, p, s.surface_offset)
                me.vertices[i].co = inv @ p
        me.update()
        _ADJ["sel"] = [[mw @ me.vertices[i].co for i in idxs] for idxs in g["items"]]
        self.area.tag_redraw()

    def _commit(self, context):
        obj = get_strands_object(context, create=False)
        a_sid = obj.data.attributes[ATTR_STRAND].data
        edited = {a_sid[i].value for idxs in self.grab["items"] for i in idxs}
        drop_raw(edited)
        store_adjusted_base({k: v for k, v in _collect_grids(obj.data).items() if k in edited})
        bpy.ops.ed.undo_push(message="Adjust hair ribbons")

    def _box_select(self, context, region, shift):
        rv3d = self.area.spaces.active.region_3d
        (x0, y0), (x1, y1) = self.box_start, _ADJ["box"][1]
        lo = (min(x0, x1), min(y0, y1))
        hi = (max(x0, x1), max(y0, y1))
        hit = set()
        for key, (pos, _idxs) in self.cands.items():
            if self.focus is not None and self.key_sid[key] != self.focus:
                continue                    # box select only touches the strand whose points are shown
            p2 = view3d_utils.location_3d_to_region_2d(region, rv3d, pos)
            if p2 is not None and lo[0] <= p2.x <= hi[0] and lo[1] <= p2.y <= hi[1]:
                hit.add(key)
        self.selected = (self.selected | hit) if shift else hit

    def modal(self, context, event):
        if self.token != _TOOL["token"]:
            _ADJ["hover"], _ADJ["active"], _ADJ["dots"], _ADJ["sel"], _ADJ["box"] = [], [], [], [], None
            return {'CANCELLED', 'PASS_THROUGH'}
        if (event.alt or event.type in {'MIDDLEMOUSE', 'WHEELUPMOUSE', 'WHEELDOWNMOUSE',
                                        'TRACKPADPAN', 'TRACKPADZOOM', 'MOUSEROTATE'}
                or event.type.startswith('NUMPAD') or event.type.startswith('NDOF')):
            return {'PASS_THROUGH'}

        if event.type in {'ESC', 'RET', 'NUMPAD_ENTER', 'RIGHTMOUSE'} and event.value == 'PRESS':
            self._end()
            return {'FINISHED'}

        # nothing left to adjust (ribbons cleared or deleted): end the tool
        ribbons = get_strands_object(context, create=False)
        if ribbons is None or len(ribbons.data.vertices) == 0:
            self._end()
            return {'FINISHED'}

        if event.type == 'A' and event.value == 'PRESS' and self.grab is None:
            pool = {k for k in self.cands if self.focus is None or self.key_sid[k] == self.focus}
            self.selected = (self.selected - pool) if pool <= self.selected else (self.selected | pool)
            self._refresh(context)
            return {'RUNNING_MODAL'}

        if event.type == 'LEFTMOUSE':
            if event.value == 'PRESS':
                region = self._window_region(event)
                if region is None:
                    return {'PASS_THROUGH'}
                coord = (event.mouse_x - region.x, event.mouse_y - region.y)
                sid, _o = pick_ribbon(context, self.area, event)
                if sid is not None and sid != self.focus:
                    self.focus = sid
                    self._refresh(context)
                key = self._pick(event, region)
                self.press = {"key": key, "shift": event.shift, "on_ribbon": sid is not None,
                              "was_selected": key in self.selected, "start": coord}
                if key is None:
                    self.box_start = coord
                    _ADJ["box"] = (coord, coord)
                else:
                    if event.shift:
                        if key in self.selected:
                            self.selected.discard(key)
                        else:
                            self.selected.add(key)
                    elif key not in self.selected:
                        self.selected = {key}
                    if key in self.selected:
                        self._start_grab(context, key)
                _ADJ["hover"] = []
                self._refresh(context)
                return {'RUNNING_MODAL'}
            if event.value == 'RELEASE' and self.press is not None:
                region = self._window_region(event) or None
                if self.grab is not None:
                    if self.grab["moved"]:
                        self._commit(context)
                    elif not self.press["shift"] and self.press["was_selected"]:
                        self.selected = {self.press["key"]}     # click on a selected point: keep just it
                    self.grab = None
                elif self.box_start is not None:
                    if region is not None:
                        coord = (event.mouse_x - region.x, event.mouse_y - region.y)
                        _ADJ["box"] = (self.box_start, coord)
                        moved = (Vector(coord) - Vector(self.box_start)).length > 4
                        if moved:
                            self._box_select(context, region, self.press["shift"])
                        elif not self.press["shift"] and not self.press["on_ribbon"]:
                            self.selected = set()               # click on empty space deselects
                    self.box_start = None
                    _ADJ["box"] = None
                self.press = None
                self._refresh(context)
                return {'RUNNING_MODAL'}

        if event.type == 'MOUSEMOVE':
            region = self._window_region(event)
            if region is None:
                return {'PASS_THROUGH'}
            if self.grab is not None:
                self._drag(context, event, region)
            elif self.box_start is not None:
                _ADJ["box"] = (self.box_start, (event.mouse_x - region.x, event.mouse_y - region.y))
                self.area.tag_redraw()
            else:
                sid, _o = pick_ribbon(context, self.area, event)
                if sid is not None and sid != self.focus:
                    self.focus = sid                            # moving over another strand shows its points
                    self._refresh(context)
                key = self._pick(event, region)
                _ADJ["hover"] = (self._row_points(context, self.cands[key][1])
                                 if key is not None and key not in self.selected else [])
                self.area.tag_redraw()
            return {'RUNNING_MODAL'}

        return {'PASS_THROUGH'}

    def cancel(self, context):
        self._end()


class HAIR_OT_select_strand(Operator):
    bl_idname = "hair.select_strand"
    bl_label = "Select Strand"
    bl_description = "Click a ribbon in the viewport to choose the strand to adjust. Right click / Esc cancels"
    bl_options = {'REGISTER', 'UNDO'}

    for_thickness: BoolProperty(default=False, options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return (_mode_ok(context) and context.area is not None and context.area.type == 'VIEW_3D'
                and get_strands_object(context, create=False) is not None)

    def invoke(self, context, event):
        if _toggle_off(context, f"select_{int(self.for_thickness)}"):
            return {'CANCELLED'}
        leave_edit_mode(context)
        obj = get_strands_object(context, create=False)
        if obj is None or len(obj.data.vertices) == 0:
            self.report({'ERROR'}, "No ribbons yet - draw a centerline first (Step 3)")
            return {'CANCELLED'}
        self.area = context.area
        self.token = _new_tool_token()
        _set_active(context, f"select_{int(self.for_thickness)}", self.token)
        _HOVER["edge"] = None
        _STROKE["pts"] = []
        _ADJ["hover"], _ADJ["active"], _ADJ["dots"] = [], [], []
        context.window_manager.modal_handler_add(self)
        self.area.header_text_set("Select strand: click a ribbon | Alt/MMB/Wheel = navigate | RMB/Esc = cancel")
        return {'RUNNING_MODAL'}

    def _end(self):
        _ADJ["hover"] = []
        self.area.header_text_set(None)
        self.area.tag_redraw()

    def modal(self, context, event):
        if self.token != _TOOL["token"]:
            _ADJ["hover"] = []
            return {'CANCELLED', 'PASS_THROUGH'}
        if (event.alt or event.type in {'MIDDLEMOUSE', 'WHEELUPMOUSE', 'WHEELDOWNMOUSE',
                                        'TRACKPADPAN', 'TRACKPADZOOM', 'MOUSEROTATE'}
                or event.type.startswith('NUMPAD') or event.type.startswith('NDOF')):
            return {'PASS_THROUGH'}
        if event.type in {'ESC', 'RIGHTMOUSE'} and event.value == 'PRESS':
            self._end()
            return {'CANCELLED'}
        if event.type == 'MOUSEMOVE':
            if viewport_region_at(self.area, event) is None:
                return {'PASS_THROUGH'}
            _ADJ["hover"] = pick_ribbon(context, self.area, event)[1]
            self.area.tag_redraw()
            return {'RUNNING_MODAL'}
        if event.type == 'LEFTMOUSE' and event.value == 'PRESS':
            if viewport_region_at(self.area, event) is None:
                return {'PASS_THROUGH'}
            sid, _o = pick_ribbon(context, self.area, event)
            if sid is None:
                return {'RUNNING_MODAL'}
            s = context.scene.hair_tool
            obj = get_strands_object(context, create=False)
            rows = strand_row_indices(obj.data, sid)
            s.adj_strand = sid
            s.adj_for_thickness = self.for_thickness
            s.adj_row = max(1, (len(rows) + 1) // 2)
            load_strand_curve(context)
            self._end()
            self.report({'INFO'}, f"Strand {sid} selected ({len(rows)} rows)")
            return {'FINISHED'}
        return {'PASS_THROUGH'}

    def cancel(self, context):
        self._end()


class HAIR_OT_deselect_strand(Operator):
    bl_idname = "hair.deselect_strand"
    bl_label = "Deselect Strand"
    bl_description = "Forget the selected strand (removes its orange outline from the viewport)"
    bl_options = {'INTERNAL'}

    def execute(self, context):
        context.scene.hair_tool.adj_strand = -1
        for area in context.screen.areas:
            area.tag_redraw()
        return {'FINISHED'}


class HAIR_OT_reset_strand_thickness(Operator):
    bl_idname = "hair.reset_strand_thickness"
    bl_label = "Reset to Step 5"
    bl_description = "Remove this strand's own thickness settings so it follows Step 5 again"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        s = context.scene.hair_tool
        obj = get_strands_object(context, create=False)
        if obj is None or s.adj_strand < 0:
            return {'CANCELLED'}
        d = read_overrides(obj)
        d.pop(str(s.adj_strand), None)
        write_overrides(obj, d)
        if obj.modifiers.get(MOD_NAME):
            apply_thickness(context, create=False, weights=True)
        return {'FINISHED'}


class HAIR_OT_select_row(Operator):
    bl_idname = "hair.select_row"
    bl_label = "Select Row"
    bl_options = {'INTERNAL'}

    row: IntProperty(default=1)

    def execute(self, context):
        context.scene.hair_tool.adj_row = self.row
        for area in context.screen.areas:
            area.tag_redraw()
        return {'FINISHED'}


class HAIR_OT_load_strand_curve(Operator):
    bl_idname = "hair.load_strand_curve"
    bl_label = "Reload from Strand"
    bl_description = "Reset the curve to the selected strand's current widths"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        if not load_strand_curve(context):
            self.report({'WARNING'}, "Select a strand first")
            return {'CANCELLED'}
        return {'FINISHED'}


class HAIR_OT_apply_strand_curve(Operator):
    bl_idname = "hair.apply_strand_curve"
    bl_label = "Apply Curve Now"
    bl_description = "Set every row of the selected strand to Max Width x curve (this also happens automatically while you edit)"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        n = apply_strand_curve(context)
        if not n:
            self.report({'WARNING'}, "Select a strand first")
            return {'CANCELLED'}
        self.report({'INFO'}, f"Updated {n} rows")
        return {'FINISHED'}


class HAIR_OT_snap_all(Operator):
    bl_idname = "hair.snap_all"
    bl_label = "Snap All to Hairnet"
    bl_description = "Move every ribbon vertex back onto the hairnet surface (use after reshaping the hairnet)"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        s = context.scene.hair_tool
        return (_mode_ok(context) and s.hairnet is not None
                and get_strands_object(context, create=False) is not None)

    def execute(self, context):
        leave_edit_mode(context)
        n = snap_all_to_hairnet(context)
        self.report({'INFO'}, f"Snapped {n} vertices to the hairnet")
        return {'FINISHED'}


class HAIR_OT_clear_width_sample(Operator):
    bl_idname = "hair.clear_width_sample"
    bl_label = "Cancel Width Sample"
    bl_description = "Stop sampling and go back to typing the widths manually"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        s = context.scene.hair_tool
        s.sample_done = False
        s.width_mode = 'MANUAL'
        if context.area:
            context.area.tag_redraw()
        return {'FINISHED'}


class HAIR_OT_create_width_curve(Operator):
    bl_idname = "hair.create_width_curve"
    bl_label = "Create Width Curve"
    bl_description = "Create the width curve editor"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        ensure_width_curve()
        return {'FINISHED'}


class HAIR_OT_reset_width_curve(Operator):
    bl_idname = "hair.reset_width_curve"
    bl_label = "Reset Curve"
    bl_description = "Put the width curve back to the selected Shape preset"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        s = context.scene.hair_tool
        reset_width_mapping(ensure_width_curve().mapping, preset_points(s.width_shape))
        return {'FINISHED'}


def refine_grid(grid, n):
    """Re-sample every row of a grid to n columns (linear along the row), keeping its shape."""
    cols = len(grid[0])
    if cols >= n:
        return grid
    out = []
    for row in grid:
        new = []
        for c in range(n):
            f = c / (n - 1) * (cols - 1)
            a = min(int(f), cols - 2)
            new.append(row[a].lerp(row[a + 1], f - a))
        out.append(new)
    return out


class HAIR_OT_refine_width_points(Operator):
    bl_idname = "hair.refine_width_points"
    bl_label = "Add Width Points (keep shape)"
    bl_description = ("Give every ribbon 5 points across its width without changing its shape, widths or "
                      "hand edits, so Round / Trapezoid thickness shapes can show up")
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return _mode_ok(context) and get_strands_object(context, create=False) is not None

    def execute(self, context):
        leave_edit_mode(context)
        s = context.scene.hair_tool
        obj = get_strands_object(context, create=False)
        n = max(5, s.width_points)
        grids = _collect_grids(obj.data)
        _write_grids(obj.data, {k: refine_grid(g, n) for k, g in grids.items()})
        base = read_adjusted_base()
        if base:
            store_adjusted_base({k: refine_grid(g, n) for k, g in base.items()})
        s.width_points = n
        if obj.modifiers.get(MOD_NAME):
            update_thickness_weights(obj, s)
        self.report({'INFO'}, f"{len(grids)} ribbon(s) now have {n} width points")
        return {'FINISHED'}


class HAIR_OT_rebuild(Operator):
    bl_idname = "hair.rebuild_strands"
    bl_label = "Apply Rows & Width"
    bl_description = "Re-resample ribbons to the row count / width segments and re-apply the width profile"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return _mode_ok(context) and get_strands_object(context, create=False) is not None

    def execute(self, context):
        leave_edit_mode(context)
        n = rebuild_strands(context, context.scene.hair_tool.only_selected)
        self.report({'INFO'}, f"Rebuilt {n} ribbon(s)")
        return {'FINISHED'}


class HAIR_OT_clear(Operator):
    bl_idname = "hair.clear_strands"
    bl_label = "Clear All Ribbons"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return _mode_ok(context) and get_strands_object(context, create=False) is not None

    def invoke(self, context, event):
        leave_edit_mode(context)
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        get_strands_object(context, create=False).data.clear_geometry()
        clear_raw()
        write_overrides(get_strands_object(context, create=False), {})
        _ADJ["hover"], _ADJ["active"], _ADJ["dots"] = [], [], []
        _STROKE["pts"] = []
        return {'FINISHED'}


def _drop_sids_from_data_mesh(name, sids):
    me = bpy.data.meshes.get(name)
    if me is None or len(me.vertices) == 0:
        return
    bm = bmesh.new()
    bm.from_mesh(me)
    layer = bm.verts.layers.int.get(ATTR_STRAND)
    if layer is not None:
        doomed = [v for v in bm.verts if v[layer] in sids]
        if doomed:
            bmesh.ops.delete(bm, geom=doomed, context='VERTS')
            bm.to_mesh(me)
    bm.free()


def delete_strands(obj, sids):
    """Remove whole ribbons (and their stored original strokes / adjusted bases)."""
    me = obj.data
    bm = bmesh.new()
    bm.from_mesh(me)
    layer = bm.verts.layers.int.get(ATTR_STRAND)
    if layer is not None:
        doomed = [v for v in bm.verts if v[layer] in sids]
        if doomed:
            bmesh.ops.delete(bm, geom=doomed, context='VERTS')
        bm.to_mesh(me)
    bm.free()
    me.update()
    _drop_sids_from_data_mesh(raw_name(), sids)
    _drop_sids_from_data_mesh(base_name(), sids)
    d = read_overrides(obj)
    if any(str(k) in d for k in sids):
        for k in sids:
            d.pop(str(k), None)
        write_overrides(obj, d)


class HAIR_OT_clear_selected(Operator):
    bl_idname = "hair.clear_selected"
    bl_label = "Clear Selected Ribbons"
    bl_description = ("Object Mode: click ribbons in the viewport to delete them one by one (right click / Esc "
                      "to finish). Edit Mode on Hair_Ribbons: deletes the ribbons that have selected vertices")
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = get_strands_object(context, create=False)
        if obj is None:
            return False
        if context.mode == 'OBJECT':
            return context.area is not None and context.area.type == 'VIEW_3D'
        return context.mode == 'EDIT_MESH' and context.edit_object == obj

    # --- Edit Mode: delete the ribbons that have selected vertices ---
    def execute(self, context):
        obj = get_strands_object(context, create=False)
        me = obj.data
        if context.mode != 'EDIT_MESH':
            self.report({'WARNING'}, "Use the button in the viewport to click ribbons")
            return {'CANCELLED'}
        bm = bmesh.from_edit_mesh(me)
        layer = bm.verts.layers.int.get(ATTR_STRAND)
        sids = {v[layer] for v in bm.verts if v.select} if layer is not None else set()
        if not sids:
            self.report({'WARNING'}, "Nothing selected - select ribbon vertices first, or use Object Mode and click ribbons")
            return {'CANCELLED'}
        bmesh.ops.delete(bm, geom=[v for v in bm.verts if v[layer] in sids], context='VERTS')
        bmesh.update_edit_mesh(me)
        _drop_sids_from_data_mesh(raw_name(), sids)
        _drop_sids_from_data_mesh(base_name(), sids)
        self.report({'INFO'}, f"Cleared {len(sids)} ribbon(s)")
        return {'FINISHED'}

    # --- Object Mode: click ribbons to delete them ---
    def invoke(self, context, event):
        if _toggle_off(context, "clear_sel"):
            return {'CANCELLED'}
        if context.mode == 'EDIT_MESH':
            return self.execute(context)
        self.area = context.area
        self.token = _new_tool_token()
        _set_active(context, "clear_sel", self.token)
        self.removed = 0
        _HOVER["edge"] = None
        _STROKE["pts"] = []
        _ADJ["hover"], _ADJ["active"], _ADJ["dots"] = [], [], []
        context.window_manager.modal_handler_add(self)
        self.area.header_text_set("Clear: click a ribbon to delete it | Alt/MMB/Wheel = navigate | RMB/Esc/Enter = finish")
        return {'RUNNING_MODAL'}

    def _end(self):
        _ADJ["hover"] = []
        self.area.header_text_set(None)
        self.area.tag_redraw()

    def _pick(self, context, event):
        return pick_ribbon(context, self.area, event)

    def modal(self, context, event):
        if self.token != _TOOL["token"]:
            _ADJ["hover"] = []
            return {'CANCELLED', 'PASS_THROUGH'}
        if (event.alt or event.type in {'MIDDLEMOUSE', 'WHEELUPMOUSE', 'WHEELDOWNMOUSE',
                                        'TRACKPADPAN', 'TRACKPADZOOM', 'MOUSEROTATE'}
                or event.type.startswith('NUMPAD') or event.type.startswith('NDOF')):
            return {'PASS_THROUGH'}
        if event.type in {'ESC', 'RET', 'NUMPAD_ENTER', 'RIGHTMOUSE'} and event.value == 'PRESS':
            self._end()
            return {'FINISHED'} if self.removed else {'CANCELLED'}
        obj = get_strands_object(context, create=False)
        if obj is None or len(obj.data.vertices) == 0:
            self._end()
            return {'FINISHED'} if self.removed else {'CANCELLED'}
        if event.type == 'MOUSEMOVE':
            if viewport_region_at(self.area, event) is None:
                return {'PASS_THROUGH'}
            _sid, outline = self._pick(context, event)
            _ADJ["hover"] = outline
            self.area.tag_redraw()
            return {'RUNNING_MODAL'}
        if event.type == 'LEFTMOUSE' and event.value == 'PRESS':
            if viewport_region_at(self.area, event) is None:
                return {'PASS_THROUGH'}
            sid, _outline = self._pick(context, event)
            if sid is not None:
                delete_strands(obj, {sid})
                self.removed += 1
                _ADJ["hover"] = []
                bpy.ops.ed.undo_push(message="Clear hair ribbon")
                self.report({'INFO'}, f"Ribbon deleted ({self.removed} so far)")
                self.area.tag_redraw()
            return {'RUNNING_MODAL'}
        return {'PASS_THROUGH'}

    def cancel(self, context):
        self._end()


def _point_in_poly(pt, poly):
    inside = False
    n = len(poly)
    j = n - 1
    for i in range(n):
        pi, pj = poly[i], poly[j]
        if (pi.y > pt.y) != (pj.y > pt.y):
            x = (pj.x - pi.x) * (pt.y - pi.y) / (pj.y - pi.y) + pi.x
            if pt.x < x:
                inside = not inside
        j = i
    return inside


class HAIR_OT_add_thickness(Operator):
    bl_idname = "hair.add_thickness"
    bl_label = "Apply Thickness"
    bl_description = "Add a Solidify modifier driven by a vertex group: thin edges, thick center"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = get_strands_object(context, create=False)
        return _mode_ok(context) and obj is not None and len(obj.data.vertices) > 0

    def execute(self, context):
        leave_edit_mode(context)
        mod = apply_thickness(context, create=True, weights=True)
        if mod is None:
            self.report({'ERROR'}, "No ribbons found. Draw some centerlines first")
            return {'CANCELLED'}
        context.scene.hair_tool.adj_strand = -1      # done adjusting: drop the strand outline
        return {'FINISHED'}


class HAIR_OT_remove_thickness(Operator):
    bl_idname = "hair.remove_thickness"
    bl_label = "Remove Thickness"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = get_strands_object(context, create=False)
        return _mode_ok(context) and obj is not None and obj.modifiers.get(MOD_NAME) is not None

    def execute(self, context):
        leave_edit_mode(context)
        obj = get_strands_object(context, create=False)
        obj.modifiers.remove(obj.modifiers[MOD_NAME])
        context.scene.hair_tool.adj_strand = -1
        return {'FINISHED'}


class HAIR_OT_bake_thickness(Operator):
    bl_idname = "hair.bake_thickness"
    bl_label = "Apply Thickness (Bake)"
    bl_description = "Apply the thickness modifier into real quad geometry. Further ribbon edits then need a new draw"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = get_strands_object(context, create=False)
        return _mode_ok(context) and obj is not None and obj.modifiers.get(MOD_NAME) is not None

    def invoke(self, context, event):
        leave_edit_mode(context)
        return context.window_manager.invoke_confirm(
            self, event, message="Bake thickness into the mesh? The thickness sliders stop working afterwards.")

    def execute(self, context):
        obj = get_strands_object(context, create=False)
        with context.temp_override(object=obj, active_object=obj, selected_objects=[obj]):
            bpy.ops.object.modifier_apply(modifier=MOD_NAME)
        context.scene.hair_tool.adj_strand = -1
        return {'FINISHED'}


# ----------------------------------------------------------------------------
# UI
# ----------------------------------------------------------------------------

class HAIR_PT_main(Panel):
    bl_label = "Maozao Hair"
    bl_idname = "HAIR_PT_main"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Maozao Hair"

    def draw(self, context):
        self.layout.label(text="Smooth > Hairnet > Width > Draw > Adjust > Thickness > Object")


class _SubPanel:
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Maozao Hair"
    bl_parent_id = "HAIR_PT_main"


class HAIR_PT_smooth(_SubPanel, Panel):
    bl_label = "Smooth"
    bl_idname = "HAIR_PT_smooth"
    bl_order = 0
    bl_options = {'HIDE_HEADER'}      # always visible: it applies to every strand

    def draw(self, context):
        layout = self.layout
        s = context.scene.hair_tool
        layout.label(text="Smooth")
        layout.prop(s, "use_smooth")
        if s.use_smooth:
            layout.prop(s, "smooth_amount", slider=True)
            n_adj = adjusted_strand_count(context)
            if n_adj:
                split = layout.split(factor=0.65)
                split.prop(s, "smooth_adjusted")
                split.label(text=f"{n_adj} adjusted")


class HAIR_PT_hairnet(_SubPanel, Panel):
    bl_label = "Step 1: Hairnet"
    bl_idname = "HAIR_PT_hairnet"
    bl_order = 1

    def draw(self, context):
        layout = self.layout
        s = context.scene.hair_tool
        net = s.hairnet

        layout.prop(s, "hairnet", text="")
        row = layout.row(align=True)
        row.operator("hair.add_hairnet", icon='ADD')
        row.operator("hair.set_hairnet", text="Use Active", icon='EYEDROPPER')

        if net is not None:
            ribbons = get_strands_object(context, create=False)
            layout.label(
                text=f"Ribbons of this hairnet: {ribbon_count(context)}" if ribbons else "No ribbons on this hairnet yet",
                icon='MESH_GRID')
        orphans = orphan_ribbon_objects()
        if orphans:
            box = layout.box()
            box.alert = True
            box.label(text=f"{len(orphans)} ribbon object(s) belong to a deleted hairnet", icon='ERROR')
            box.operator("hair.clean_orphans", icon='TRASH')
        if net is not None:
            hidden = net.hide_get()
            row = layout.row(align=True)
            row.operator("hair.toggle_hairnet",
                         text="Show" if hidden else "Hide",
                         icon='HIDE_ON' if hidden else 'HIDE_OFF')
            row.operator("hair.edit_hairnet", icon='EDITMODE_HLT',
                         depress=context.mode == 'EDIT_MESH' and context.edit_object == net)

        col = layout.column(align=True)
        col.label(text="Grid")
        col.prop(s, "net_segments", slider=True)
        col.prop(s, "net_dome_rings", slider=True)
        col.prop(s, "net_body_rings", slider=True)
        col = layout.column(align=True)
        col.label(text="Size")
        col.prop(s, "net_radius", slider=True)
        col.prop(s, "net_body_height", slider=True)
        layout.operator("hair.regenerate_hairnet", icon='FILE_REFRESH')


class HAIR_PT_width(_SubPanel, Panel):
    bl_label = "Step 2: Width"
    bl_idname = "HAIR_PT_width"
    bl_order = 2

    def draw(self, context):
        layout = self.layout
        s = context.scene.hair_tool

        layout.prop(s, "width_mode", expand=True)
        if s.width_mode == 'SAMPLE':
            if not s.sample_done:
                # hint disappears once an edge has actually been selected
                hint = layout.box()
                hint.alert = True
                hint.label(text="Select an edge on the hairnet", icon='INFO')
                hint.label(text="Edge width: not selected yet")
                row = hint.row(align=True)
                row.operator("hair.sample_width", text="Select Edge", icon='EYEDROPPER', depress=tool_active("sample"))
                row.operator("hair.clear_width_sample", text="", icon='X')
            else:
                row = layout.row(align=True)
                row.prop(s, "sampled_width", text="Edge", slider=True)
                row.operator("hair.sample_width", text="", icon='EYEDROPPER', depress=tool_active("sample"))
                row.operator("hair.clear_width_sample", text="", icon='X')
        else:
            layout.prop(s, "mid_width", slider=True)
            layout.operator("hair.sample_width", text="Sample from Edge", icon='EYEDROPPER', depress=tool_active("sample"))
        layout.prop(s, "mid_random", slider=True)

        # width curve: left = root, right = tip, height = fraction of Max Width
        layout.separator()
        layout.label(text="Width along strand  (left = root, right = tip)")
        node = get_width_node()
        if node is not None:
            layout.prop(s, "width_shape")
            layout.template_curve_mapping(node, "mapping", type='NONE', levels=False, brush=False,
                                          use_negative_slope=False, show_tone=False, show_presets=False)
            if s.width_mode == 'SAMPLE' and not s.sample_done:
                layout.label(text="Root -   |   Tip -   |   Max -   (no edge selected yet)")
            else:
                f = width_curve_function()
                w = max_width(s)
                layout.label(text=f"Root {w * f(0.0) * 1000:.1f} mm   |   Tip {w * f(1.0) * 1000:.1f} mm   |   Max {w * 1000:.1f} mm")
            layout.operator("hair.reset_width_curve", icon='LOOP_BACK')
        else:
            layout.operator("hair.create_width_curve", icon='ADD')


class HAIR_PT_draw(_SubPanel, Panel):
    bl_label = "Step 3: Draw Centerline"
    bl_idname = "HAIR_PT_draw"
    bl_order = 3

    def draw(self, context):
        layout = self.layout
        s = context.scene.hair_tool

        layout.operator("hair.draw_strands", icon='BRUSH_DATA', depress=tool_active("draw"))

        layout.prop(s, "mirror_x")

        col = layout.column(align=True)
        col.prop(s, "surface_offset", slider=True)
        col.prop(s, "min_step", slider=True)

        layout.separator()
        col = layout.column(align=True)
        col.prop(s, "point_count", slider=True)
        col.prop(s, "width_points", slider=True)
        layout.operator("hair.rebuild_strands", icon='FILE_REFRESH')
        layout.prop(s, "only_selected")

        layout.separator()
        row = layout.row(align=True)
        row.operator("hair.clear_selected", text="Clear Selected (click)", icon='TRASH', depress=tool_active("clear_sel"))
        row.operator("hair.clear_strands", text="Clear All", icon='TRASH')
        count = ribbon_count(context)
        layout.label(text=f"Ribbons in scene: {count}", icon='MESH_GRID')
        stray = stray_ribbon_count(context)
        if stray:
            box = layout.box()
            box.alert = True
            box.label(text=f"{stray} ribbons are far from the hairnet", icon='ERROR')
            box.label(text="(hairnet moved/scaled after drawing?)")
            box.label(text="Clear All Ribbons, or Snap All in Step 4")


class HAIR_PT_adjust(_SubPanel, Panel):
    bl_label = "Step 4: Adjust Shape (Optional)"
    bl_idname = "HAIR_PT_adjust"
    bl_options = {'DEFAULT_CLOSED'}
    bl_order = 4

    def _strand_header(self, layout, context, s):
        obj = get_strands_object(context, create=False)
        rows = strand_row_indices(obj.data, s.adj_strand) if obj is not None and s.adj_strand >= 0 else []
        box = layout.box()
        if rows:
            box.label(text=f"Strand {s.adj_strand}  -  {len(rows)} rows", icon='MESH_GRID')
        else:
            box.alert = True
            box.label(text="No strand selected yet", icon='INFO')
        row = box.row(align=True)
        row.operator("hair.select_strand", text="Select Strand" if not rows else "Select Another Strand",
                     icon='RESTRICT_SELECT_OFF', depress=bool(rows) or tool_active("select_0"))
        if rows:
            row.operator("hair.deselect_strand", text="", icon='X')
        return rows

    def draw(self, context):
        layout = self.layout
        s = context.scene.hair_tool
        layout.row().prop(s, "adjust_tab", expand=True)

        if s.adjust_tab == 'VERTEX':
            row = layout.row()
            row.prop(s, "snap_to_net", toggle=True,
                     text="Snap to Hairnet: " + ("On" if s.snap_to_net else "Off"))
            layout.label(text="Move Centerline = whole row  |  Vertices = one point")
            op = layout.operator("hair.adjust_strands", text="Move Centerline", icon='ORIENTATION_CURSOR',
                                 depress=tool_active("adjust_CENTER"))
            op.mode = 'CENTER'
            op = layout.operator("hair.adjust_strands", text="Adjust Vertices (one by one)", icon='ARROW_LEFTRIGHT',
                                 depress=tool_active("adjust_WIDTH"))
            op.mode = 'WIDTH'
            layout.operator("hair.snap_all", icon='SNAP_FACE')

        elif s.adjust_tab == 'WIDTH':
            rows = self._strand_header(layout, context, s)
            if rows:
                n = len(rows)
                layout.label(text="Pick a row (1 = root, %d = tip):" % n)
                grid = layout.grid_flow(row_major=True, columns=7, even_columns=True, align=True)
                cur = min(max(s.adj_row, 1), n)
                for r in range(1, n + 1):
                    op = grid.operator("hair.select_row", text=str(r), depress=(r == cur))
                    op.row = r
                layout.prop(s, "adj_row_width", slider=True)
                layout.row().prop(s, "snap_to_net", toggle=True,
                                  text="Snap to Hairnet: " + ("On" if s.snap_to_net else "Off"))

        else:  # CURVE
            rows = self._strand_header(layout, context, s)
            if rows:
                node = get_strand_curve_node()
                if node is None:
                    layout.operator("hair.load_strand_curve", icon='FILE_REFRESH')
                else:
                    layout.label(text="Width along this strand  (left = root, right = tip)")
                    layout.label(text="Edits apply to the strand live", icon='INFO')
                    layout.template_curve_mapping(node, "mapping", type='NONE', levels=False, brush=False,
                                                  use_negative_slope=False, show_tone=False, show_presets=False)
                    layout.prop(s, "adj_curve_max", slider=True)
                    layout.operator("hair.apply_strand_curve", icon='CHECKMARK')
                    layout.operator("hair.load_strand_curve", icon='FILE_REFRESH')

        layout.label(text="Smooth (Step 3) can include adjusted strands", icon='INFO')


def _thickness_not_applied_banner(layout, obj):
    """Without the Solidify modifier the thickness settings have no visible effect."""
    if obj is not None and len(obj.data.vertices) > 0 and obj.modifiers.get(MOD_NAME) is None:
        box = layout.box()
        box.alert = True
        box.label(text="Thickness is not applied yet,", icon='ERROR')
        box.label(text="so these settings show nothing.")
        box.operator("hair.add_thickness", text="Apply Thickness", icon='MOD_SOLIDIFY')


class HAIR_PT_thickness(_SubPanel, Panel):
    bl_label = "Step 5: Thickness (all strands)"
    bl_idname = "HAIR_PT_thickness"
    bl_order = 5

    def draw(self, context):
        layout = self.layout
        s = context.scene.hair_tool
        obj = get_strands_object(context, create=False)
        _thickness_not_applied_banner(layout, obj)
        layout.label(text="Default for every strand", icon='INFO')
        layout.prop(s, "thickness_shape")
        col = layout.column(align=True)
        col.prop(s, "thickness", slider=True)
        col.prop(s, "edge_thickness", slider=True)
        col.prop(s, "tip_thin", slider=True)
        if s.thickness_shape in {'DIAMOND', 'ROUND', 'TRAPEZOID'}:
            few = (obj is not None and obj.data.attributes.get(ATTR_COL) is not None
                   and len(obj.data.vertices) > 0
                   and max(d.value for d in obj.data.attributes[ATTR_COL].data) + 1 < 5)
            if few:
                box = layout.box()
                box.alert = True
                box.label(text="Ribbons have only 3 points across,", icon='INFO')
                box.label(text="so Diamond / Round / Trapezoid look the same.")
                box.operator("hair.refine_width_points", icon='MOD_SUBSURF')


class HAIR_PT_thickness_adjust(_SubPanel, Panel):
    bl_label = "Step 6: Adjust Thickness (Optional)"
    bl_idname = "HAIR_PT_thickness_adjust"
    bl_options = {'DEFAULT_CLOSED'}
    bl_order = 6

    def draw(self, context):
        layout = self.layout
        s = context.scene.hair_tool
        obj = get_strands_object(context, create=False)
        have = (obj is not None and s.adj_strand >= 0
                and bool(strand_row_indices(obj.data, s.adj_strand)))
        box = layout.box()
        if have:
            ovr = read_overrides(obj).get(str(s.adj_strand), {})
            box.label(text=f"Strand {s.adj_strand}" + ("  (own settings)" if ovr else "  (follows Step 5)"),
                      icon='MESH_GRID')
        else:
            box.alert = True
            box.label(text="No strand selected yet", icon='INFO')
        row = box.row(align=True)
        op = row.operator("hair.select_strand", text="Select Strand" if not have else "Select Another Strand",
                          icon='RESTRICT_SELECT_OFF', depress=bool(have) or tool_active("select_1"))
        op.for_thickness = True
        if have:
            row.operator("hair.deselect_strand", text="", icon='X')
        _thickness_not_applied_banner(layout, obj)
        if have:
            layout.prop(s, "str_shape")
            col = layout.column(align=True)
            col.prop(s, "str_thickness", slider=True)
            col.prop(s, "str_edge", slider=True)
            col.prop(s, "str_tip", slider=True)
            layout.operator("hair.reset_strand_thickness", icon='LOOP_BACK')
            layout.label(text="Triangle shapes and the offset follow Step 5", icon='INFO')


class HAIR_PT_thickness_apply(_SubPanel, Panel):
    bl_label = "Step 7: Apply Thickness"
    bl_idname = "HAIR_PT_thickness_apply"
    bl_order = 7

    def draw(self, context):
        layout = self.layout
        s = context.scene.hair_tool
        obj = get_strands_object(context, create=False)
        has_mod = obj is not None and obj.modifiers.get(MOD_NAME) is not None
        row = layout.row(align=True)
        row.operator("hair.add_thickness",
                     text="Update Thickness" if has_mod else "Apply Thickness", icon='MOD_SOLIDIFY')
        row.operator("hair.remove_thickness", text="Remove", icon='X')
        layout.operator("hair.bake_thickness", icon='CHECKMARK')


class HAIR_PT_object(_SubPanel, Panel):
    bl_label = "Step 8: Object"
    bl_idname = "HAIR_PT_object"
    bl_order = 8

    def draw(self, context):
        layout = self.layout
        s = context.scene.hair_tool
        obj = get_strands_object(context, create=False)
        n = ribbon_count(context)
        layout.prop(s, "piece_name")
        col = layout.column()
        col.label(text="Pick some ribbons -> Enter:")
        col.operator("hair.create_separate", icon='RESTRICT_SELECT_OFF', depress=tool_active("separate"))
        col.separator()
        col.label(text="Every strand -> its own object:")
        col.operator("hair.separate_all", icon='OUTLINER_OB_MESH')
        col.separator()
        col.label(text=f"All {n} ribbons -> one object:" if obj is not None else "All ribbons -> one object:")
        col.operator("hair.create_object", icon='OUTLINER_OB_MESH')
        layout.label(text="Becomes a plain mesh: Steps 1-7 cannot edit it", icon='ERROR')
        layout.label(text="Finished objects go to 'Hair Pieces'", icon='INFO')


class HAIR_OT_open_step(Operator):
    bl_idname = "hair.open_step"
    bl_label = "Open Step"
    bl_description = "Expand this step and collapse all the others (click again to collapse it)"
    bl_options = {'INTERNAL'}

    step: StringProperty()

    def execute(self, context):
        s = context.scene.hair_tool
        s.open_step = "" if s.open_step == self.step else self.step
        for area in context.screen.areas:
            area.tag_redraw()
        return {'FINISHED'}


# --- accordion: only one step panel is open at a time ---
# every step becomes a header button + a body panel that is only shown while that step is open
_STEP_PANELS = [
    ("hairnet", HAIR_PT_hairnet), ("width", HAIR_PT_width),
    ("draw", HAIR_PT_draw), ("adjust", HAIR_PT_adjust), ("thickness", HAIR_PT_thickness),
    ("thickness_adjust", HAIR_PT_thickness_adjust), ("apply", HAIR_PT_thickness_apply),
    ("object", HAIR_PT_object),
]


def _make_step_header(key, body, index):
    def draw(self, context):
        is_open = context.scene.hair_tool.open_step == key
        op = self.layout.operator("hair.open_step", text=body.bl_label,
                                  icon='TRIA_DOWN' if is_open else 'TRIA_RIGHT')
        op.step = key
    return type("HAIR_PT_hdr_" + key, (_SubPanel, Panel), {
        "bl_label": body.bl_label, "bl_idname": "HAIR_PT_hdr_" + key, "bl_order": 2 * index + 2,
        "bl_options": {'HIDE_HEADER'}, "draw": draw,
    })


def _make_poll(key):
    def poll(cls, context):
        return context.scene.hair_tool.open_step == key
    return classmethod(poll)


_STEP_HEADERS = []
for _i, (_key, _body) in enumerate(_STEP_PANELS):
    _body.bl_options = {'HIDE_HEADER'}
    _body.bl_order = 2 * _i + 3
    _body.poll = _make_poll(_key)
    _STEP_HEADERS.append(_make_step_header(_key, _body, _i))


for _cls in (HAIR_OT_draw_strands, HAIR_OT_sample_width, HAIR_OT_adjust, HAIR_OT_select_strand,
             HAIR_OT_clear_selected, HAIR_OT_create_separate):
    _wrap_tool(_cls)

classes = (
    HAIR_OT_open_step,
    HairToolSettings,
    HAIR_OT_add_hairnet,
    HAIR_OT_regenerate_hairnet,
    HAIR_OT_toggle_hairnet,
    HAIR_OT_edit_hairnet,
    HAIR_OT_create_object,
    HAIR_OT_separate_all,
    HAIR_OT_create_separate_do,
    HAIR_OT_create_separate,
    HAIR_OT_clean_orphans,
    HAIR_OT_set_hairnet,
    HAIR_OT_draw_strands,
    HAIR_OT_sample_width,
    HAIR_OT_adjust,
    HAIR_OT_snap_all,
    HAIR_OT_select_strand,
    HAIR_OT_deselect_strand,
    HAIR_OT_reset_strand_thickness,
    HAIR_OT_select_row,
    HAIR_OT_load_strand_curve,
    HAIR_OT_apply_strand_curve,
    HAIR_OT_clear_width_sample,
    HAIR_OT_create_width_curve,
    HAIR_OT_reset_width_curve,
    HAIR_OT_refine_width_points,
    HAIR_OT_rebuild,
    HAIR_OT_clear,
    HAIR_OT_clear_selected,
    HAIR_OT_add_thickness,
    HAIR_OT_remove_thickness,
    HAIR_OT_bake_thickness,
    HAIR_PT_main,
    HAIR_PT_smooth,
    HAIR_PT_hairnet,
    HAIR_PT_width,
    HAIR_PT_draw,
    HAIR_PT_adjust,
    HAIR_PT_thickness,
    HAIR_PT_thickness_adjust,
    HAIR_PT_thickness_apply,
    HAIR_PT_object,
)
classes = classes + tuple(_STEP_HEADERS)


@persistent
def _on_load_post(_dummy):
    # make sure the width-curve editor exists in every file that is opened
    try:
        ensure_width_curve()
    except Exception:
        pass


def _ensure_later():
    try:
        ensure_width_curve()
    except Exception:
        return 0.5   # data not ready yet, try again shortly
    return None


def register():
    for c in classes:
        bpy.utils.register_class(c)
    bpy.types.Scene.hair_tool = PointerProperty(type=HairToolSettings)
    bpy.app.handlers.load_post.append(_on_load_post)
    bpy.app.timers.register(_ensure_later, first_interval=0.3)
    bpy.app.timers.register(_live_curve_timer, first_interval=0.5)
    if not bpy.app.background:
        _DRAW["failed"] = False
        _DRAW["handle"] = bpy.types.SpaceView3D.draw_handler_add(
            _draw_edge_highlight, (), 'WINDOW', 'POST_VIEW')
        _ADJ["failed"] = False
        _ADJ["handle"] = bpy.types.SpaceView3D.draw_handler_add(
            _draw_adjust_overlay, (), 'WINDOW', 'POST_VIEW')
        _ADJ["box_handle"] = bpy.types.SpaceView3D.draw_handler_add(
            _draw_box_overlay, (), 'WINDOW', 'POST_PIXEL')


def unregister():
    if _ADJ["handle"] is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_ADJ["handle"], 'WINDOW')
        _ADJ["handle"] = None
    if _ADJ["box_handle"] is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_ADJ["box_handle"], 'WINDOW')
        _ADJ["box_handle"] = None
    if _DRAW["handle"] is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_DRAW["handle"], 'WINDOW')
        _DRAW["handle"] = None
    _HOVER["edge"] = None
    if _on_load_post in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_on_load_post)
    if bpy.app.timers.is_registered(_live_curve_timer):
        bpy.app.timers.unregister(_live_curve_timer)
    if bpy.app.timers.is_registered(_ensure_later):
        bpy.app.timers.unregister(_ensure_later)
    del bpy.types.Scene.hair_tool
    for c in reversed(classes):
        bpy.utils.unregister_class(c)


if __name__ == "__main__":
    register()
