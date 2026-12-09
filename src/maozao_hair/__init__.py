import math
import random

import bpy
from bpy.props import (
    BoolProperty,
    EnumProperty,
    FloatProperty,
    IntProperty,
    PointerProperty,
)
from bpy.types import Operator, Panel, PropertyGroup
from bpy_extras import view3d_utils
from mathutils import Vector

STRANDS_NAME = "Hair_Strands"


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
        name="Strands",
        description="Curve object that holds the drawn strands",
        type=bpy.types.Object,
    )

    point_count: IntProperty(
        name="Points per Strand",
        description="Number of control points on each strand",
        default=8, min=2, max=64,
    )
    spline_type: EnumProperty(
        name="Curve Type",
        items=[
            ('NURBS', "Smooth (NURBS)", "Smooth curve, points guide the shape"),
            ('POLY', "Poly", "Straight segments between points, points lie on the stroke"),
        ],
        default='NURBS',
    )

    root_width: FloatProperty(
        name="Root Width", description="Radius at the root of the strand",
        default=0.004, min=0.0, soft_max=0.05, unit='LENGTH', precision=4,
    )
    mid_width: FloatProperty(
        name="Mid Width", description="Radius at the thickest point",
        default=0.008, min=0.0, soft_max=0.05, unit='LENGTH', precision=4,
    )
    tip_width: FloatProperty(
        name="Tip Width", description="Radius at the tip",
        default=0.0005, min=0.0, soft_max=0.05, unit='LENGTH', precision=4,
    )
    mid_position: FloatProperty(
        name="Mid Position",
        description="Where along the strand the thickest point sits (0 = root, 1 = tip)",
        default=0.4, min=0.05, max=0.95, subtype='FACTOR',
    )
    mid_random: FloatProperty(
        name="Mid Width Variation",
        description="Random variation of the mid width per strand",
        default=0.25, min=0.0, max=1.0, subtype='FACTOR',
    )
    seed: IntProperty(name="Seed", default=1, min=0)

    surface_offset: FloatProperty(
        name="Surface Offset",
        description="Lift strands off the hairnet along its normal",
        default=0.002, soft_min=-0.05, soft_max=0.05, unit='LENGTH', precision=4,
    )
    min_step: IntProperty(
        name="Sample Spacing (px)",
        description="Minimum mouse distance between recorded stroke samples",
        default=4, min=1, max=50,
    )
    mirror_x: BoolProperty(
        name="Mirror X",
        description="Also create a mirrored strand across the world X axis",
        default=False,
    )
    bevel_resolution: IntProperty(
        name="Roundness", description="Bevel resolution of the strand cross-section",
        default=2, min=0, max=8,
    )
    only_selected: BoolProperty(
        name="Selected Only",
        description="Rebuild only strands with selected points (Edit Mode selection); all if none",
        default=True,
    )


# ----------------------------------------------------------------------------
# Core helpers (no UI, usable from scripts/tests)
# ----------------------------------------------------------------------------

def smoothstep(x):
    x = max(0.0, min(1.0, x))
    return x * x * (3.0 - 2.0 * x)


def width_profile(t, root, mid, tip, mid_pos):
    """Radius at normalized position t (0 root, 1 tip)."""
    if t <= mid_pos:
        return root + (mid - root) * smoothstep(t / mid_pos)
    return mid + (tip - mid) * smoothstep((t - mid_pos) / (1.0 - mid_pos))


def resample_polyline(points, count):
    """Resample a list of Vectors to `count` points evenly spaced by arc length."""
    if len(points) == 1:
        return [points[0].copy() for _ in range(count)]
    lengths = [0.0]
    for a, b in zip(points, points[1:]):
        lengths.append(lengths[-1] + (b - a).length)
    total = lengths[-1]
    if total <= 1e-9:
        return [points[0].copy() for _ in range(count)]
    out = []
    j = 0
    for i in range(count):
        target = total * i / (count - 1)
        while j < len(lengths) - 2 and lengths[j + 1] < target:
            j += 1
        seg = lengths[j + 1] - lengths[j]
        f = 0.0 if seg <= 1e-12 else (target - lengths[j]) / seg
        out.append(points[j].lerp(points[j + 1], f))
    return out


def strand_widths(s, count, rng):
    mid = s.mid_width * (1.0 + (rng.random() * 2.0 - 1.0) * s.mid_random)
    mid = max(mid, 0.0)
    return [
        width_profile(i / (count - 1), s.root_width, mid, s.tip_width, s.mid_position)
        for i in range(count)
    ]


def get_strands_object(context, create=True):
    s = context.scene.hair_tool
    obj = s.strands
    if obj is not None and obj.name in bpy.data.objects:
        return obj
    obj = bpy.data.objects.get(STRANDS_NAME)
    if obj is not None and obj.type == 'CURVE':
        s.strands = obj
        return obj
    if not create:
        return None
    cu = bpy.data.curves.new(STRANDS_NAME, 'CURVE')
    cu.dimensions = '3D'
    cu.bevel_depth = 1.0  # real width comes from per-point radius
    cu.use_fill_caps = True
    cu.resolution_u = 6
    obj = bpy.data.objects.new(STRANDS_NAME, cu)
    context.collection.objects.link(obj)
    s.strands = obj
    return obj


def apply_curve_settings(obj, s):
    cu = obj.data
    cu.bevel_depth = 1.0
    cu.bevel_resolution = s.bevel_resolution


def _add_spline(cu, kind, coords, radii):
    sp = cu.splines.new(kind)
    sp.points.add(len(coords) - 1)
    for p, c, r in zip(sp.points, coords, radii):
        p.co = (c.x, c.y, c.z, 1.0)
        p.radius = r
    if kind == 'NURBS':
        sp.order_u = min(4, len(coords))
        sp.use_endpoint_u = True
        sp.resolution_u = 6
    sp.use_smooth = True
    return sp


def create_strand(context, world_points, rng=None):
    """Create one strand from stroke points given in world space."""
    s = context.scene.hair_tool
    obj = get_strands_object(context)
    apply_curve_settings(obj, s)
    rng = rng or random.Random(s.seed + len(obj.data.splines))
    inv = obj.matrix_world.inverted()
    local = [inv @ p for p in world_points]
    pts = resample_polyline(local, s.point_count)
    radii = strand_widths(s, s.point_count, rng)
    _add_spline(obj.data, s.spline_type, pts, radii)
    return obj


def _spline_selected(sp):
    pts = sp.bezier_points if sp.type == 'BEZIER' else sp.points
    return any(p.select for p in pts)


def rebuild_strands(context, only_selected):
    """Re-resample point count and re-apply width profile on existing strands."""
    s = context.scene.hair_tool
    obj = get_strands_object(context, create=False)
    if obj is None:
        return 0
    cu = obj.data
    apply_curve_settings(obj, s)

    splines = list(cu.splines)
    if only_selected and any(_spline_selected(sp) for sp in splines):
        flags = [_spline_selected(sp) for sp in splines]
    else:
        flags = [True] * len(splines)

    stored = []
    for sp, rebuild in zip(splines, flags):
        if sp.type == 'BEZIER':
            coords = [p.co.copy() for p in sp.bezier_points]
            radii = [p.radius for p in sp.bezier_points]
            kind = 'POLY'
        else:
            coords = [Vector(p.co[:3]) for p in sp.points]
            radii = [p.radius for p in sp.points]
            kind = sp.type
        stored.append((kind, coords, radii, rebuild))

    cu.splines.clear()
    count = 0
    for i, (kind, coords, radii, rebuild) in enumerate(stored):
        if rebuild:
            coords = resample_polyline(coords, s.point_count)
            radii = strand_widths(s, s.point_count, random.Random(s.seed + i))
            kind = s.spline_type
            count += 1
        _add_spline(cu, kind, coords, radii)
    return count


def raycast_hairnet(context, region, rv3d, coord, offset):
    """Raycast mouse coord onto the hairnet. Returns world position or None."""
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
    return world_loc + world_nrm * offset


# ----------------------------------------------------------------------------
# Operators
# ----------------------------------------------------------------------------

class HAIR_OT_add_hairnet(Operator):
    bl_idname = "hair.add_hairnet"
    bl_label = "Add Hairnet"
    bl_description = "Add a dome-shaped hairnet at the 3D cursor. Reshape it to match the hair volume"
    bl_options = {'REGISTER', 'UNDO'}

    radius: FloatProperty(name="Radius", default=0.11, min=0.001, unit='LENGTH')

    def execute(self, context):
        if context.mode != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')
        bpy.ops.mesh.primitive_uv_sphere_add(
            radius=self.radius, segments=32, ring_count=16,
            location=context.scene.cursor.location,
        )
        net = context.active_object
        net.name = "Hairnet"
        net.data.name = "Hairnet"
        net.display_type = 'WIRE'
        net.hide_render = True
        net.show_in_front = False
        context.scene.hair_tool.hairnet = net
        self.report({'INFO'}, "Hairnet added. Edit it (proportional editing) to shape the hair volume.")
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
    bl_label = "Draw Strands"
    bl_description = (
        "Drag with the left mouse button on the hairnet to draw strands. "
        "Alt/Middle mouse/Wheel navigate. Right click, Esc or Enter to finish"
    )
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.area is not None and context.area.type == 'VIEW_3D'

    def invoke(self, context, event):
        s = context.scene.hair_tool
        if s.hairnet is None:
            self.report({'ERROR'}, "Set a hairnet first (Add Hairnet or Use Active as Hairnet)")
            return {'CANCELLED'}
        if context.mode != 'OBJECT':
            self.report({'ERROR'}, "Switch to Object Mode to draw strands")
            return {'CANCELLED'}
        self.area = context.area
        self.stroke = []        # world-space points
        self.last_px = None
        self.drawing = False
        self.drawn = 0
        context.window_manager.modal_handler_add(self)
        self._set_header(context)
        return {'RUNNING_MODAL'}

    # -- helpers --
    def _set_header(self, context):
        self.area.header_text_set(
            "Hair draw: LMB drag on hairnet = strand | Alt/MMB/Wheel = navigate | RMB/Esc/Enter = finish"
        )

    def _finish(self, context):
        self.area.header_text_set(None)
        return {'FINISHED'} if self.drawn else {'CANCELLED'}

    def _window_region(self, event):
        for r in self.area.regions:
            if r.type == 'WINDOW':
                if r.x <= event.mouse_x < r.x + r.width and r.y <= event.mouse_y < r.y + r.height:
                    return r
        return None

    def _sample(self, context, event, region):
        s = context.scene.hair_tool
        rv3d = self.area.spaces.active.region_3d
        coord = (event.mouse_x - region.x, event.mouse_y - region.y)
        if self.last_px is not None:
            dx = coord[0] - self.last_px[0]
            dy = coord[1] - self.last_px[1]
            if dx * dx + dy * dy < s.min_step ** 2:
                return
        pos = raycast_hairnet(context, region, rv3d, coord, s.surface_offset)
        if pos is not None:
            self.stroke.append(pos)
            self.last_px = coord

    def _commit(self, context):
        s = context.scene.hair_tool
        if len(self.stroke) >= 2:
            create_strand(context, self.stroke)
            self.drawn += 1
            if s.mirror_x:
                create_strand(context, [Vector((-p.x, p.y, p.z)) for p in self.stroke])
            bpy.ops.ed.undo_push(message="Draw hair strand")
            context.area.tag_redraw()
        self.stroke = []
        self.last_px = None
        self.drawing = False

    # -- modal --
    def modal(self, context, event):
        # Let navigation through (Alt covers Industry Compatible keymap)
        if (event.alt or event.type in {'MIDDLEMOUSE', 'WHEELUPMOUSE', 'WHEELDOWNMOUSE',
                                        'TRACKPADPAN', 'TRACKPADZOOM', 'MOUSEROTATE'}
                or event.type.startswith('NUMPAD') or event.type.startswith('NDOF')):
            return {'PASS_THROUGH'}

        if event.type in {'ESC', 'RET', 'NUMPAD_ENTER'} and event.value == 'PRESS':
            if self.drawing and event.type == 'ESC':
                self.stroke = []
                self.drawing = False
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


class HAIR_OT_rebuild(Operator):
    bl_idname = "hair.rebuild_strands"
    bl_label = "Apply Points & Width"
    bl_description = "Re-resample strands to the point count and re-apply the width profile"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and get_strands_object(context, create=False) is not None

    def execute(self, context):
        n = rebuild_strands(context, context.scene.hair_tool.only_selected)
        self.report({'INFO'}, f"Rebuilt {n} strand(s)")
        return {'FINISHED'}


class HAIR_OT_clear(Operator):
    bl_idname = "hair.clear_strands"
    bl_label = "Clear All Strands"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and get_strands_object(context, create=False) is not None

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        get_strands_object(context, create=False).data.splines.clear()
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
        layout = self.layout
        s = context.scene.hair_tool

        box = layout.box()
        box.label(text="1. Hairnet", icon='MESH_UVSPHERE')
        box.prop(s, "hairnet", text="")
        row = box.row(align=True)
        row.operator("hair.add_hairnet", icon='ADD')
        row.operator("hair.set_hairnet", icon='EYEDROPPER')

        box = layout.box()
        box.label(text="2. Draw", icon='GREASEPENCIL')
        box.operator("hair.draw_strands", icon='BRUSH_DATA')
        box.prop(s, "mirror_x")
        box.prop(s, "surface_offset")
        box.prop(s, "min_step")

        box = layout.box()
        box.label(text="3. Strand Shape", icon='CURVE_DATA')
        box.prop(s, "point_count")
        box.prop(s, "spline_type", text="")
        col = box.column(align=True)
        col.prop(s, "root_width")
        col.prop(s, "mid_width")
        col.prop(s, "tip_width")
        box.prop(s, "mid_position")
        box.prop(s, "mid_random")
        box.prop(s, "seed")
        box.prop(s, "bevel_resolution")
        box.prop(s, "only_selected")
        box.operator("hair.rebuild_strands", icon='FILE_REFRESH')
        box.operator("hair.clear_strands", icon='TRASH')

        layout.label(text="Tip: in Edit Mode, Alt+S scales the", icon='INFO')
        layout.label(text="radius of selected points (per-node width).")


classes = (
    HairToolSettings,
    HAIR_OT_add_hairnet,
    HAIR_OT_set_hairnet,
    HAIR_OT_draw_strands,
    HAIR_OT_rebuild,
    HAIR_OT_clear,
    HAIR_PT_main,
)


def register():
    for c in classes:
        bpy.utils.register_class(c)
    bpy.types.Scene.hair_tool = PointerProperty(type=HairToolSettings)


def unregister():
    del bpy.types.Scene.hair_tool
    for c in reversed(classes):
        bpy.utils.unregister_class(c)


if __name__ == "__main__":
    register()
