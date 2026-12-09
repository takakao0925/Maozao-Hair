import math
import random

import bmesh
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

def build_hairnet_mesh(mesh, segments, dome_rings, body_rings, radius, body_height):
    """Bird-cage hairnet: straight cylinder body + rounded dome, open at the bottom.

    Origin sits at mid-height. Vertical lines = `segments`, horizontal rings =
    body_rings (straight part, incl. the open bottom edge) + dome_rings (up to the pole).
    """
    total_h = body_height + radius
    z0 = -total_h / 2.0

    # ring profile: (ring radius, z) from the open bottom edge up to just below the pole
    profile = []
    for i in range(body_rings):                      # straight part, bottom -> body top
        f = i / body_rings
        profile.append((radius, z0 + body_height * f))
    for j in range(dome_rings):                      # dome, starts at body top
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
        return net is not None and context.mode == 'OBJECT'

    def invoke(self, context, event):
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
        if context.mode != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')
        net.hide_set(False)
        for o in context.selected_objects:
            o.select_set(False)
        net.select_set(True)
        context.view_layer.objects.active = net
        bpy.ops.object.mode_set(mode='EDIT')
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
        self.layout.label(text="Hairnet > Draw > Strand Shape")


class _SubPanel:
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Maozao Hair"
    bl_parent_id = "HAIR_PT_main"


class HAIR_PT_hairnet(_SubPanel, Panel):
    bl_label = "Hairnet"
    bl_idname = "HAIR_PT_hairnet"
    bl_order = 0

    def draw(self, context):
        layout = self.layout
        s = context.scene.hair_tool
        net = s.hairnet

        layout.prop(s, "hairnet", text="")
        row = layout.row(align=True)
        row.operator("hair.add_hairnet", icon='ADD')
        row.operator("hair.set_hairnet", text="Use Active", icon='EYEDROPPER')

        if net is not None:
            hidden = net.hide_get()
            row = layout.row(align=True)
            row.operator("hair.toggle_hairnet",
                         text="Show" if hidden else "Hide",
                         icon='HIDE_ON' if hidden else 'HIDE_OFF')
            row.operator("hair.edit_hairnet", icon='EDITMODE_HLT')

        col = layout.column(align=True)
        col.label(text="Grid")
        col.prop(s, "net_segments")
        col.prop(s, "net_dome_rings")
        col.prop(s, "net_body_rings")
        col = layout.column(align=True)
        col.label(text="Size")
        col.prop(s, "net_radius")
        col.prop(s, "net_body_height")
        layout.operator("hair.regenerate_hairnet", icon='FILE_REFRESH')


class HAIR_PT_draw(_SubPanel, Panel):
    bl_label = "Draw"
    bl_idname = "HAIR_PT_draw"
    bl_order = 1

    def draw(self, context):
        layout = self.layout
        s = context.scene.hair_tool
        layout.operator("hair.draw_strands", icon='BRUSH_DATA')
        layout.prop(s, "mirror_x")
        layout.prop(s, "surface_offset")
        layout.prop(s, "min_step")


class HAIR_PT_strand_shape(_SubPanel, Panel):
    bl_label = "Strand Shape"
    bl_idname = "HAIR_PT_strand_shape"
    bl_order = 2

    def draw(self, context):
        layout = self.layout
        s = context.scene.hair_tool
        layout.prop(s, "point_count")
        layout.prop(s, "spline_type", text="")
        col = layout.column(align=True)
        col.prop(s, "root_width")
        col.prop(s, "mid_width")
        col.prop(s, "tip_width")
        layout.prop(s, "mid_position")
        layout.prop(s, "mid_random")
        layout.prop(s, "seed")
        layout.prop(s, "bevel_resolution")
        layout.prop(s, "only_selected")
        layout.operator("hair.rebuild_strands", icon='FILE_REFRESH')
        layout.operator("hair.clear_strands", icon='TRASH')
        layout.label(text="Tip: Edit Mode Alt+S scales point radius", icon='INFO')


classes = (
    HairToolSettings,
    HAIR_OT_add_hairnet,
    HAIR_OT_regenerate_hairnet,
    HAIR_OT_toggle_hairnet,
    HAIR_OT_edit_hairnet,
    HAIR_OT_set_hairnet,
    HAIR_OT_draw_strands,
    HAIR_OT_rebuild,
    HAIR_OT_clear,
    HAIR_PT_main,
    HAIR_PT_hairnet,
    HAIR_PT_draw,
    HAIR_PT_strand_shape,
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
