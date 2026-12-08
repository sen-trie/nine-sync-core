import bpy


OPACITY = "ninesync_studio_opacity"
OPACITY_PATH = f'["{OPACITY}"]'
OWNER = "ninesync_studio_opacity_owner"
SOURCE = "ninesync_studio_opacity_material"
SOURCE_LINK = "ninesync_studio_opacity_link"


def animates_opacity(keys):
    return any(key.opacity != 1.0 for key in keys)


def material_slots(meshes):
    return (slot for mesh in meshes for slot in mesh.material_slots if slot.material is not None)


def opacity_current(root, meshes, enabled):
    if not enabled:
        return OPACITY not in root
    return OPACITY in root and all(slot.material.get(OWNER) == root for slot in material_slots(meshes))


def wrap_material(source, link, root):
    material = source.copy()
    material.name = source.name + " / Studio Opacity"
    material.use_fake_user = False
    material[OWNER] = root
    material[SOURCE] = source
    material[SOURCE_LINK] = link
    try:
        if not material.use_nodes:
            material.use_nodes = True
            principled = next(node for node in material.node_tree.nodes if node.type == "BSDF_PRINCIPLED")
            principled.inputs["Base Color"].default_value = material.diffuse_color
            principled.inputs["Alpha"].default_value = material.diffuse_color[3]
        nodes = material.node_tree.nodes
        links = material.node_tree.links
        for output in [node for node in nodes if node.type == "OUTPUT_MATERIAL" and node.inputs["Surface"].is_linked]:
            surface = output.inputs["Surface"]
            shader = surface.links[0].from_socket
            mix = nodes.new("ShaderNodeMixShader")
            mix.label = "Studio Opacity"
            transparent = nodes.new("ShaderNodeBsdfTransparent")
            mix.location = (output.location.x - 175, output.location.y)
            transparent.location = (mix.location.x - 175, mix.location.y - 150)
            links.new(transparent.outputs[0], mix.inputs[1])
            links.new(shader, mix.inputs[2])
            links.new(mix.outputs[0], surface)
            driver = mix.inputs[0].driver_add("default_value").driver
            driver.type = "AVERAGE"
            value = driver.variables.new()
            value.type = "SINGLE_PROP"
            target = value.targets[0]
            target.id = root
            target.data_path = OPACITY_PATH
            target.use_fallback_value = True
            target.fallback_value = 1.0
    except Exception:
        bpy.data.materials.remove(material)
        raise
    return material


def apply_opacity(root, meshes, first_value):
    slots = list(material_slots(meshes))
    copies = {(material.get(SOURCE), material.get(SOURCE_LINK)): material
              for material in {slot.material for slot in slots} if material.get(OWNER) == root}
    created = []
    try:
        for slot in slots:
            if slot.material.get(OWNER) == root:
                continue
            source = (slot.material, slot.link)
            if source not in copies:
                copies[source] = wrap_material(*source, root)
                created.append(copies[source])
    except Exception:
        for material in created:
            bpy.data.materials.remove(material)
        raise
    root[OPACITY] = float(first_value)
    for slot in slots:
        if slot.material.get(OWNER) != root:
            material = copies[slot.material, slot.link]
            slot.link = "OBJECT"
            slot.material = material


def clear_opacity(root, meshes):
    if OPACITY not in root:
        return
    removed = set()
    for slot in material_slots(meshes):
        material = slot.material
        if material.get(OWNER) != root:
            continue
        removed.add(material)
        if material[SOURCE_LINK] == "DATA":
            slot.material = None
            slot.link = "DATA"
        else:
            slot.material = material.get(SOURCE)
    del root[OPACITY]
    for material in removed:
        if material.users == 0:
            bpy.data.materials.remove(material)
