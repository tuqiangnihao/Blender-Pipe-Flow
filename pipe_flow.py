bl_info = {
    "name": "管道与气液流动 | Pipe Flow",
    "author": "Codex",
    "version": (1, 3, 2),
    "blender": (5, 2, 0),
    "location": "3D 视图 > N > 管道",
    "description": "从线网格或曲线生成带独立管壁、气液和填充动画的管道",
    "category": "Object",
}

import math
import bpy
from bpy.props import PointerProperty

TAG = "_pipeflow_v1"
DIAM = "管道直径 (mm)"
ALPHA = "管壁 Alpha"
ENABLE = "内部气液流动"
MEDIUM = "介质"
REVERSE = "反向流动"
START = "起始"
END = "结束"
SPEED = "流速 (m/s)"
DIV = "轴向细分数"
RES = "圆周边数"
SCALE = "法向轴向缩放"
WALL = "管壁材质"
BEND = "倒角边长 (mm)"
PHASE = "流动相位偏移"
BUMP = "液体凹凸强度"
COLOR = "气液颜色"
LIGHT = "气液发光强度"
FADE = "气体透明范围"
FADE_TIP = "0 全不透明，1 时每段中间 50% 向中心线性渐变至全透明"
VERSION = 5
BEND_TIP = "仅当拐点两侧的边都长于倒角边长的 2 倍时倒角，0 保留原始折线"
# Both existing materials read their original named attributes, now driven by
# the same two sockets. This also works with renamed or edited materials.
FLOW_ATTRS = (
    (COLOR, "pf_water_color", 'FLOAT_COLOR'),
    (BUMP, "pf_bump", 'FLOAT'),
    (LIGHT, "pf_water_light", 'FLOAT'),
    (COLOR, "pf_air_color", 'FLOAT_COLOR'),
    (LIGHT, "pf_air_light", 'FLOAT'),
    (FADE, "pf_gas_fade", 'FLOAT'),
)


class Graph:
    def __init__(self, tree):
        self.tree = tree

    def node(self, kind, x, y, **props):
        node = self.tree.nodes.new(kind)
        node.location = (x, y)
        for k, v in props.items():
            setattr(node, k, v)
        node.select = False
        return node

    def wire(self, node, key, value):
        socket = node.inputs[key]
        if isinstance(value, bpy.types.NodeSocket):
            self.tree.links.new(value, socket)
        elif value is not None:
            socket.default_value = value
        return node

    def math(self, op, a, b, x, y):
        n = self.node("ShaderNodeMath", x, y, operation=op)
        self.wire(n, 0, a)
        self.wire(n, 1, b)
        return n.outputs[0]

    def xyz(self, a, b, c, x, y):
        n = self.node("ShaderNodeCombineXYZ", x, y)
        for i, v in enumerate((a, b, c)):
            self.wire(n, i, v)
        return n.outputs[0]

    def store(self, geo, name, value, dtype, x, y):
        n = self.node("GeometryNodeStoreNamedAttribute", x, y,
                      data_type=dtype, domain='POINT')
        self.wire(n, "Geometry", geo)
        self.wire(n, "Name", name)
        self.wire(n, "Value", value)
        return n.outputs[0]

    def switch(self, condition, a, b, x, y):
        n = self.node("GeometryNodeSwitch", x, y, input_type='GEOMETRY')
        self.wire(n, "Switch", condition)
        self.wire(n, "False", a)
        self.wire(n, "True", b)
        return n.outputs[0]


def gas_shader(mat):
    """Use a triangle wave on the axial coordinate; retain the original band centers."""
    if mat.get("_pf_gas_fade"):
        return mat
    tree = mat.node_tree
    g = Graph(tree)
    mapping = next(n for n in tree.nodes if n.type == 'MAPPING')
    mix = next(n for n in tree.nodes if n.type == 'MIX_SHADER' and
               n.inputs[1].is_linked and n.inputs[1].links[0].from_node.type == 'BSDF_TRANSPARENT')
    y = min(n.location.y for n in tree.nodes) - 550
    x = mix.location.x - 1920
    separate = g.node("ShaderNodeSeparateXYZ", x, y)
    g.wire(separate, 0, mapping.outputs[0])
    repeat = g.math('MULTIPLY', separate.outputs[0], 4.0, x+210, y)
    dist = g.math('PINGPONG', repeat, 0.5, x+420, y)
    fade = g.node("ShaderNodeAttribute", x, y-310, attribute_name="pf_gas_fade")
    half = g.math('MULTIPLY', fade.outputs["Fac"], 0.25, x+420, y-310)
    numerator = g.math('SUBTRACT', half, dist, x+640, y)
    denominator = g.math('MAXIMUM', half, 1e-8, x+640, y-310)
    transparent = g.math('DIVIDE', numerator, denominator, x+860, y)
    transparent.node.use_clamp = True
    # Skip the far surface of the gas so it does not double the opacity.
    geometry = g.node("ShaderNodeNewGeometry", x+860, y-320)
    mask = g.math('MAXIMUM', transparent, geometry.outputs["Backfacing"], x+1080, y)
    visible = g.math('SUBTRACT', 1.0, mask, x+1300, y)
    g.wire(mix, 0, visible)
    mat["_pf_gas_fade"] = True
    return mat


def gas_variant(source):
    if source.get("_pf_gas_fade"):
        return source
    for mat in bpy.data.materials:
        if mat.get("_pf_gas_fade") and mat.get("_pf_fade_source") == source.name_full:
            return mat
    mat = source.copy()
    mat.use_fake_user = False
    mat["_pf_fade_source"] = source.name_full
    return gas_shader(mat)


def medium_material(name):
    # The source materials may be shared by older objects. Only edit private copies.
    for mat in bpy.data.materials:
        if mat.get("_pf_medium_v3") == name:
            return gas_variant(mat) if name == "air" else mat
    source = bpy.data.materials.get(name)
    nodes = list(source.node_tree.nodes) if source and source.node_tree else []
    attrs = {n.attribute_name for n in nodes if n.type == 'ATTRIBUTE'}
    types = {n.type for n in nodes}
    required = {'BUMP', 'BSDF_PRINCIPLED'} if name == "water" else {'EMISSION'}
    if {'aaa', 'speed', 'x_scale'} <= attrs and required <= types:
        mat = source.copy()
        mat.use_fake_user = False
        mat.name = "气液 · " + name
    else:
        mat = fallback_medium(name if not source else "气液 · " + name, name)
    g = Graph(mat.node_tree)
    nodes = list(mat.node_tree.nodes)
    water = name == "water"
    bs = next(n for n in nodes if n.type == ('BSDF_PRINCIPLED' if water else 'EMISSION'))
    x, y = bs.location
    def attr(key, ax, ay, output="Fac"):
        node = g.node("ShaderNodeAttribute", ax, ay, attribute_name=key)
        return node.outputs[output]
    previous = bs.inputs['Base Color' if water else 'Color']
    old = previous.links[0].from_node if previous.is_linked else None
    if old and old.type == 'OBJECT_INFO':
        cx, cy = old.location
    else:
        cx, cy = x-250, y+330
    color = attr("pf_water_color" if water else "pf_air_color", cx, cy, "Color")
    if water:
        bump = next(n for n in nodes if n.type == 'BUMP')
        g.wire(bump, "Strength", attr("pf_bump", bump.location.x-220, bump.location.y-330))
        g.wire(bs, "Base Color", color)
        g.wire(bs, "Emission Color", color)
        g.wire(bs, "Emission Strength", attr("pf_water_light", x-260, y-630))
    else:
        g.wire(bs, "Color", color)
        strength = bs.inputs["Strength"]
        base = strength.links[0].from_socket if strength.is_linked else strength.default_value
        gain = attr("pf_air_light", x-490, y-155)
        g.wire(bs, "Strength", g.math('MULTIPLY', base, gain, x-230, y-40))
    if old and old.type == 'OBJECT_INFO' and not any(s.is_linked for s in old.outputs):
        mat.node_tree.nodes.remove(old)
    mat["_pf_medium_v3"] = name
    return gas_shader(mat) if not water else mat


def fallback_medium(material_name, name):
    mat = bpy.data.materials.new(material_name)
    mat.use_nodes = True
    tree = mat.node_tree
    tree.nodes.clear()
    g = Graph(tree)
    out = g.node("ShaderNodeOutputMaterial", 890, 0)
    mapping = g.node("ShaderNodeMapping", -680, 0)
    for i, attr in enumerate(("aaa", "speed", "x_scale")):
        a = g.node("ShaderNodeAttribute", -930, 140-i*240, attribute_name=attr)
        g.wire(mapping, ("Vector", "Location", "Scale")[i], a.outputs["Vector"])
    color = g.node("ShaderNodeObjectInfo", -220, 340).outputs["Color"]
    noise = g.node("ShaderNodeTexNoise", -425, 0)
    g.wire(noise, "Vector", mapping.outputs[0])
    g.wire(noise, "Scale", 10.0 if name == "water" else 8.0)
    g.wire(noise, "Detail", 5.0)
    if name == "water":
        bump = g.node("ShaderNodeBump", -120, 0)
        g.wire(bump, "Height", noise.outputs[0])
        g.wire(bump, "Distance", 0.035)
        g.wire(bump, "Strength", 0.25)
        bs = g.node("ShaderNodeBsdfPrincipled", 300, 120)
        for key, val in (("Base Color", color), ("Roughness", 0.1), ("IOR", 1.333),
                         ("Transmission Weight", 0.72), ("Normal", bump.outputs[0])):
            g.wire(bs, key, val)
    else:
        split = g.node("ShaderNodeSeparateXYZ", -410, -450)
        g.wire(split, 0, mapping.outputs[0])
        f = g.math('MULTIPLY', split.outputs[0], 4.0, -220, -450)
        wave = g.math('PINGPONG', f, 1.0, 0, -450)
        strength = g.math('MULTIPLY', noise.outputs[0], 2.5, -120, 0)
        glow = g.node("ShaderNodeEmission", 140, 250)
        g.wire(glow, 0, color)
        g.wire(glow, 1, strength)
        clear = g.node("ShaderNodeBsdfTransparent", 220, 0)
        bs = g.node("ShaderNodeMixShader", 530, 130)
        g.wire(bs, 0, wave)
        g.wire(bs, 1, clear.outputs[0])
        g.wire(bs, 2, glow.outputs[0])
    g.wire(out, "Surface", bs.outputs[0])
    return mat


def clean_wall(mat):
    """Remove only the color override created by Pipe Flow 1.0."""
    if mat.get("pf_version") == 2:
        return mat
    tree = mat.node_tree
    for n in list(tree.nodes):
        if n.label == "管壁颜色覆盖" and n.type in {'MIX_RGB', 'MIX_SHADER'}:
            base = n.inputs[1]
            for link in list(n.outputs[0].links):
                if base.is_linked:
                    tree.links.new(base.links[0].from_socket, link.to_socket)
                elif n.type == 'MIX_RGB':
                    link.to_socket.default_value = base.default_value[:]
            tree.nodes.remove(n)
        elif n.label in {"管壁 Alpha", "管壁显隐"}:
            n.label = ""
    for n in list(tree.nodes):
        if (n.type == 'ATTRIBUTE' and n.attribute_name in {"pf_color", "pf_tint"}
                and not any(s.is_linked for s in n.outputs)):
            tree.nodes.remove(n)
    mat["pf_version"] = 2
    return mat


def wall_material(source):
    if source and source.get(TAG):
        return clean_wall(source)
    if not source:
        source = bpy.data.materials.get("copper")
    name = "管壁 · " + (source.name if source else "copper")
    existing = bpy.data.materials.get(name)
    if existing and existing.get(TAG):
        return clean_wall(existing)
    # Reuse the adapted material. Alpha is read per object from the geometry.
    mat = source.copy() if source else bpy.data.materials.new(name)
    if source:
        mat.name = name
    mat.use_fake_user = False
    mat.use_nodes = True
    tree = mat.node_tree
    g = Graph(tree)
    if not source:
        bs = next(n for n in tree.nodes if n.type == 'BSDF_PRINCIPLED')
        g.wire(bs, "Base Color", (0.6657, 0.2539, 0.0344, 1.0))
        g.wire(bs, "Metallic", 1.0)
        g.wire(bs, "Roughness", 0.25)
    outputs = [n for n in tree.nodes if n.type == 'OUTPUT_MATERIAL' and n.is_active_output]
    shaders = [n for n in tree.nodes if n.type == 'BSDF_PRINCIPLED']
    for bs in shaders:
        # The reference copper shader uses the legacy scalar "aaa" for opacity.
        alpha = bs.inputs["Alpha"]
        if alpha.is_linked:
            src = alpha.links[0].from_node
            if src.type == 'ATTRIBUTE' and src.attribute_name == "aaa":
                tree.links.remove(alpha.links[0])
                alpha.default_value = 1
    for output in outputs:
        surf = output.inputs["Surface"]
        if not surf.is_linked:
            continue
        orig = surf.links[0].from_socket
        x, y = output.location
        output.location.x += 490
        alpha = g.node("ShaderNodeAttribute", x, y+330, attribute_name="pf_alpha")
        clear = g.node("ShaderNodeBsdfTransparent", x, y+70)
        mix = g.node("ShaderNodeMixShader", x+240, y+80)
        g.wire(mix, 0, alpha.outputs["Fac"])
        g.wire(mix, 1, clear.outputs[0])
        g.wire(mix, 2, orig)
        g.wire(output, "Surface", mix.outputs[0])
    mat["pf_version"] = 2
    mat[TAG] = True
    return mat


def protect_short_edges(g, setback, radius, deltas):
    # Two neighboring corners can each consume one setback on their shared edge.
    # Both vectors are in scaled Blender units, before direction normalization.
    spans = []
    for i, delta in enumerate(deltas):
        length = g.node("ShaderNodeVectorMath", -2490, -1290 - i*240, operation='LENGTH')
        g.wire(length, 0, delta)
        spans.append(length.outputs["Value"])
    shortest = g.math('MINIMUM', spans[0], spans[1], -2220, -1280)
    threshold = g.math('MULTIPLY', setback, 2.0, -1740, -1150)
    allowed = g.math('GREATER_THAN', shortest, threshold, -1470, -1020)
    return g.math('MULTIPLY', radius, allowed, -1080, -495)


def offset_radius(g, setback):
    # For interior angle a, arc radius = tangent setback * tan(a/2).
    # Work on the profile centerline in scaled coordinates, per control point.
    pos = g.node("GeometryNodeInputPosition", -3400, -540).outputs[0]
    idx = g.node("GeometryNodeInputIndex", -3400, -800).outputs[0]
    vectors = []
    deltas = []
    for i, step in enumerate((-1, 1)):
        y = -400 - 460*i
        other = g.node("GeometryNodeOffsetPointInCurve", -3160, y)
        g.wire(other, "Point Index", idx)
        g.wire(other, "Offset", step)
        at = g.node("GeometryNodeFieldAtIndex", -2940, y, domain='POINT', data_type='FLOAT_VECTOR')
        g.wire(at, "Index", other.outputs["Point Index"])
        g.wire(at, "Value", pos)
        delta = g.node("ShaderNodeVectorMath", -2720, y, operation='SUBTRACT')
        g.wire(delta, 0, at.outputs[0])
        g.wire(delta, 1, pos)
        deltas.append(delta.outputs[0])
        direction = g.node("ShaderNodeVectorMath", -2510, y, operation='NORMALIZE')
        g.wire(direction, 0, delta.outputs[0])
        vectors.append(direction.outputs[0])
    # |u-v| / |u+v| is tan(a/2) for normalized outgoing edge vectors.
    lengths = []
    for i, op in enumerate(('SUBTRACT', 'ADD')):
        y = -400 - 460*i
        pair = g.node("ShaderNodeVectorMath", -2290, y, operation=op)
        g.wire(pair, 0, vectors[0])
        g.wire(pair, 1, vectors[1])
        length = g.node("ShaderNodeVectorMath", -2080, y, operation='LENGTH')
        g.wire(length, 0, pair.outputs[0])
        lengths.append(length.outputs["Value"])
    factor = g.math('DIVIDE', lengths[0], lengths[1], -1860, -460)
    curved = g.math('GREATER_THAN', lengths[1], 0.0001, -1860, -850)
    ratio = g.math('MULTIPLY', factor, curved, -1640, -460)
    radius = g.math('MULTIPLY', ratio, setback, -1300, -450)
    return protect_short_edges(g, setback, radius, deltas)


def make_tree(units):
    for group in bpy.data.node_groups:
        if group.get(TAG) == units and group.get("pf_version") == VERSION and group.bl_idname == 'GeometryNodeTree':
            return group
    tree = bpy.data.node_groups.new("管道 · 气液流动", "GeometryNodeTree")
    tree.is_modifier = True
    g = Graph(tree)
    interface = tree.interface
    interface.new_socket(name="几何", in_out='OUTPUT', socket_type="NodeSocketGeometry")
    interface.new_socket(name="路径", in_out='INPUT', socket_type="NodeSocketGeometry")

    def socket(name, kind, default=None, lo=None, hi=None, desc=""):
        s = interface.new_socket(name=name, in_out='INPUT', socket_type="NodeSocket"+kind)
        if default is not None:
            s.default_value = default
        if lo is not None:
            s.min_value = lo
        if hi is not None:
            s.max_value = hi
        if hasattr(s, "force_non_field"):
            s.force_non_field = True
        s.description = desc
        return s

    socket(DIAM, "Float", 12, 1.01, 100000, "外径，内流体直径自动减 1 mm")
    socket(WALL, "Material", desc="在 N 面板的管道选项卡选择源材质").hide_in_modifier = True
    socket(ALPHA, "Float", 1, 0, 1, "0 完全隐藏管壁，1 保持原材质")
    # Preserve identifiers of all animated sockets after the two removed inputs.
    retired = [socket("_reserved", "Float") for _ in range(2)]
    socket(ENABLE, "Bool", True)
    socket(MEDIUM, "Menu")
    socket(REVERSE, "Bool", False, desc="同时反转填充起点和纹理运动方向")
    socket(START, "Float", 0, 0, 1, "沿流动方向的起始比例")
    socket(END, "Float", 1, 0, 1, "从 0 到 1 打关键帧可表现管道充满")
    socket(SPEED, "Float", 0.1, 0, 1000, "沿中心线的纹理速度，0 表示静止")
    socket(SCALE, "Float", 4, 0.001, 10000, "沿轴向的法向纹理重复倍数，不改变实际流速")
    socket(DIV, "Int", 8, 1, 128, "每段曲线的求值分辨率")
    socket(RES, "Int", 32, 3, 256, "截面的圆周边数")

    socket(BEND, "Float", 15, 0, 100000, BEND_TIP)
    socket(PHASE, "Float", 0, 0, 1000, "给轴向噪声坐标添加固定偏移，不改变填充位置和流速")
    socket(COLOR, "Color", (0.06, 0.42, 0.95, 1))
    socket(BUMP, "Float", 0.2, 0, 1, "控制液体材质凹凸节点的强度，0 为平滑")
    socket(LIGHT, "Float", 0, 0, 1000, "水和气体共用的发光强度，气体保留纹理明暗变化")
    socket(FADE, "Float", 1, 0, 1, FADE_TIP)
    for unused in reversed(retired):
        interface.remove(unused)

    def inputs(x, y):
        n = g.node("NodeGroupInput", x, y)
        n.width = 165
        return n.outputs

    # Build both profiles in world-size axes even when object scale is unapplied.
    p = inputs(-2200, 550)
    obj = g.node("GeometryNodeSelfObject", -2430, -60)
    info = g.node("GeometryNodeObjectInfo", -2200, -60, transform_space='ORIGINAL')
    g.wire(info, 0, obj.outputs[0])
    tr = g.node("GeometryNodeTransform", -1960, 550)
    g.wire(tr, "Geometry", p["路径"])
    g.wire(tr, "Scale", info.outputs["Scale"])
    sep = g.node("GeometryNodeSeparateComponents", -1750, 550)
    g.wire(sep, 0, tr.outputs[0])
    edges = g.node("GeometryNodeMeshToCurve", -1550, 550)
    g.wire(edges, "Mesh", sep.outputs["Mesh"])
    raw = g.node("GeometryNodeJoinGeometry", -1280, 550)
    g.wire(raw, 0, edges.outputs[0])
    g.wire(raw, 0, sep.outputs["Curve"])
    res = g.node("GeometryNodeSetSplineResolution", -750, 550)
    g.wire(res, 0, raw.outputs[0])
    g.wire(res, "Resolution", p[DIV])
    unit = g.node("GeometryNodeSetCurveRadius", -550, 550)
    g.wire(unit, 0, res.outputs[0])
    g.wire(unit, "Radius", 1.0)
    sample = g.node("GeometryNodeResampleCurve", -350, 550)
    g.wire(sample, "Mode", 'Evaluated')
    g.wire(sample, 0, unit.outputs[0])
    fillet = g.node("GeometryNodeFilletCurve", -1060, 100)
    g.wire(fillet, "Curve", raw.outputs[0])
    g.wire(fillet, "Mode", 'Poly')
    mm = g.math('MULTIPLY', p[BEND], 0.001/units, -1530, -110)
    g.wire(fillet, "Radius", offset_radius(g, mm))
    g.wire(fillet, "Count", p[DIV])
    g.wire(fillet, "Limit Radius", True)
    even = g.node("GeometryNodeSetCurveRadius", -850, 100)
    g.wire(even, 0, fillet.outputs[0])
    g.wire(even, "Radius", 1.0)
    active = g.math('GREATER_THAN', p[BEND], 0.0, -650, 90)
    path = g.switch(active, sample.outputs[0], even.outputs[0], -130, 590)

    def profile(diameter, x, y):
        ctrl = inputs(x-420, y+110)
        radius = g.math('MULTIPLY', diameter, 0.0005/units, x-210, y-20)
        circle = g.node("GeometryNodeCurvePrimitiveCircle", x, y, mode='RADIUS')
        g.wire(circle, "Radius", radius)
        g.wire(circle, "Resolution", ctrl[RES])
        return circle.outputs[0]

    def sweep(center, circle, x, y):
        tube = g.node("GeometryNodeCurveToMesh", x, y)
        g.wire(tube, "Curve", center)
        g.wire(tube, "Profile Curve", circle)
        g.wire(tube, "Fill Caps", True)
        smooth = g.node("GeometryNodeSetShadeSmooth", x+200, y, domain='FACE')
        count = g.node("GeometryNodeInputMeshFaceNeighbors", x-210, y-240)
        sides = g.math('LESS_THAN', count.outputs["Vertex Count"], 4.5, x, y-240)
        g.wire(smooth, 0, tube.outputs[0])
        g.wire(smooth, "Shade Smooth", sides)
        return smooth.outputs[0]

    def assign(geo, material, x, y):
        n = g.node("GeometryNodeSetMaterial", x, y)
        g.wire(n, "Geometry", geo)
        g.wire(n, "Material", material)
        return n.outputs[0]

    w = inputs(-670, 1120)
    outer = profile(w[DIAM], 0, 960)
    shell = sweep(path, outer, 300, 1020)
    wc = inputs(540, 720)
    shell = g.store(shell, "pf_alpha", wc[ALPHA], 'FLOAT', 900, 1020)
    shell = assign(shell, wc[WALL], 1450, 1020)
    visible = g.math('GREATER_THAN', wc[ALPHA], 0, 1450, 670)
    shell = g.switch(visible, None, shell, 1690, 1020)

    # Reverse BEFORE trimming. Coordinates are captured on the untrimmed path.
    f = inputs(-360, 0)
    rev = g.node("GeometryNodeReverseCurve", -120, 300)
    g.wire(rev, 0, path)
    flow = g.switch(f[REVERSE], path, rev.outputs[0], 90, 300)
    param = g.node("GeometryNodeSplineParameter", 60, -240)
    arc = g.math('SUBTRACT', 1.0, param.outputs["Factor"], 260, -240)
    flow = g.store(flow, "pf_u", arc, 'FLOAT', 470, 300)
    length = g.node("GeometryNodeSplineLength", 10, -690)
    meters = g.math('MULTIPLY', length.outputs["Length"], units, 220, -690)
    safe = g.math('MAXIMUM', meters, 1e-8, 430, -690)
    time = g.node("GeometryNodeInputSceneTime", 10, -1030)
    dist = g.math('MULTIPLY', time.outputs["Seconds"], f[SPEED], 220, -1030)
    offset = g.math('DIVIDE', dist, safe, 650, -730)
    phase = g.math('MULTIPLY', offset, f[SCALE], 860, -730)
    phase = g.math('ADD', phase, f[PHASE], 1060, -1030)
    flow = g.store(flow, "speed", g.xyz(phase, 0, 0, 1260, -820), 'FLOAT_VECTOR', 1290, 300)
    flow = g.store(flow, "x_scale", g.xyz(f[SCALE], 1, 1, 1280, -370), 'FLOAT_VECTOR', 1500, 300)
    trim = g.node("GeometryNodeTrimCurve", 1730, 300, mode='FACTOR')
    t = inputs(1490, -160)
    g.wire(trim, "Curve", flow)
    g.wire(trim, "Start", t[START])
    g.wire(trim, "End", t[END])
    d = g.math('SUBTRACT', t[DIAM], 1.0, 1720, -550)
    inner = profile(d, 2180, -600)
    # Sample a unit-circumference circle in the profile's own coordinate system.
    # The last and first vertices are neighbors in 3D noise space, even on bends.
    position = g.node("GeometryNodeInputPosition", 1730, -1080)
    normal = g.node("ShaderNodeVectorMath", 1940, -1080, operation='NORMALIZE')
    g.wire(normal, 0, position.outputs["Position"])
    ring = g.node("ShaderNodeVectorMath", 2160, -1080, operation='SCALE')
    g.wire(ring, 0, normal.outputs[0])
    g.wire(ring, "Scale", 1.0 / math.tau)
    inner = g.store(inner, "pf_ring", ring.outputs[0], 'FLOAT_VECTOR', 2410, -550)
    flow = sweep(trim.outputs[0], inner, 2630, 300)
    u = g.node("GeometryNodeInputNamedAttribute", 2780, -280, data_type='FLOAT')
    g.wire(u, "Name", "pf_u")
    coords = g.node("GeometryNodeInputNamedAttribute", 2570, -790, data_type='FLOAT_VECTOR')
    g.wire(coords, "Name", "pf_ring")
    yz = g.node("ShaderNodeSeparateXYZ", 2790, -790)
    g.wire(yz, 0, coords.outputs["Attribute"])
    uv = g.xyz(u.outputs["Attribute"], yz.outputs["X"], yz.outputs["Y"], 3030, -310)
    flow = g.store(flow, "aaa", uv, 'FLOAT_VECTOR', 3250, 300)
    style = inputs(3440, -120)
    for j, (key, attr_name, dtype) in enumerate(FLOW_ATTRS):
        flow = g.store(flow, attr_name, style[key], dtype, 3470 + j*215, 300)
    medium = g.node("GeometryNodeMenuSwitch", 4770, -120, data_type='MATERIAL')
    medium.width = 185
    ctrl = inputs(4290, -120)
    for i, (label, name) in enumerate((("液体 · water", "water"), ("气体 · air", "air"))):
        medium.enum_items[i].name = label
        g.wire(medium, i+1, medium_material(name))
    g.wire(medium, 0, ctrl[MEDIUM])
    flow = assign(flow, medium.outputs[0], 5000, 300)
    valid = g.math('GREATER_THAN', ctrl[END], ctrl[START], 4830, -530)
    on = g.math('MULTIPLY', valid, ctrl[ENABLE], 5070, -530)
    flow = g.switch(on, None, flow, 5230, 300)
    join = g.node("GeometryNodeJoinGeometry", 5450, 740)
    g.wire(join, 0, shell)
    g.wire(join, 0, flow)
    back = g.node("ShaderNodeVectorMath", 5430, -230, operation='DIVIDE')
    g.wire(back, 0, (1, 1, 1))
    obj2 = g.node("GeometryNodeSelfObject", 5000, -900)
    info2 = g.node("GeometryNodeObjectInfo", 5210, -900, transform_space='ORIGINAL')
    g.wire(info2, 0, obj2.outputs[0])
    g.wire(back, 1, info2.outputs["Scale"])
    final = g.node("GeometryNodeTransform", 5680, 740)
    g.wire(final, "Geometry", join.outputs[0])
    g.wire(final, "Scale", back.outputs[0])
    output = g.node("NodeGroupOutput", 5910, 740)
    g.wire(output, 0, final.outputs[0])
    for n in tree.nodes:
        if n.type == 'GROUP_INPUT':
            for s in n.outputs:
                if not s.is_linked:
                    s.hide = True
    tree["pf_version"] = VERSION
    tree[TAG] = units
    return tree

def modifier(obj):
    if obj is not None:
        for m in obj.modifiers:
            if m.type == 'NODES' and m.node_group and m.node_group.get(TAG):
                return m
    return None


def setting(mod, key):
    socket = mod.node_group.interface.items_tree[key]
    return getattr(mod.properties.inputs, socket.identifier)


def expose_materials(obj, mod, previous=None):
    # Do not touch shared meshes or unrelated material slots.
    if obj.data.users > 1 or not obj.data.is_editable:
        return
    slots = obj.data.materials
    wall = setting(mod, WALL).value
    if previous and previous != wall and previous.get(TAG):
        index = slots.find(previous.name)
        if index != -1 and slots.find(wall.name) == -1:
            slots[index] = wall
    menu = next(n for n in mod.node_group.nodes if n.type == 'MENU_SWITCH')
    for mat in (wall, menu.inputs[1].default_value, menu.inputs[2].default_value):
        if mat and slots.find(mat.name) == -1:
            slots.append(mat)
    obj.active_material_index = slots.find(wall.name)


def refresh_wall(obj, context):
    mod = modifier(obj)
    if mod:
        previous = setting(mod, WALL).value
        src = obj.pipeflow_source
        wall = wall_material(src)
        if src != wall:
            obj.pipeflow_source = wall
            return
        setting(mod, WALL).value = wall
        expose_materials(obj, mod, previous)
        obj.update_tag()


def attach(obj, scene, source=None, diameter=12):
    mod = obj.modifiers.new("管道 · 气液流动", 'NODES')
    try:
        mod.node_group = make_tree(scene.unit_settings.scale_length)
        setting(mod, DIAM).value = max(1.01, diameter)
        obj.pipeflow_source = wall_material(source)
        if not setting(mod, WALL).value:
            refresh_wall(obj, None)
        obj.update_tag()
        return mod
    except Exception:
        obj.modifiers.remove(mod)
        raise


def legacy(obj):
    return next((m for m in obj.modifiers if m.type == 'NODES' and m.node_group
                 and m.node_group.name.split('.')[0] in {'pipe', '转流水'}), None)


def from_path(src, scene, collection):
    old = legacy(src)
    diameter = 12.0
    if old:
        items = old.node_group.interface.items_tree
        if items.get("粗细"):
            diameter = setting(old, "粗细").value * 2000 * scene.unit_settings.scale_length
    obj = bpy.data.objects.new(src.name + " · 气液管道", src.data.copy())
    collection.objects.link(obj)
    obj.data.materials.clear()
    obj.matrix_world = src.matrix_world.copy()
    try:
        attach(obj, scene, diameter=diameter)
    except Exception:
        bpy.data.objects.remove(obj, do_unlink=True)
        raise
    return obj


def shared_controls(old, prefix):
    # Keep identifiers/keyframes of the chosen medium and preserve the node layout.
    new = old.copy()
    interface = new.interface
    other = "气体" if prefix == "液体" else "液体"
    for suffix, shared in (("颜色", COLOR), ("发光强度", LIGHT)):
        keep = interface.items_tree[prefix + suffix]
        remove = interface.items_tree[other + suffix]
        for node in new.nodes:
            if node.type != 'GROUP_INPUT':
                continue
            target = node.outputs.get(keep.name)
            if target is None:
                continue
            for link in list(node.outputs[remove.name].links):
                target.hide = False
                new.links.new(target, link.to_socket)
        keep.name = shared
        keep.description = "液体和气体共用，切换介质时保持不变"
        interface.remove(remove)
    interface.items_tree["弯管圆角 (mm)"].name = BEND
    interface.items_tree[BEND].description = BEND_TIP
    interface.items_tree[BEND].default_value = 15.0
    g = Graph(new)
    fillet = next(n for n in new.nodes if n.type == 'FILLET_CURVE')
    raw = fillet.inputs["Curve"].links[0].from_socket
    mm = fillet.inputs["Radius"].links[0].from_socket
    g.wire(fillet, "Radius", offset_radius(g, mm))
    res = next(n for n in new.nodes if n.type == 'SET_SPLINE_RESOLUTION')
    previous = res.inputs[0].links[0].from_node
    g.wire(res, 0, raw)
    for kind in ('JOIN_GEOMETRY', 'CURVE_SPLINE_TYPE', 'SUBDIVIDE_CURVE'):
        if previous.type != kind or previous.outputs[0].is_linked:
            break
        parents = [link.from_node for link in previous.inputs[0].links
                   if link.from_node.type in {'CURVE_SPLINE_TYPE', 'SUBDIVIDE_CURVE'}]
        new.nodes.remove(previous)
        if not parents:
            break
        previous = parents[0]
    fade = interface.new_socket(name=FADE, in_out='INPUT', socket_type="NodeSocketFloat")
    fade.min_value, fade.max_value = 0, 1
    fade.default_value = 1.0
    fade.description = FADE_TIP
    fade.force_non_field = True
    selector = next(n for n in new.nodes if n.type == 'MENU_SWITCH')
    selector.inputs[2].default_value = gas_variant(selector.inputs[2].default_value)
    assign = next(link.to_node for link in selector.outputs[0].links
                  if link.to_node.type == 'SET_MATERIAL')
    src = assign.inputs["Geometry"].links[0].from_socket
    for n in new.nodes:
        if n.location.x > 4450:
            n.location.x += 250
    controls = next(n for n in new.nodes if n.type == 'GROUP_INPUT' and n.outputs[COLOR].is_linked)
    for n in new.nodes:
        if n.type == 'GROUP_INPUT':
            n.outputs[FADE].hide = n != controls
    styled = g.store(src, "pf_gas_fade", controls.outputs[FADE], 'FLOAT', 4545, 300)
    g.wire(assign, "Geometry", styled)
    new["pf_version"] = VERSION
    return new


def upgrade_short_edges(mod):
    # Only patch the fillet branch. Keep the user's materials, input IDs and animation.
    old = mod.node_group
    new = old.copy()
    try:
        g = Graph(new)
        fillet = next(n for n in new.nodes if n.type == 'FILLET_CURVE')
        radius = fillet.inputs["Radius"].links[0].from_socket
        setback = radius.node.inputs[1].links[0].from_socket
        deltas = [n.inputs[0].links[0].from_socket for n in new.nodes
                  if n.type == 'VECT_MATH' and n.operation == 'NORMALIZE'
                  and n.inputs[0].is_linked and n.inputs[0].links[0].from_node.type == 'VECT_MATH'
                  and n.inputs[0].links[0].from_node.operation == 'SUBTRACT'
                  and n.inputs[0].links[0].from_node.inputs[0].is_linked
                  and n.inputs[0].links[0].from_node.inputs[0].links[0].from_node.type == 'FIELD_AT_INDEX']
        if len(deltas) != 2:
            raise ValueError("无法识别原有的前后边方向，已保留原节点组")
        g.wire(fillet, "Radius", protect_short_edges(g, setback, radius, deltas))
        new.interface.items_tree[BEND].description = BEND_TIP
        new["pf_version"] = VERSION
    except Exception:
        bpy.data.node_groups.remove(new)
        raise
    mod.node_group = new
    mod.id_data.update_tag()


def upgrade(obj):
    mod = modifier(obj)
    selected_material = obj.active_material_index
    old = mod.node_group
    if old.get("pf_version") == VERSION:
        return
    if old.get("pf_version") == 4:
        upgrade_short_edges(mod)
        return
    prefix = "气体" if setting(mod, MEDIUM).value.startswith("气体") else "液体"
    if old.get("pf_version") == 3:
        old_color = tuple(setting(mod, prefix + "颜色").value)
        old_light = setting(mod, prefix + "发光强度").value
        new = shared_controls(old, prefix)
    else:
        old_color = tuple(obj.color)
        old_light = 1.0 if prefix == "气体" else 0.0
        new = make_tree(old[TAG])
    keys = [s.name for s in new.interface.items_tree
            if s.in_out == 'INPUT' and s.socket_type != 'NodeSocketGeometry'
            and old.interface.items_tree.get(s.name) is not None]
    for key in keys:
        if new.interface.items_tree[key].identifier != old.interface.items_tree[key].identifier:
            raise ValueError("节点接口不匹配，已保留原组")
    values = {key: setting(mod, key).value for key in keys}
    if old.interface.items_tree.get("弯管圆角 (mm)"):
        values[BEND] = setting(mod, "弯管圆角 (mm)").value
    previous_menu = next(n for n in old.nodes if n.type == 'MENU_SWITCH')
    media = [s.default_value for s in (previous_menu.inputs[1], previous_menu.inputs[2])]
    mod.node_group = new
    for key, value in values.items():
        if setting(mod, key).value != value:
            setting(mod, key).value = value
    setting(mod, COLOR).value = old_color
    setting(mod, LIGHT).value = old_light
    menu = next(n for n in new.nodes if n.type == 'MENU_SWITCH')
    if obj.data.users == 1 and obj.data.is_editable:
        slots = obj.data.materials
        for i, original in enumerate(media):
            replacement = menu.inputs[i+1].default_value
            if original and slots.find(original.name) >= 0 and slots.find(replacement.name) < 0:
                slots[slots.find(original.name)] = replacement
    obj.pipeflow_source = wall_material(values[WALL])
    expose_materials(obj, mod)
    if selected_material < len(obj.material_slots):
        obj.active_material_index = selected_material
    if not old.users:
        old_name = old.name
        old.name = old_name + " (旧版)"
        new.name = old_name
    obj.update_tag()


class OBJECT_OT_pipeflow_upgrade(bpy.types.Operator):
    """更新倒角规则，跳过邻接短边的拐点"""
    bl_idname = "object.pipeflow_upgrade"
    bl_label = "更新管道节点"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        obj = context.active_object
        if not modifier(obj):
            return {'CANCELLED'}
        upgrade(obj)
        return {'FINISHED'}


class OBJECT_OT_pipeflow_create(bpy.types.Operator):
    """使用网格边或曲线作为管道中心线，旧管道将复制原始中心线"""
    bl_idname = "object.pipeflow_create"
    bl_label = "生成气液管道"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return (context.mode == 'OBJECT' and obj is not None and obj.type in {'MESH', 'CURVE'}
                and obj.is_editable and not modifier(obj))

    def execute(self, context):
        obj = context.active_object
        if obj.type == 'MESH' and (not obj.data.edges or obj.data.polygons):
            self.report({'WARNING'}, "请选择只有边的中心线网格，或一条曲线")
            return {'CANCELLED'}
        if min(abs(v) for v in obj.matrix_world.to_scale()) < 1e-8:
            self.report({'WARNING'}, "请先修正物体的零缩放")
            return {'CANCELLED'}
        if legacy(obj):
            new = from_path(obj, context.scene, context.collection)
            for other in context.selected_objects:
                other.select_set(False)
            new.select_set(True)
            context.view_layer.objects.active = new
            self.report({'INFO'}, "已原位复制中心线，请移开副本或隐藏重叠的旧管道")
        else:
            attach(obj, context.scene)
        return {'FINISHED'}


class VIEW3D_PT_pipeflow(bpy.types.Panel):
    bl_label = "管道与气液流动"
    bl_idname = "VIEW3D_PT_pipeflow"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "管道"

    def draw(self, context):
        layout = self.layout
        obj = context.active_object
        mod = modifier(obj)
        if not mod:
            layout.label(text="选择中心线网格或曲线")
            title = "复制中心线生成管道" if obj and legacy(obj) else "生成气液管道"
            layout.operator("object.pipeflow_create", text=title, icon='MOD_CURVE')
            return

        if mod.node_group.get("pf_version") != VERSION:
            layout.operator("object.pipeflow_upgrade", icon='FILE_REFRESH')
            return

        # Mirror the modifier interface directly, including Socket_N.value
        # animation paths. Never copy values or write scene data during draw.
        layout.use_property_split = False
        box = layout.box()
        wall = setting(mod, WALL).value
        box.prop(obj, "pipeflow_source", text="材质",
                 placeholder=wall.name if wall else "")
        box.label(text=f"气液直径  {setting(mod, DIAM).value - 1:.2f} mm")
        col = layout.column(align=True)
        for socket in mod.node_group.interface.items_tree:
            if (socket.item_type != 'SOCKET' or socket.in_out != 'INPUT'
                    or socket.socket_type == 'NodeSocketGeometry'
                    or socket.hide_in_modifier):
                continue
            data = getattr(mod.properties.inputs, socket.identifier)
            if not hasattr(data, 'value'):
                continue
            name = socket.name
            row = col.row(align=True)
            row.prop(data, "value", text=name, translate=False,
                     slider=name in {ALPHA, START, END, BUMP, FADE})
            row.prop_decorator(data, "value")
        if 0 < setting(mod, BEND).value <= setting(mod, DIAM).value * 0.5:
            layout.label(text="直角处建议大于管半径", icon='INFO')
        if setting(mod, ENABLE).value and setting(mod, END).value <= setting(mod, START).value:
            layout.label(text="当前填充区间为空", icon='INFO')
        if context.space_data.shading.type in {'SOLID', 'WIREFRAME'}:
            layout.label(text="切换材质预览查看颜色和透明度", icon='INFO')


CLASSES = (OBJECT_OT_pipeflow_create, OBJECT_OT_pipeflow_upgrade, VIEW3D_PT_pipeflow)


def register():
    bpy.types.Object.pipeflow_source = PointerProperty(
        name="管壁源材质", type=bpy.types.Material,
        description="选择管壁材质，留空使用管壁 · copper",
        update=refresh_wall)
    for cls in CLASSES:
        bpy.utils.register_class(cls)


def unregister():
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
    del bpy.types.Object.pipeflow_source


if __name__ == "__main__":
    register()
