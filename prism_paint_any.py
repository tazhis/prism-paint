# /// script
# requires-python = ">=3.12"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "Prism Paint"
# author = "tazhis"
# description = "Paint color textures and gradients on face groups, brush strokes or whole models."
# version = "1.5.3"
# ///

import json
import math
import posixpath
import re
import shutil
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile


PROJECT = "Metadata/project_settings.config"
MODEL_SETTINGS = "Metadata/model_settings.config"
MODEL = "3D/3dmodel.model"
RANGES = "Metadata/layer_config_ranges.xml"
CORE = "{http://schemas.microsoft.com/3dmanufacturing/core/2015/02}"
PRODUCTION = "{http://schemas.microsoft.com/3dmanufacturing/production/2015/06}"
IDENTITY = (1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0)
MAX_FILAMENT_SLOTS = 32
MAX_COLORS = 4
GRADIENT_RATIOS = "0.9000,0.1000"
import base64, hashlib, array, urllib.request, urllib.parse

MIX_FIELDS = {
    "filament_is_mixed": "0",
    "filament_mixed_components": "",
    "filament_mixed_sublayer_ratios": "",
    "filament_mixed_gradient": "0",
    "filament_mixed_gradient_range": "",
    "filament_mixed_gradient_curve": "",
    "filament_mixed_gradient_per_part": "0",
}

# These Orca material settings lack the filament_ prefix. Printer and process
# arrays (including nozzle_diameter and the default profiles) are independent.
MATERIAL_FIELDS = set("""
    default_filament_colour required_nozzle_HRC pellet_flow_coefficient
    volumetric_speed_coefficients temperature_vitrification nozzle_temperature
    nozzle_temperature_initial_layer nozzle_temperature_range_low nozzle_temperature_range_high
    cool_plate_temp textured_cool_plate_temp eng_plate_temp hot_plate_temp textured_plate_temp
    cool_plate_temp_initial_layer textured_cool_plate_temp_initial_layer eng_plate_temp_initial_layer
    hot_plate_temp_initial_layer textured_plate_temp_initial_layer supertack_plate_temp_initial_layer
    supertack_plate_temp reduce_fan_stop_start_freq dont_slow_down_outer_wall slow_down_for_layer_cooling
    fan_min_speed fan_max_speed enable_overhang_bridge_fan overhang_fan_speed overhang_fan_threshold
    close_fan_the_first_x_layers close_additional_fan_first_x_layers first_x_layer_fan_speed
    full_fan_speed_layer initial_layer_fan_speed additional_fan_full_speed_layer fan_cooling_layer_time
    slow_down_layer_time slow_down_min_speed activate_air_filtration activate_air_filtration_during_print
    activate_air_filtration_on_completion during_print_exhaust_fan_speed complete_print_exhaust_fan_speed
    additional_cooling_fan_speed enable_pressure_advance pressure_advance adaptive_pressure_advance
    adaptive_pressure_advance_model adaptive_pressure_advance_overhangs adaptive_pressure_advance_bridges
    chamber_temperature support_material_interface_fan_speed internal_bridge_fan_speed ironing_fan_speed
""".split())
PRESET_GROUPS = (
    "inherits_group", "different_settings_to_system", "compatible_machine_expression_group",
    "compatible_process_expression_group",
)


class PaintError(ValueError):
    pass


def enabled(value):
    return value in ("1", 1, "true", "True")


def metadata(element, key, default=None):
    node = element.find(f"metadata[@key='{key}']")
    return node.get("value", default) if node is not None else default


def read_project(archive):
    if not {PROJECT, MODEL_SETTINGS, MODEL}.issubset(archive.namelist()):
        raise PaintError("Open an editable project with a printable object in OrcaSlicer.")
    if any(name.lower().endswith(".gcode") for name in archive.namelist()):
        raise PaintError("Open the editable project in Prepare before running the gradient tool.")
    config = json.loads(archive.read(PROJECT))
    if config.get("printer_technology", "FFF") != "FFF":
        raise PaintError("Select a filament printer before creating the gradient.")
    colors = config.get("filament_colour", [])
    presets = config.get("filament_settings_id", [])
    types = config.get("filament_type", [])
    if not colors or len(colors) != len(presets) or len(colors) != len(types):
        raise PaintError("The project needs physical filament slots with assigned material presets.")
    mixed = config.get("filament_is_mixed", [])
    # Older project copies may give every virtual material its parent's index.
    # Orca needs a distinct index for each material when expanding preset arrays.
    indices = config.get("filament_self_index", [])
    if len(indices) == len(colors):
        for i, flag in enumerate(mixed[:len(indices)]):
            if enabled(flag):
                indices[i] = str(i + 1)
    filaments = [
        {"id": i + 1, "color": color if re.fullmatch(r"#[0-9a-fA-F]{6}", color) else "#999999",
         "name": presets[i], "material": types[i]}
        for i, color in enumerate(colors)
        if i >= len(mixed) or not enabled(mixed[i])
    ]
    if len(filaments) < 2:
        raise PaintError("Add at least two physical filament slots in OrcaSlicer and run the tool again.")

    model_xml=archive.read(MODEL)
    if len(model_xml)>16000000:
        # Only assembly references are needed here. Keep mesh XML in the ZIP.
        model_xml=re.sub(rb'<mesh\b[^>]*>.*?</mesh>',b'<mesh/>',model_xml,flags=re.S)
    model=ET.fromstring(model_xml)
    del model_xml
    settings = ET.fromstring(archive.read(MODEL_SETTINGS))
    if model.get("unit", "millimeter") != "millimeter":
        raise PaintError("The project must use millimeters.")

    instances = {}
    for item in model.findall(f"{CORE}build/{CORE}item"):
        if item.get(PRODUCTION + "path"):
            raise PaintError("The project uses an unsupported object reference.")
        instances.setdefault(item.attrib["objectid"], []).append(item)
    objects = []
    for index, (model_id, items) in enumerate(instances.items(), 1):
        obj = settings.find(f"object[@id='{model_id}']")
        if obj is None or not any(item.get("printable", "1") == "1" for item in items):
            continue
        objects.append({"id": index, "model_id": model_id, "items": items, "settings": obj,
                        "name": metadata(obj, "name", f"Object {index}")})
    if not objects:
        raise PaintError("The current project has no printable objects.")
    for obj in objects:
        if len(objects)>1:obj['name']=f"#{obj['id']} · {obj['name']}"
    return config, model, filaments, objects


def transform(node):
    value = node.get("transform")
    matrix = tuple(map(float, value.split())) if value else IDENTITY
    if len(matrix) != 12 or not all(map(math.isfinite, matrix)):
        raise PaintError("The object has an invalid 3MF transform.")
    return matrix


def color_channels(color):
    if not re.fullmatch(r"#[0-9A-Fa-f]{6}", color):
        color = "#999999"
    return tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))


def mix_color(colors, recipe):
    weighted = [(color_channels(colors[slot - 1]), share) for slot, share in recipe]
    channels = [round(sum(rgb[channel] * share for rgb, share in weighted) / 100) for channel in range(3)]
    return "#" + "".join(f"{value:02X}" for value in channels)


def append_mixed_filaments(config, mixes, split=True):
    count = len(config["filament_colour"])
    sources = [recipe[0][0] - 1 for recipe, _ in mixes]
    total = count + len(mixes)
    if total > MAX_FILAMENT_SLOTS:
        raise PaintError("OrcaSlicer has run out of mixed-filament slots. Use fewer transitions or remove unused mixes.")

    for key, values in config.items():
        if not isinstance(values, list):
            continue
        if key == "filament_self_index" and len(values) == count:
            values.extend(str(slot) for slot in range(count + 1, total + 1))
        elif len(values) == count and (key in MATERIAL_FIELDS or key.startswith("filament_")):
            values.extend([values[source] for source in sources])
        elif key in PRESET_GROUPS and len(values) == count + 2:
            # One process entry, one entry per filament, then the printer entry.
            values[-1:-1] = [values[source + 1] for source in sources]

    for key, default in MIX_FIELDS.items():
        values = config.setdefault(key, [])
        values.extend([default] * (total - len(values)))

    for offset, (recipe, is_gradient) in enumerate(mixes):
        index = count + offset
        color = mix_color(config["filament_colour"], recipe)
        config["filament_colour"][index] = color
        if "filament_multi_colour" in config:
            values = config["filament_multi_colour"]
            values.extend([""] * (total - len(values)))
            values[index] = color
        config["filament_is_mixed"][index] = "1"
        config["filament_mixed_components"][index] = ",".join(str(slot) for slot, _ in recipe)
        config["filament_mixed_sublayer_ratios"][index] = ",".join(f"{share / 100:.4f}" for _, share in recipe)
        config["filament_mixed_gradient"][index] = "1" if is_gradient else "0"
        config["filament_mixed_gradient_range"][index] = GRADIENT_RATIOS if is_gradient else ""
        config["filament_mixed_gradient_curve"][index] = ""
        config["filament_mixed_gradient_per_part"][index] = "1" if is_gradient else "0"

    # The matrix is per nozzle, with rows and columns indexed by project slot.
    # Only the real filaments carry purge values.
    matrix = config.get("flush_volumes_matrix", [])
    if matrix and mixes:
        if len(matrix) % (count * count):
            raise PaintError("Recalculate the flushing volumes in OrcaSlicer and run the tool again.")
        config["flush_volumes_matrix"] = [
            matrix[base + row * count + col] if row < count and col < count else "0"
            for base in range(0, len(matrix), count * count)
            for row in range(total) for col in range(total)
        ]
    vector = config.get("flush_volumes_vector", [])
    if len(vector) == count * 2:
        vector.extend(["0"] * (len(mixes) * 2))
    config["enable_mixed_color_sublayer"] = "1" if split else "0"
    # Orca otherwise reloads the base process preset's value on open.
    differences = config.setdefault("different_settings_to_system", [""] * (total + 2))
    if not differences:
        differences.extend([""] * (total + 2))
    process_keys = differences[0].split(";") if differences[0] else []
    if "enable_mixed_color_sublayer" not in process_keys:
        process_keys.append("enable_mixed_color_sublayer")
    differences[0] = ";".join(process_keys)


def fixed_mix_slots(config):
    options = (config.get(key, []) for key in ("filament_is_mixed", "filament_mixed_components",
                                               "filament_mixed_sublayer_ratios", "filament_mixed_gradient"))
    recipes = {}
    for slot, (mixed, components, ratios, gradient) in enumerate(zip(*options), 1):
        if not enabled(mixed) or enabled(gradient):
            continue
        try:
            ids = tuple(map(int, components.split(",")))
            shares = tuple(float(value) * 100 for value in ratios.split(","))
            weights = tuple(round(share) for share in shares)
        except (ValueError, OverflowError):
            continue
        if (len(ids) == len(weights) and sum(weights) == 100 and
                all(math.isclose(share, weight) for share, weight in zip(shares, weights))):
            recipes.setdefault(tuple(sorted(zip(ids, weights))), slot)
    return recipes


def save_destination(folder, filename):
    directory = Path(folder)
    if not directory.is_absolute() or not directory.is_dir():
        raise PaintError("Choose an existing folder using its full path.")
    name = filename.strip()
    if name.lower().endswith(".3mf"):
        name = name[:-4].rstrip()
    if not name or name.endswith(".") or re.search(r'[<>:"/\\|?*\x00-\x1f]', name):
        raise PaintError("Enter a valid file name without a folder path.")
    target = directory / (name + ".3mf")
    import os
    reserved = os.path.isreserved(target) if hasattr(os.path, 'isreserved') else target.is_reserved()
    if reserved:
        raise PaintError("Choose another file name.")
    if target.exists() or target.is_symlink():
        raise PaintError("That file already exists. Choose a different name.")
    return target


COPY_SUFFIX = "-prism.3mf"


def save_browser(studio, msg):
    reply = {"browser": msg.get("ticket")}
    try:
        if msg["action"] == "saveOptions":
            project = Path(orca.host.plater().project_path() or "Model")
            folder = project.parent if project.is_absolute() else Path.home()
            stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", project.stem).strip() or "Model"
            reply.update(folder=str(folder), home=str(Path.home()), storage=str(studio.storage),
                         filename=stem + COPY_SUFFIX)
        else:
            folder = Path(msg["folder"])
            if not folder.is_absolute():
                raise PaintError("Enter an absolute folder path.")
            folder = folder.resolve(strict=True)
            names = sorted((f.name for f in folder.iterdir() if not f.name.startswith(".") and f.is_dir()),
                           key=str.casefold)
            reply.update(folder=str(folder), up=str(folder.parent), folders=names)
    except Exception as exc:
        reply["problem"] = str(exc) or "Could not open that folder."
    return reply


def write_copy(archive, output, changes):
    try:
        output_file = output.open("xb")
    except FileExistsError:
        raise PaintError("That file already exists. Choose a different name.") from None
    try:
        with output_file, ZipFile(output_file, "w", compression=ZIP_DEFLATED) as result:
            for entry in archive.infolist():
                name = entry.filename
                if name in changes:
                    continue
                if name.endswith("/"):
                    result.writestr(name, b"")
                    continue
                with (archive.open(entry) as incoming,
                      result.open(name, "w", force_zip64=entry.file_size >= 2**30) as outgoing):
                    shutil.copyfileobj(incoming, outgoing)
            for name, data in changes.items():
                result.writestr(name, data)
    except BaseException:
        output.unlink(missing_ok=True)
        raise
    return output


# Only read AFC spool information from the printer configured at installation.
class LocalOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def printer_url(host):
    import ipaddress
    reason = 'Use a Moonraker URL such as http://printer.local:7125 or http://[::1]:7125.'
    if not isinstance(host, str) or not re.fullmatch(
            r'https?://(?:[\w.\-]+|\[[0-9a-fA-F:.]+\])(?::[0-9]{1,5})?/?', host):
        raise PaintError(reason)
    try:
        url = urllib.parse.urlsplit(host)
        if not url.hostname or url.port == 0:
            raise ValueError
        if url.netloc.startswith('['):
            ipaddress.IPv6Address(url.hostname)
    except ValueError as exc:
        raise PaintError(reason) from exc
    return host.rstrip('/')


def loaded_spools(host):
    host=printer_url(host)
    client=urllib.request.build_opener(urllib.request.ProxyHandler({}), LocalOnly())
    def get(route):
        with client.open(host+route,timeout=3) as res:
            return json.loads(res.read(512000))['result']
    names=[n for n in get('/printer/objects/list')['objects'] if n.startswith(('AFC_lane ','AFC_stepper '))]
    if not names:
        raise PaintError('No AFC lanes reported.')
    query='&'.join(urllib.parse.quote(n)+'=color,material,map,prep,load,tool_loaded,extruder' for n in names)
    lanes={}
    for lane in get('/printer/objects/query?'+query)['status'].values():
        if not (lane.get('load') or lane.get('tool_loaded') or lane.get('prep')): continue
        color=str(lane.get('color','')).upper()
        if not re.fullmatch('#[0-9A-F]{6}',color): continue
        tools=lane.get('map') or []
        if isinstance(tools,str):tools=[tools]
        for t in tools:
            if re.fullmatch(r'T[0-9]+',t):
                lanes[int(t[1:])+1]=(color,str(lane.get('material','')).upper())
    return lanes


def match_lanes(physical,lanes):
    # Prefer exact color+material, then the matching physical slot number.
    left={f['id']:f for f in physical}
    result=[]
    used=set()
    for exact in (True,False):
        for k,(color,mat) in sorted(lanes.items()):
            if k in used:continue
            choices=[f for f in left.values() if f['material'].upper()==mat and
                     (f['color'].upper()==color if exact else f['id']==k)]
            if choices:
                f=min(choices,key=lambda it:it['id']!=k)
                result.append(dict(f,color=color,tool=k-1))
                used.add(k)
                left.pop(f['id'])
    return sorted(result,key=lambda f:f['tool'])


def point(p,m):
    x,y,z=p
    return (x*m[0]+y*m[3]+z*m[6]+m[9],
            x*m[1]+y*m[4]+z*m[7]+m[10],
            x*m[2]+y*m[5]+z*m[8]+m[11])


def children(a,b,c):
    def mid(p,q):return tuple((x+y)*.5 for x,y in zip(p,q))
    d,e,f=mid(a,b),mid(b,c),mid(c,a)
    return ((a,d,f),(d,b,e),(e,c,f),(d,e,f))


def component_path(comp):
    rel=comp.get(PRODUCTION+'path')
    return posixpath.normpath(posixpath.join('3D',rel)).lstrip('/') if rel else MODEL


def component_refs(model,obj):
    root=model.find(f"{CORE}resources/{CORE}object[@id='{obj['model_id']}']")
    if root is None:raise PaintError('Missing object in the model resources.')
    comps=root.findall(f'{CORE}components/{CORE}component')
    settings=obj['settings'].findall('part')
    seen={}
    for comp in comps or [None]:
        path,key,local=MODEL,obj['model_id'],IDENTITY
        if comp is not None:
            path,key,local=component_path(comp),comp.get('objectid'),transform(comp)
        candidates=[p for p in settings if p.get('id')==key]
        index=seen.get(key,0)
        seen[key]=index+1
        setting=candidates[min(index,len(candidates)-1)] if candidates else None
        if setting is not None and setting.get('subtype','normal_part')!='normal_part':continue
        yield path,key,local,comp,setting


def scoped_key(key,oid,objects):
    if len(objects)<2:return key
    return hashlib.sha256(f'prism:{oid}:{key}'.encode()).hexdigest()


def save_mesh_edits(z,project,oid,edits,changes):
    """Assign a private resource to each edited use of a shared mesh in the output only."""
    if not edits:return
    import copy,uuid
    from collections import Counter,deque
    _,model,_,objects=project
    obj=next(o for o in objects if o['id']==oid)
    components=list(model.iter(CORE+'component'))
    usage=Counter((component_path(c),c.get('objectid')) for c in components)
    usage.update((MODEL,b.get('objectid')) for b in model.findall(f'{CORE}build/{CORE}item'))
    pending={path:deque(rows) for path,rows in edits.items()}
    patches={}
    replacements={}
    settings=None
    refs=list(component_refs(model,obj))
    remaining=Counter((path,key) for path,key,*_ in refs)
    retained=set()
    source={}
    used=[int(k) for _,k in usage]
    used.extend(int(e.get('id')) for e in model.find(CORE+'resources') if e.get('id'))
    last=max(used,default=0)
    for path,key,_,comp,part in refs:
        start,end,data=pending[path].popleft()
        remaining[path,key]-=1
        if usage[path,key]==1:
            patches.setdefault(path,[]).append((start,end,data))
            continue
        if comp is None:raise PaintError('A build item is also used as a part. Separate that instance in Prepare.')
        if path not in source:
            source[path]=z.read(path)
            last=max(last,max((int(v) for v in re.findall(rb'<object\b[^>]*?\sid\s*=\s*["\x27](\d+)',source[path])),default=0))
        raw=source[path]
        if memoryview(raw)[start:end]==data:
            retained.add((path,key))
            continue
        usage[path,key]-=1
        if settings is None:
            settings=ET.fromstring(z.read(MODEL_SETTINGS))
            target=settings.find(f"object[@id='{obj['model_id']}']")
            original=list(obj['settings'])
            by_index=list(target)
            for node in settings.iter():
                if node.tag in ('object','part') and node.get('id','').isdigit():last=max(last,int(node.get('id')))
        last+=1
        new=str(last)
        replacements[comp]=new
        head,sep,tail=data.partition(b'>')
        head,n=re.subn(rb'(\sid\s*=\s*["\x27])\d+',lambda m:m[1]+new.encode(),head,count=1)
        if n!=1 or not sep:raise PaintError('Cannot isolate the selected mesh.')
        head=re.sub(rb'(\s[\w.-]+:UUID\s*=\s*["\x27])[^"\x27]+',lambda m:m[1]+str(uuid.uuid4()).encode(),head)
        at=raw.rfind(b'</resources>')
        if at<end:raise PaintError('Missing resource table in the model.')
        patches.setdefault(path,[]).append((at,at,head+sep+tail))
        if part is not None:
            old=by_index[original.index(part)]
            if sum(p.get('id')==key for p in original if p.tag=='part')==1 and (remaining[path,key] or (path,key) in retained):
                old=copy.deepcopy(old)
                target.append(old)
            old.set('id',new)
    if any(pending.values()):raise PaintError('Mesh layout changed. Refresh first.')
    if replacements:
        raw=source.get(MODEL) or z.read(MODEL)
        tags=list(re.finditer(rb'<component\s[^>]*>',raw))
        if len(tags)!=len(components):raise PaintError('Cannot match the assembly references.')
        for comp,tag in zip(components,tags):
            if comp not in replacements:continue
            data,n=re.subn(rb'(\sobjectid\s*=\s*["\x27])\d+',lambda m:m[1]+replacements[comp].encode(),tag[0],count=1)
            if n!=1:raise PaintError('Cannot redirect the selected part.')
            patches.setdefault(MODEL,[]).append((tag.start(),tag.end(),data))
        changes[MODEL_SETTINGS]=ET.tostring(settings,encoding='utf-8',xml_declaration=True)
    for path,rows in patches.items():
        view=memoryview(source.pop(path,None) or z.read(path))
        pos=0
        pieces=[]
        for start,end,data in sorted(rows,key=lambda r:r[0]):
            if start<pos:raise PaintError('Overlapping mesh edits. Refresh first.')
            pieces.extend((view[pos:start],data))
            pos=end
        pieces.append(view[pos:])
        changes[path]=b''.join(pieces)



def parts(z,project,oid,stream=False,budget=None):
    cfg,model,fs,objects=project
    obj=next((o for o in objects if o['id']==oid),None)
    if obj is None:raise PaintError('Select an available model and refresh.')
    items=[i for i in obj["items"] if i.get('printable','1')=='1']
    if len(items)!=1 or len(obj['items'])!=1:
        raise PaintError("Make this instance independent in Prepare before painting.")
    build=transform(items[0])
    refs=[row[:3] for row in component_refs(model,obj)]
    for path,key,local in refs:
        if budget and z.getinfo(path).file_size*4>budget:
            raise PaintError('Insufficient free memory for this mesh. Close other applications and refresh.')
        raw=z.read(path)
        for match in re.finditer(rb'<object\s[^>]*?(?<!\S)id\s*=\s*["\x27](\d+)["\x27][^>]*>.*?</object\s*>',raw,re.S):
            if match[1].decode()!=key:continue
            data=match[0]
            simple=re.compile(rb'<vertex\s+x="([^"]+)"\s+y="([^"]+)"\s+z="([^"]+)"\s*/?>')
            def vertices():
                for v in re.finditer(rb'<vertex\s+[^>]*>',data):
                    xyz=simple.fullmatch(v[0])
                    if xyz:
                        coord=(float(xyz[1]),float(xyz[2]),float(xyz[3]))
                    else:
                        attr=dict(re.findall(rb'\s([xyz])\s*=\s*["\x27]([^"\x27]+)["\x27]',v[0]))
                        if len(attr)!=3:raise PaintError('Missing vertex coordinates.')
                        coord=(float(attr[b'x']),float(attr[b'y']),float(attr[b'z']))
                    if not all(map(math.isfinite,coord)):raise PaintError('Invalid vertex coordinates.')
                    if local!=IDENTITY:coord=point(coord,local)
                    yield coord if build==IDENTITY else point(coord,build)
            if budget:
                estimated=(data.count(b'<triangle')-data.count(b'<triangles'))*375+data.count(b'<vertex')*180
                budget-=estimated
                if budget<0:raise PaintError('Not enough free memory for this mesh. Close applications and refresh.')
            verts=[]
            for i,v in enumerate(vertices()):
                verts.append(v)
                if stream and i and not i%60000:yield {'progress':f'Reading vertices · {i:,}'}
            if not verts:raise PaintError("Open a mesh model with no nested assemblies.")
            yield path,match.start(),match.end(),data,verts
            break
        else:raise PaintError('Could not find mesh in the exported 3MF.')


TRI=re.compile(rb'<triangle\s+[^>]*>')
IDX=re.compile(rb'\sv([123])\s*=\s*["\x27](\d+)["\x27]')
PAINT=re.compile(rb'\s+paint_color\s*=\s*["\x27]([^"\x27]*)["\x27]')
def triangle_indices(tag, vs):
    ids = sorted(IDX.findall(tag))
    if len(ids)!=3 or ids[0][0]!=b'1' or ids[1][0]!=b'2' or ids[2][0]!=b'3':
        raise PaintError('A triangle needs exactly one v1, v2 and v3.')
    indices = tuple(int(k) for _,k in ids)
    if max(indices) >= len(vs):
        raise PaintError('A triangle references a missing vertex.')
    return indices


def vertices_of(tag,vs):
    return tuple(vs[i] for i in triangle_indices(tag,vs))


def subdivisions(abc,step,depth=0):
    a,b,c=abc
    if depth>=7 or max(math.dist(a,b),math.dist(b,c),math.dist(c,a))<=step:
        yield abc
    else:
        for child in children(*abc):yield from subdivisions(child,step,depth+1)


def bounds(mesh):
    vs=[p for _,_,_,_,verts in mesh for p in verts]
    if not vs:raise PaintError("No printable mesh in this object.")
    lo=[min(v[i] for v in vs) for i in range(3)]
    hi=[max(v[i] for v in vs) for i in range(3)]
    size=max(b-a for a,b in zip(lo,hi))
    if size<=0:raise PaintError('Object is empty.')
    return size


def preview(mesh):
    size=bounds(mesh)
    step=max(size/85,.35)
    limit=max(1000000,sum(data.count(b'<triangle') for _,_,_,data,_ in mesh))
    for attempt in range(9):
        buf=array.array('f')
        topology=array.array('I')
        offset=0
        for _,_,_,data,vs in mesh:
            for tag in TRI.finditer(data):
                before=len(buf)
                indices=triangle_indices(tag[0],vs)
                for abc in subdivisions(tuple(vs[i] for i in indices),step):
                    for p in abc:buf.extend(p)
                topology.extend(offset+i for i in indices)
                topology.append((len(buf)-before)//9)
                if len(buf)>9*limit:break
            offset+=len(vs)
            if len(buf)>9*limit:break
        if len(buf)<=9*limit:break
        step*=1.7
        if attempt==7:step=float('inf')
    if not buf:raise PaintError('No triangles found.')
    return base64.b64encode(buf.tobytes()).decode(),step,len(buf)//9,base64.b64encode(topology.tobytes()).decode()


def code(slot):
    if slot<3:return '048'[slot]
    return f'{slot-3:X}C' if slot<=17 else f'{slot-18:X}FC'


def ramp(config,allowed,regions):
    known=fixed_mix_slots(config)
    mixes=[]
    plans=[]
    total=len(config['filament_colour'])
    materials=set()
    for region in regions:
        ids=region['ids']
        if not 2<=len(ids)<=4 or len(set(ids))!=len(ids) or any(k not in allowed for k in ids):
            raise PaintError('Choose 2–4 different loaded spools for each blend.')
        materials.update(allowed[i]['material'] for i in ids)
        if len(materials)!=1 or not all(materials):raise PaintError('Use one material type across all regions.')
        if region['loop']:ids=ids+[ids[0]]
        n=region['steps']
        if not (region.get('texture') and n==1) and n not in (2,3,4,5,6,8,10):raise PaintError('Invalid steps.')
        colors=[code(ids[0])]
        for a,b in zip(ids,ids[1:]):
            for i in range(1,n):
                w=round(100*i/n)
                recipe=tuple(sorted(((a,100-w),(b,w))))
                if recipe not in known:
                    mixes.append((recipe,False))
                    known[recipe]=total+len(mixes)
                colors.append(code(known[recipe]))
            colors.append(code(b))
        axis=region['axis']
        if len(axis)!=3 or not all(math.isfinite(v) for v in axis) or abs(math.hypot(*axis)-1)>.001:
            raise PaintError('Invalid direction.')
        low,high=region['extent']
        if not math.isfinite(high-low) or high-low<.00001:raise PaintError('Change direction or paint a larger area.')
        plans.append((axis,low,high,colors))
    if total+len(mixes)>32:raise PaintError(f'Need {len(mixes)} new mixes but only {32-total} fit. Reduce steps or remove unused colors.')
    needs_blends = any(r['steps'] > 1 for r in regions)
    if needs_blends and any(enabled(v) for v in config.get('filament_mixed_gradient',[])):
        raise PaintError('Use a copy without native gradient filaments. Whole-layer mixing would disable those gradients.')
    if needs_blends:append_mixed_filaments(config,mixes,split=False)
    for k in {k for r in regions for k in r['ids']}:
        config['filament_colour'][k-1]=allowed[k]['color']
    for recipe,slot in fixed_mix_slots(config).items():
        if all(k in allowed for k,_ in recipe):
            config['filament_colour'][slot-1]=mix_color(config['filament_colour'],recipe)
    return plans


def combine(nodes):
    if all(n==nodes[0] for n in nodes) and not nodes[0].endswith('3'):return nodes[0]
    return ''.join(nodes)+'3'


def stripe(abc,plan):
    (x,y,z),lo,hi,colors=plan
    scale=(len(colors)-1)/(hi-lo)
    def band(t):return max(0,min(len(colors)-1,int(t+.5)))
    def paint(a,b,c,depth):
        if band(min(a,b,c))==band(max(a,b,c)) or depth>=5 or (max(a,b,c)-min(a,b,c))<min(.12,scale*.23):
            return colors[band((a+b+c)/3)]
        d,e,f=(a+b)*.5,(b+c)*.5,(a+c)*.5
        return combine([paint(a,d,f,depth+1),paint(d,b,e,depth+1),paint(e,c,f,depth+1),paint(d,e,f,depth+1)])
    return paint(*[(p[0]*x+p[1]*y+p[2]*z-lo)*scale for p in abc],0)


def paint_mesh(mesh,step,count,regions,mask,plans,fade):
    if len(mask)!=count or any(v>len(plans) for v in mask) or not any(mask):
        raise PaintError('Select an area with the brush first.')
    cursor=0
    changes={}
    for path,start,end,data,vs in mesh:
        def rewrite(tag):
            nonlocal cursor
            tag=tag[0]
            old=PAINT.search(tag)
            def walk(abc,depth=0):
                nonlocal cursor
                a,b,c=abc
                if depth>=7 or max(math.dist(a,b),math.dist(b,c),math.dist(c,a))<=step:
                    label=mask[cursor]
                    cursor+=1
                    if label and regions[label-1].get('texture'):
                        colors=plans[label-1][3]
                        slot=fade[cursor-1]
                        if not 1<=slot<=len(colors):raise PaintError('Invalid texture slot. Refresh the preview.')
                        return colors[slot-1]
                    if label and fade[cursor-1]:
                        colors=plans[label-1][3]
                        return colors[round((fade[cursor-1]-1)*(len(colors)-1)/254)]
                    return stripe(abc,plans[label-1]) if label else None
                values=[walk(child,depth+1) for child in children(*abc)]
                if not any(values):return None
                if any(v is None for v in values) and old and old[1][-1:] not in (b'0',b'4',b'8',b'C'):
                    raise PaintError('A brush edge crosses detailed previous paint. Clear old paint on a copy or cover that face fully.')
                return combine([v or (old[1].decode() if old and old[1] else '0') for v in values])
            result=walk(vertices_of(tag,vs))
            if result is None:return tag
            clean=PAINT.sub(b'',tag)
            split=clean.rfind(b'/>') if clean.endswith(b'/>') else len(clean)-1
            return clean[:split]+b' paint_color="'+result.encode()+b'"'+clean[split:]
        painted=rewrite_faces(data,rewrite)
        changes.setdefault(path,[]).append((start,end,painted))
    if cursor!=count:raise PaintError('Refresh the mesh.')
    return changes


PAGE = r'''<!doctype html><html lang="en"><meta charset="UTF-8"><style>
*{box-sizing:border-box}body{margin:0;background:#191b20;color:#f4f6fa;font:13px "Segoe UI",sans-serif;--edge:#3c4049;--mint:#6ce0cb}main{max-width:1550px;margin:auto;padding:18px}header,.row{display:flex;align-items:center;gap:8px}header{margin-bottom:14px}h1{font-size:20px;letter-spacing:-.5px;margin:0 12px 0 0}header:before{content:'';width:26px;height:25px;background:linear-gradient(115deg,#55d9de 20%,#e8f277 40%,#fc9b83 60%,#bf7ff0 80%);clip-path:polygon(50% 0,100% 100%,0 100%)}button,select{font:inherit;color:inherit;background:#30343c;border:1px solid var(--edge);border-radius:7px;padding:8px;cursor:pointer;min-width:0}button:hover{border-color:var(--mint)}button:disabled{opacity:.45;cursor:default}.on{background:#184742;color:#9dfff0;border-color:#4ca99b}input{accent-color:var(--mint);min-width:0}.grow,header select{flex:1}.layout{display:grid;grid-template-columns:minmax(280px,1fr) 330px;gap:14px}.viewer,aside{border:1px solid var(--edge);border-radius:13px;overflow:hidden;background:#23262c}.viewer{position:sticky;top:10px;height:calc(100vh - 125px);min-height:400px;max-height:900px;display:flex;flex-direction:column}.tools{padding:10px;flex-wrap:wrap}.tools button{flex:1}.scene{position:relative;flex:1;overflow:hidden;background:radial-gradient(ellipse at 50% 45%,#373c49,#1c1e24)}canvas{display:block;width:100%;height:100%;position:absolute;touch-action:none;cursor:grab}#ring{display:none;border:1px solid white;box-shadow:0 0 0 1px #1118;border-radius:100%;pointer-events:none;position:absolute;transform:translate(-50%,-50%)}#tip{padding:10px 13px;color:#c3c8d1;min-height:44px}aside{padding:15px}section+section{margin-top:13px;border-top:1px solid var(--edge);padding-top:12px}h3{font-size:12px;margin:0 0 8px;color:#c9cfd8;letter-spacing:.45px}small,.muted{color:#acb5c4;line-height:1.45}#swatches{display:grid;grid-template-columns:1fr 1fr;gap:6px;margin:9px 0}.chip{display:flex;gap:7px;align-items:center;text-align:left;font-size:12px}.dot{width:24px;height:24px;flex:none;border-radius:50%;display:grid;place-items:center;border:1px solid #fff4;font-weight:700;color:white;text-shadow:0 1px 4px #000,0 0 3px black}.chip small{font-size:10px}#ramp{height:30px;border-radius:6px;margin:9px 0;background:#363943}.wide{width:100%}#apply{background:#72e2cd;color:#142b2b;font-weight:700;padding:11px;margin-top:12px}#status{margin:10px 0;color:var(--mint);overflow-wrap:anywhere}#status.err{color:#ffb09d}label{display:flex;align-items:center;gap:5px}#angle{width:125px}#radius{width:94px}#stat{position:absolute;bottom:12px;left:14px;color:#ddd;pointer-events:none}#undo{margin-left:auto}#busy{color:#ffd489}#msg{padding:7px 0;font-size:12px}#hint{margin-top:7px}#height{white-space:nowrap}#active{max-width:150px}@media(max-width:860px){main{padding:8px}.layout{gap:7px;grid-template-columns:minmax(245px,1fr) 277px}aside{padding:10px}button,select{padding:6px}.tools{gap:4px}#height{display:none}}@media(max-width:560px){.layout{display:block}.viewer{position:relative;height:420px;top:0}aside{margin-top:10px}}
#tip{padding:7px 12px 2px;min-height:0;font-size:12px;line-height:1.4}
.viewer .navHelp{font-size:12px;line-height:1.55;color:#b8c3ce;padding:3px 12px 9px}
#view:focus{outline:none}#view:focus-visible{outline:2px solid var(--mint);outline-offset:-2px}
.viewer .scene{min-height:110px}
@media(max-width:860px){.viewer .navHelp{font-size:11px;padding:3px 8px 6px}.viewer{min-height:540px}}
</style><main>
<header><h1>Prism Paint</h1><select id="object" aria-label="Model"></select><small id="height"></small><button id="refresh">Refresh</button></header>
<div id="busy" role="status"></div><div id="loading" hidden style="margin:8px 0"><progress id="progress" max="100" style="width:min(65%,460px);accent-color:#6ce0cb"></progress> <button id="cancelLoad">Cancel loading</button></div><div id="status" role="status"></div>
<div class="layout"><div class="viewer">
<div class="row tools" id="tools"><button data-t="orbit" class="on">Orbit</button><button data-t="brush">Brush</button><button data-t="fade">✦ Fade</button><button data-t="bucket">Bucket</button><button data-t="groups" style="white-space:nowrap">Face Groups</button><button data-t="erase">Erase</button><button id="undo">Undo</button></div>
<div id="groupPanel" style="display:none;padding:0 12px 10px">
 <div class="row" style="flex-wrap:wrap"><button id="groupReload">Reload groups</button><button id="groupBrowse">Import groups…</button>
 <input type="file" id="groupFile" accept=".3mf,.groups,.draft" hidden>
 <label><input type="checkbox" id="groupGuides" checked>Show groups</label><label><input type="checkbox" id="groupClear">Erase from region</label></div>
 <small id="groupInfo" style="display:block;margin-top:6px"></small></div>
<div id="bucketPanel"  style="display:none;padding:0 11px 9px">
<div class="row"><select class="grow" id="scope" aria-label="Bucket boundary">
<option value="surface">Surface · angle from click</option><option value="smooth">Smooth · follow curves</option>
<option value="part">Connected shell</option><option value="region">Painted region</option></select>
<label><input type="checkbox" id="radial" checked>Radial fade</label></div>
<label id="limitRow">Tolerance <input id="limit" class="grow" type="range" min="1" max="150" value="45"><span id="limitText"></span></label></div>
<div class="scene" id="scene"><canvas id="view"></canvas><div id="ring"></div><span id="stat"></span></div>
<div class="row tools"><button id="reset">Front</button><button id="iso">3D</button><label>Size <input type="range" id="radius" min="4" max="96" value="28"></label><span id="px"></span></div><div id="tip"></div><div class="navHelp">Shift + drag to rotate · Right-drag to pan · Scroll to zoom<br>F Front &nbsp; · &nbsp; Home 3D &nbsp; · &nbsp; Esc Exit tool &nbsp; · &nbsp; <span id="keyUndo"></span> Undo &nbsp; · &nbsp; <span id="keySave"></span> Save</div></div>
<aside>
<section><div class="row"><h3 class="grow">01 &nbsp; REGION</h3><button id="add">＋ Region</button></div>
<div class="row"><select class="grow" id="active" aria-label="Active region"></select><button id="fill">Fill model</button><button id="clear">Clear</button></div>
<style>
#textureControls[hidden],#gradientControls[hidden],#stepRow[hidden],aside label[hidden],#bucketPanel label[hidden]{display:none!important}
#pattern{margin-top:10px;flex:1;min-width:0}
#textureControls label{font-size:12px}
#textureControls .adjust{display:grid;grid-template-columns:56px 1fr 54px;gap:6px;align-items:center;margin:6px 0}
#textureControls input[type=range]{width:100%;margin:0}
#textureControls output{text-align:right;color:var(--mint);font-variant-numeric:tabular-nums}
#sample{position:static;width:100%;height:56px;border-radius:7px;cursor:default;touch-action:auto}
#shuffle{font-size:12px;padding:5px 8px}
#hint{font-size:12px;color:#b8c3ce;line-height:1.45}
#textureControls .row{flex-wrap:wrap}
</style>
<label style="gap:12px"><b style="padding-top:9px">Pattern</b><select id="pattern"><option value="">Gradient</option></select></label>
<div id="hint"><small>Start with a brush or fill the whole model. Add a region for a different blend.</small></div></section>
<section><h3>02 &nbsp; COLOR ORDER</h3><div class="row"><button id="project">Project</button><button class="grow" id="live">Read printer</button></div>
<div id="msg"></div><div id="swatches"></div>
<div class="row"><button id="all">All colors</button><button id="reverse">Reverse</button><label><input id="loop" type="checkbox">Loop</label></div>
<div id="ramp"></div><small id="legend">Click a color to remove it, then click again to append.</small></section>
<section><h3 id="effectTitle">03 &nbsp; GRADIENT</h3><div id="textureControls" hidden>
<canvas id="sample" width="240" height="50" aria-label="Pattern sample"></canvas>
<label class="adjust">Size<input id="scaleMM" type="range" min="2" max="80" step="1"><output id="scaleMMVal"></output></label>
<label class="adjust">Density<input id="density" type="range" min="0" max="100"><output id="densityVal"></output></label>
<label class="adjust">Strength<input id="strength" type="range" min="0" max="100"><output id="strengthVal"></output></label>
<label class="adjust">Rotate<input id="rotation" type="range" min="-180" max="180"><output id="rotationVal"></output></label>
<label class="adjust">Seed<input id="seed" type="range" min="0" max="999"><output id="seedVal"></output></label>
<div class="row"><button id="shuffle">Shuffle</button><label><input type="checkbox" id="blend">Mix shades</label><label><input type="checkbox" id="economy">Economy</label></div>
</div>
<div id="gradientControls">
<select class="wide" id="direction"><option value="custom">Diagonal · custom angle</option><option value="x">Left → Right · X</option><option value="z">Bottom → Top · Z</option><option value="y">Front → Back · Y</option><option value="xy">Across the bed · XY angle</option></select>
<div id="angles" class="row"><input id="angle" type="range" min="-180" max="180" value="-25" class="grow"><span id="deg"></span></div>
</div><div id="stepRow" class="row" style="margin-top:8px"><span>Steps per pair</span><select class="grow" id="steps"><option>2</option><option>3</option><option selected>4</option><option>5</option><option>6</option><option>8</option><option>10</option></select></div>
<div id="notes" class="muted" style="margin-top:8px"></div></section>
<button id="apply" class="wide" disabled>Save painted 3MF as…</button>
<div class="muted" style="margin-top:9px">Approximate colors. When enabled, mixed shades alternate full layers throughout the project. Save your plate before opening the copy.</div>
</aside></div></main><style>
#saveAs{background:#20232b;color:#eff3fa;border:1px solid #48505f;border-radius:14px;padding:18px;width:min(530px,95vw);max-height:94vh;overflow:auto;color-scheme:dark}
#saveAs::backdrop{background:#070910ac}
#saveAs h2{font-size:18px;margin:0 0 14px}
#saveAs nav{display:flex;gap:6px;flex-wrap:wrap;margin:8px 0}
#saveAs label{display:block;font-weight:600;margin-top:12px}
#saveAs input{display:block;background:#14161c;border:1px solid #535968;color:inherit;padding:9px;border-radius:6px;width:100%;margin-top:5px;font:inherit}
#saveAs button{font-size:13px;padding:7px 10px}
#saveAs #directories{max-height:26vh;overflow:auto;border-radius:6px;background:#17191f}
#directories button{display:block;background:transparent;border:none;text-align:left;width:100%;overflow-wrap:anywhere}
#directories button:hover,#directories button:focus{background:#30474c}
#saveAs #confirmSave{background:#72e2cd;color:#142b2b;font-weight:bold}
#saveNote{overflow-wrap:anywhere;color:#ffcf96;display:block;margin:8px 0}
</style>
<dialog id="saveAs" aria-labelledby="saveTitle">
<h2 id="saveTitle">Save 3MF copy as…</h2>
<nav><button id="projectFolder">Project folder</button><button id="homeFolder">Home</button><button id="storageFolder">Plugin folder</button></nav>
<label>Folder<input id="saveFolder" autocomplete="off" spellcheck="false"></label>
<nav><button id="browseFolder">Browse folder</button><button id="upFolder" disabled>↑ Parent</button></nav>
<div id="directories"></div>
<label>File name<input id="saveName" autocomplete="off" spellcheck="false"></label>
<small id="saveNote" role="status"></small>
<nav style="justify-content:flex-end"><button id="cancelSave">Cancel</button><button id="confirmSave">Save 3MF</button></nav>
</dialog>
<script>
'use strict';
const $=id=>document.getElementById(id),cv=$('view'),ctx=cv.getContext('2d'),tau=Math.PI/180;
let project,spools=[],live=false,regions=[],active=0,tool='orbit',verts,mask,fade,undo=[],n=0,W,H,depth,hit,shade,pixels,centers,proj,origin,size;
let yaw=-.32,pitch=.22,zoom=1,pointer=null,busy=false,frame=0,stroke,source='',dirty=false;
const tips={groups:'Click a group to apply the gradient. Guide colors stay out of the export.',bucket:'Click a surface to fill it. Radial fade starts at the click point.',orbit:'Drag to rotate. Choose a painting tool or fill the model.',brush:'Drag to paint in the selected gradient direction.',fade:'Drag a continuous stroke to blend colors along its path.',erase:'Drag to remove paint from the active region.'};
function status(text='',err=false){$('status').textContent=text;$('status').className=err?'err':''}
function edgeIndex(ids,stride,count,adj){
 // Chained buckets store edge indices only. Always compare both endpoints.
 const heads=new Int32Array(2*count+1),next=new Int32Array(3*count);
 return function link(f,k){
  const e=3*f+k,i=f*stride,u=ids[i+k],v=ids[i+(k+1)%3];
  const h=((Math.imul(Math.min(u,v),73856093)^Math.imul(Math.max(u,v),19349663))>>>0)%heads.length;
  for(let ptr=heads[h];ptr;ptr=next[ptr-1]){
   const a=ptr-1,b=Math.floor(a/3),j=stride*b,r=ids[j+a%3],s=ids[j+(a+1)%3];
   if((u===r&&v===s)||(u===s&&v===r)){
    if(adj[a]===-1){adj[a]=f;adj[e]=b}
    else if(adj[a]>=0){
      const t=adj[a]*3;
      for(let p=t;p<t+3;p++)if(adj[p]===b)adj[p]=-1;
      adj[a]=-2
    }
    return
   }
  }
  next[e]=heads[h];heads[h]=e+1
 }
}
let batch=null,stopped=false,building=false;
function memoryHint(){
 const mem=performance.memory;
 return mem?Math.max(1,mem.jsHeapSizeLimit-mem.usedJSHeapSize):Math.min(4096,(navigator.deviceMemory||4)*512)*1048576
}
function showProgress(text,percent){
 $('busy').textContent=text;
 $('loading').hidden=false;
 if(percent==null)$('progress').removeAttribute('value');else $('progress').value=percent
}
$('cancelLoad').onclick=()=>{
 stopped=true;
 $('busy').textContent='Cancelling…';
};
function resetLarge(){
 texMesh=texOwner=texIndex=texSignature=null;batch=null;n=0;graph=verts=centers=proj=mask=hit=shade=depth=pixels=null;
 topology=fade=groupFaces=null;undo=[];regions=[];
 ctx.clearRect(0,0,cv.width,cv.height);
 $('stat').textContent='';
}
function stopLoad(reason){
 resetLarge();building=false;stopped=false;$('loading').hidden=true;
 busy=false;$('refresh').disabled=$('object').disabled=false;
 $('busy').textContent='';document.querySelector('.layout').inert=true;
 status(reason||'Loading cancelled. Refresh to reload.',true)
}
function consume(m){
 if(stopped){
  if(m.progress){orca.postMessage({action:'cancel'});return}
  return stopLoad()
 }
 if(m.progress){
  if(m.xyz){
   if(!batch)batch={count:m.total,verts:new Float32Array(m.total*9),links:new Uint32Array(m.total*4),prior:null,done:0};
   const v=unpack(m.xyz,Float32Array),l=unpack(m.links,Uint32Array);
   if(batch.done+v.length/9!==m.done||l.length/4!==v.length/9)throw Error('Mesh packet out of order.');
   batch.verts.set(v,batch.done*9);batch.links.set(l,batch.done*4);
   if(m.painted)batch.prior.set(unpack(m.painted,Uint8Array),batch.done);
   batch.done=m.done
  }
  showProgress(m.progress,m.total?65*m.done/m.total:null);
  setTimeout(()=>orca.postMessage({action:stopped?'cancel':'next'}),0);
  return
 }
 if(!batch||batch.done!==m.count)throw Error('Incomplete mesh. Refresh to reload.');
 building=true;const data=batch;batch=null;
 const iter=prepareLarge(data,m);
 function advance(){
  try{
   if(stopped){iter.return();stopLoad();return}
   const until=performance.now()+24;
   do{
    const part=iter.next();
    if(part.done){
     building=false;$('loading').hidden=true;
     receive({...m,streamed:false,mesh:true,prepared:true});return
    }
    showProgress(part.value[0],part.value[1])
   }while(performance.now()<until);
   setTimeout(advance,0)
  }catch(e){stopLoad(e.message)}
 }
 advance()
}
function* prepareLarge(data,m){
 const count=data.count,v=data.verts;
 let lo=[Infinity,Infinity,Infinity],hi=lo.map(x=>-x);
 const mid=new Float32Array(count*3);
 for(let i=0;i<count;i++){
  for(let j=0;j<3;j++){
   const p=i*9+j,x=v[p],y=v[p+3],z=v[p+6];
   lo[j]=Math.min(lo[j],x,y,z);hi[j]=Math.max(hi[j],x,y,z);
   mid[i*3+j]=(x+y+z)/3
  }
  if(i%100000===0)yield ['Measuring surface…',65+5*i/count]
 }
 origin=lo.map((x,i)=>(x+hi[i])/2);size=Math.max(.0001,...hi.map((x,i)=>x-lo[i]));
 centers=mid;verts=v;proj=new Float32Array(v.length);
 topology=data.links;
 graph=yield* buildSteps();
 yield ['Preparing full resolution…',98];
 n=count
}
let lightFrame=0,restoreTimer=0;
function previewMotion(){
 if(n<=500000)return render();
 if(lightFrame)return;
 lightFrame=requestAnimationFrame(()=>{
  lightFrame=0;if(!n||busy)return;
  const a=Math.cos(yaw),b=Math.sin(yaw),c=Math.cos(pitch),d=Math.sin(pitch),k=.76*zoom*Math.min(W,H)/size;
  const px=pixels.data;px.fill(0);depth.fill(-Infinity);
  const stride=Math.max(1,Math.floor(n/240000));
  for(let t=0;t<n;t+=stride){
   const i=t*3,x=centers[i]-origin[0],y=centers[i+1]-origin[1],z=centers[i+2]-origin[2],v=b*x+a*y;
   const u=Math.floor(W/2+panX+k*(a*x-b*y)),j=Math.floor(H/2+panY-k*(c*z+d*v)),h=d*z-c*v;
   if(u<0||j<0||u>=W-1||j>=H-1)continue;
   const idx=j*W+u;if(h<=depth[idx])continue;depth[idx]=h;
   const l=Math.max(60,Math.min(230,150+155*h/size));
   for(let q=idx;q<=idx+W;q+=W)for(let r=q*4;r<=q*4+4;r+=4){
    px[r]=l*.86;px[r+1]=l;px[r+2]=l*1.06;px[r+3]=255
   }
  }
  ctx.putImageData(pixels,0,0)
 })
}
function finishMotion(){
 clearTimeout(restoreTimer);restoreTimer=0;
 if(lightFrame)cancelAnimationFrame(lightFrame);lightFrame=0;
 if(n>500000&&!busy)render()
}

function send(action,extra={}){
 if(action==='mesh'&&!busy){
  stopped=false;resetLarge();showProgress('Reading model…');extra={stream:true,heap:memoryHint()}
 }
 if(busy)return;busy=true;status();document.querySelector('.layout').inert=true;$('object').disabled=true;$('refresh').disabled=true;$('busy').textContent=({mesh:'Preparing the 3D surface…',list:'Reading the current plate…',lanes:'Reading loaded spools…',groups:'Reading Prism Groups…',importGroups:'Checking group data…',apply:'Writing paint into a new 3MF…'})[action];
 $('apply').disabled=true;orca.postMessage({action,object:Number($('object').value),...extra})
}
function encode(arr){if(arr.toBase64)return arr.toBase64();let s='';for(let i=0;i<arr.length;i+=24576)s+=String.fromCharCode(...arr.subarray(i,i+24576));return btoa(s)}
function unpack(str,Type){
 if(Uint8Array.fromBase64)return new Type(Uint8Array.fromBase64(str).buffer);
 let bin=atob(str),bytes=new Uint8Array(bin.length);
 for(let i=0;i<bin.length;i++)bytes[i]=bin.charCodeAt(i);
 return new Type(bytes.buffer)
}
let topology,graph;
function buildGraph(){const it=buildSteps();let a;do{a=it.next()}while(!a.done);return a.value}
function* buildSteps(){
 const count=topology.length/4,first=new Uint32Array(count+1),adj=new Int32Array(3*count).fill(-1),normal=new Float32Array(3*count),link=edgeIndex(topology,4,count,adj);
 for(let f=0;f<count;f++){
   if(f%75000===0)yield ['Connecting faces…',70+27*f/count];
   const t=4*f,j=first[f]*9;
   first[f+1]=first[f]+topology[t+3];
   const x=verts[j+3]-verts[j],y=verts[j+4]-verts[j+1],z=verts[j+5]-verts[j+2],
         a=verts[j+6]-verts[j],b=verts[j+7]-verts[j+1],c=verts[j+8]-verts[j+2],
         nx=y*c-z*b,ny=z*a-x*c,nz=x*b-y*a,len=Math.hypot(nx,ny,nz)||1;
   normal[3*f]=nx/len;normal[3*f+1]=ny/len;normal[3*f+2]=nz/len;
   for(let k=0;k<3;k++)link(f,k)
 }
 return {first,adj,normal,count}
}
let groupFaces=null,groupLocks=new Set(),groupSource='',groupTotal=0;
const guideColors=[[102,193,188],[234,168,120],[165,155,242],[225,128,151],[130,184,227],[193,215,144],[213,167,217]];
function setGroups(m){
 groupFaces=null;groupLocks=new Set(m.groupLocks||[]);groupSource=m.groupSource||'';groupTotal=0;
 if(m.groupData){
  const native=unpack(m.groupData,Uint32Array);
  if(native.length*4!==topology.length)throw Error('Groups do not match the original triangles.');
  const mapped=new Uint32Array(n);let start=0;
  for(let f=0;f<native.length;f++){
   const end=start+topology[4*f+3];mapped.fill(native[f],start,end);start=end
  }
  if(start!==n)throw Error('Invalid preview mapping.');
  groupFaces=mapped;groupTotal=new Set(native).size
 }
 $('groupInfo').textContent=groupFaces?groupSource+' · '+groupTotal.toLocaleString()+(groupTotal===1?' group · ':' groups · ')+groupLocks.size+' locked':'No matching groups. Save groups in Prism Groups 0.4.1+, then reload or import its 3MF.';
 $('groupGuides').checked=true;
 $('groupClear').checked=false;
 $('groupPanel').style.display=tool==='groups'?'block':'none'
}
function paintGroup(x,y){
 if(!groupFaces)return status('Use Reload groups or import a Prism Groups 3MF first.',true);
 const t=hit[Math.floor(y)*W+Math.floor(x)];
 if(t==null||t<0)return status('Click a group on the model.',true);
 const id=groupFaces[t],erase=$('groupClear').checked;
 if(groupLocks.has(id))return status('Group '+id+' is locked. Unlock it in Prism Groups, save and reload.',true);
 let changed=0;
 for(let i=0;i<n;i++)if(groupFaces[i]===id&&(!erase||mask[i]===active+1)){
  if(!changed)save();
  mask[i]=erase?0:active+1;fade[i]=0;changed++
 }
 status('Group '+id+(erase?' removed from region ':' → region ')+(active+1));
 draw()
}
$('groupGuides').onchange=draw;
$('groupReload').onclick=()=>send('groups');
$('groupBrowse').onclick=()=>$('groupFile').click();
$('groupFile').onchange=async e=>{
 const f=e.target.files[0];e.target.value='';if(!f)return;
 if(f.size>64*1024*1024)return status('For files over 64 MB open the 3MF as a project or import the .groups file.',true);
 const model=verts;
 try{
  const data=encode(new Uint8Array(await f.arrayBuffer()));
  if(model===verts&&!busy)send('importGroups',{filename:f.name,data})
 }catch(err){status('Could not read the selected file.',true)}
};

function bucket(x,y){
 const id=hit[Math.floor(y)*W+Math.floor(x)];if(id==null||id<0)return status('Click a surface on the model.',true);
 let mode=$('scope').value,radial=!regions[active].pattern&&$('radial').checked,old=mask[id],targets=[];
 if(mode==='region'){
   if(!old)return status('Click an already painted region, or choose Surface.',true);
   for(let i=0;i<n;i++)if(mask[i]===old)targets.push(i);
 }else{
   if(!graph)graph=buildGraph();
   const {first,adj,normal,count}=graph;
   let seed=0;while(first[seed+1]<=id)seed++;
   let seen=new Uint8Array(count),stack=[seed],limit=Math.cos(+$('limit').value*tau);
   seen[seed]=1;
   while(stack.length){
     let f=stack.pop(),added=false;
     for(let i=first[f];i<first[f+1];i++)if(mask[i]===old){targets.push(i);added=true}
     if(!added)continue;
     for(let e=0;e<3;e++){
       let next=adj[3*f+e];if(next<0||seen[next])continue;
       let a=3*(mode==='smooth'?f:seed),b=next*3;
       if(mode!=='part'&&normal[a]*normal[b]+normal[a+1]*normal[b+1]+normal[a+2]*normal[b+2]<limit-1e-6)continue;
       seen[next]=1;stack.push(next)
     }
   }
 }
 save();
 const dist=i=>Math.hypot(centers[3*i]-centers[3*id],centers[3*i+1]-centers[3*id+1],centers[3*i+2]-centers[3*id+2]);
 let far=.000001;if(radial)for(let i of targets)far=Math.max(far,dist(i));
 for(let i of targets){mask[i]=active+1;fade[i]=radial?1+Math.round(254*dist(i)/far):0}
 status((patterns[regions[active].pattern]||(radial?'Radial':'Directional'))+' fill · Region '+(active+1)+' · Undo to adjust the boundary.');
 draw()
}
function bucketControls(){
 $('bucketPanel').style.display=tool==='bucket'?'block':'none';
 $('limitRow').style.display=['surface','smooth'].includes($('scope').value)?'flex':'none';
 $('limitText').textContent=$('limit').value+'°'
}
$('scope').onchange=bucketControls;$('limit').oninput=bucketControls;

function loadMesh(blob){
 let bin=atob(blob),bytes=new Uint8Array(bin.length);for(let i=0;i<bin.length;i++)bytes[i]=bin.charCodeAt(i);
 verts=new Float32Array(bytes.buffer);n=verts.length/9;mask=new Uint8Array(n);fade=new Uint8Array(n);undo=[];dirty=false;
 centers=new Float32Array(n*3);proj=new Float32Array(verts.length);
 let lo=[Infinity,Infinity,Infinity],hi=lo.map(x=>-x);
 for(let i=0;i<verts.length;i++){let j=i%3;lo[j]=Math.min(lo[j],verts[i]);hi[j]=Math.max(hi[j],verts[i])}
 origin=lo.map((v,i)=>(v+hi[i])/2);size=Math.max(...hi.map((v,i)=>v-lo[i]));
 for(let i=0;i<n;i++)for(let j=0;j<3;j++)centers[3*i+j]=(verts[9*i+j]+verts[9*i+3+j]+verts[9*i+6+j])/3;
 regions=[];yaw=-.32;pitch=.22;panX=panY=0;zoom=1;addRegion();resize()
}
function resize(){
 if(!n)return;
 let r=cv.getBoundingClientRect(),k=Math.min(1,1050/Math.max(r.width,r.height));W=cv.width=Math.max(2,Math.round(k*r.width));H=cv.height=Math.max(2,Math.round(k*r.height));
 hit=new Int32Array(W*H);shade=new Float32Array(n);depth=new Float32Array(hit.length);pixels=ctx.createImageData(W,H);render()
}
function render(){
 if(!n||!hit)return;
 let a=Math.cos(yaw),b=Math.sin(yaw),c=Math.cos(pitch),d=Math.sin(pitch),k=.76*zoom*Math.min(W,H)/size;
 for(let i=0;i<verts.length;i+=3){
 let x=verts[i]-origin[0],y=verts[i+1]-origin[1],z=verts[i+2]-origin[2],v=b*x+a*y;
 proj[i]=W/2+panX+k*(a*x-b*y);proj[i+1]=H/2+panY-k*(c*z+d*v);proj[i+2]=k*(d*z-c*v)}
 hit.fill(-1);depth.fill(-Infinity);
 for(let t=0,i=0;t<n;t++,i+=9){
 let x=proj[i],y=proj[i+1],z=proj[i+2],u=proj[i+3]-x,v=proj[i+4]-y,w=proj[i+5]-z,l=proj[i+6]-x,m=proj[i+7]-y,o=proj[i+8]-z;
 let det=u*m-v*l;if(Math.abs(det)<1e-7)continue;
 let nx=v*o-w*m,ny=w*l-u*o;
 shade[t]=.56+.44*Math.max(0,Math.sign(det)*(-nx*.3-ny*.55+det*.78)/Math.sqrt(nx*nx+ny*ny+det*det));
 let x0=Math.max(0,Math.ceil(x+Math.min(0,u,l))),x1=Math.min(W-1,x+Math.max(0,u,l)),y0=Math.max(0,Math.ceil(y+Math.min(0,v,m))),y1=Math.min(H-1,y+Math.max(0,v,m));
 for(let j=y0;j<=y1;j++)for(let h=x0;h<=x1;h++){
 let p=((h-x)*m-(j-y)*l)/det,q=((j-y)*u-(h-x)*v)/det;if(p<-.00001||q<-.00001||p+q>1.00001)continue;
 let z0=z+w*p+o*q,idx=j*W+h;if(z0>depth[idx]){hit[idx]=t;depth[idx]=z0}
 }}
 draw()
}
function axis(r){
 let a=r.angle*tau;return r.direction==='x'?[1,0,0]:r.direction==='z'?[0,0,1]:r.direction==='y'?[0,1,0]:r.direction==='xy'?[Math.cos(a),Math.sin(a),0]:[Math.cos(a),0,Math.sin(a)]
}
const patterns={
 wood:'Wood Grain',marble:'Marble',sponge:'Sponge',mist:'Airbrush',leopard:'Leopard',
 camo:'Camouflage',splash:'Splatter',noise:'Noise',fabric:'Fabric',dots:'Halftone',zebra:'Zebra',lava:'Lava'
};
const defaults={pattern:'',scaleMM:12,density:50,strength:100,rotation:0,seed:17,economy:false,blend:false};
const clamp01=x=>Math.max(0,Math.min(1,x)),smooth=x=>x*x*(3-2*x),lerp=(a,b,t)=>a+(b-a)*t;
function hash3(x,y,z,s){
 let h=Math.imul(x,73856093)^Math.imul(y,19349663)^Math.imul(z,83492791)^Math.imul(s,1597334677);
 h=Math.imul(h^(h>>>16),0x7feb352d);h=Math.imul(h^(h>>>15),0x846ca68b);
 return ((h^(h>>>16))>>>0)/4294967296
}
function noise3(x,y,z,s){
 const i=Math.floor(x),j=Math.floor(y),k=Math.floor(z),a=smooth(x-i),b=smooth(y-j),c=smooth(z-k);
 const plane=l=>lerp(lerp(hash3(i,j,l,s),hash3(i+1,j,l,s),a),lerp(hash3(i,j+1,l,s),hash3(i+1,j+1,l,s),a),b);
 return lerp(plane(k),plane(k+1),c)
}
// Two nearest jittered cells give continuous spots or veins across curved surfaces.
function cell3(x,y,z,s,vein){
 let first=10,second=10;
 const X=Math.floor(x),Y=Math.floor(y),Z=Math.floor(z);
 for(let i=X-1;i<=X+1;i++)for(let j=Y-1;j<=Y+1;j++)for(let k=Z-1;k<=Z+1;k++){
  const dx=i+.18+.64*hash3(i,j,k,s)-x,dy=j+.18+.64*hash3(i,j,k,s+1)-y,dz=k+.18+.64*hash3(i,j,k,s+2)-z;
  const v=dx*dx+dy*dy+dz*dz;
  if(v<first){second=first;first=v}else if(v<second)second=v
 }
 return vein?Math.sqrt(second)-Math.sqrt(first):Math.sqrt(first)
}
function makeSampler(r){
 const s=r.seed,co=Math.cos(r.rotation*tau),si=Math.sin(r.rotation*tau),d=r.density/100;
 const scale=1/(r.scaleMM*(r.economy?1.65:1)),pi=Math.PI,t=pi*2,level=r.strength/100;
 const freq=r.economy?3:7,kind=r.pattern;
 function field(x,y,z){
  const a=noise3(x,y,z,s),b=noise3(2.4*x,2.4*y,2.4*z,s+1),f=.7*a+.3*b;
  let v;
  switch(kind){
   case 'wood':{
    const grain=noise3(x*.36,y*3,z*3,s+8);
    const ring=Math.hypot(y+2.8+.24*a,z+.33*a)+.08*grain+.12*b;
    v=.45+.36*Math.sin(t*ring*2)+.19*Math.sin(t*ring*4)+.32*(grain-.5);break}
   case 'marble':{
    const vein=Math.abs(Math.sin(pi*(z+.32*x+.15*y+1.65*f+.12*noise3(x*5,y*5,z*5,s))));
    v=.25*a+.82*Math.pow(1-vein,2.5);break}
   case 'sponge':v=.38*b+.62*noise3(freq*x,freq*y,freq*z,s+3);break;
   case 'mist':v=.5+(a-.5)*1.14+(hash3(Math.floor(x*freq*3),Math.floor(y*freq*3),Math.floor(z*freq*3),s)-.5)*.72;break;
   case 'leopard':{
    const dist=cell3(x+.25*b,y,z+.35*a,s,false);
    v=Math.max(.35*(1-dist),1-Math.abs(dist-.34)*4.6)-.48*Math.max(0,b-.52);break}
   case 'camo':v=.5+2.3*(noise3(x+.68*b,y+.42*f,z+.55*a,s+4)-.5);break;
   case 'splash':v=Math.max(1.5-2.9*cell3(x+.19*b,y,z+.19*a,s,false),1.06-2.2*cell3(3*x,3*y,3*z,s+9,false));break;
   case 'noise':v=.5+1.85*(f-.5);break;
   case 'fabric':{
    const u=(x+.28*y)*2+s*.17,w=(z-.35*y)*2+s*.29;
    const warp=Math.sin(pi*u)**2,weft=Math.sin(pi*w)**2;
    v=((Math.floor(u)+Math.floor(w))&1)?.75*warp+.25*weft:.2*warp+.6*weft;break}
   case 'dots':{
    const u=x+.32*y+s*.21,w=z-.28*y+s*.13;
    v=1.04-1.95*Math.hypot(u-Math.round(u),w-Math.round(w))+.55*(a-.5);break}
   case 'zebra':v=.5+.65*Math.sin(t*(x+.18*y+.68*noise3(.85*x,y,.46*z,s)+.15*b));break;
   case 'lava':v=1.08-3.2*cell3(x+.43*b,y+.25*a,z+.36*b,s,true);break
  }
  return clamp01((v+(d-.5)*1.45)*level)
 }
 return (X,Y,Z)=>{
  const x=(co*X-si*Z)*scale,y=Y*scale,z=(si*X+co*Z)*scale;
  const v=field(x,y,z);
  if(!r.economy)return v;
  // Integrate a small physical neighborhood to suppress isolated flecks.
  const h=Math.min(.16,.48*scale);
  return (2*v+field(x+h,y+h,z+h)+field(x-h,y-h,z+h)+field(x+h,y-h,z-h)+field(x-h,y+h,z-h))/6
 }
}
function texturedSteps(r){return r.pattern&&(!r.blend||r.economy)?1:r.steps}
let texOwner,texIndex,texMesh,texSignature;
function preparePatterns(){
 if(!regions.some(r=>r.pattern)){
  texMesh=texOwner=texIndex=texSignature=null;return
 }
 const key=JSON.stringify(regions.map(r=>[...Object.keys(defaults).map(k=>r[k]),r.colors.length]));
 if(texMesh!==centers||texSignature!==key){
  if(texOwner?.length!==n){texOwner=new Uint8Array(n);texIndex=new Uint8Array(n)}else texOwner.fill(0);
  texMesh=centers;texSignature=key;
  for(const r of regions)if(r.pattern)r.sample=makeSampler(r)
 }
}
function textureSlot(i,r){
 if(texOwner[i]!==mask[i]){
  const p=i*3;
  const value=r.sample(centers[p]-origin[0],centers[p+1]-origin[1],centers[p+2]-origin[2]);
  texIndex[i]=Math.round(value*(r.colors.length-1));texOwner[i]=mask[i]
 }
 return texIndex[i]
}
function patternUI(r){
 const enabled=!!r.pattern;
 $('pattern').value=r.pattern;
 $('textureControls').hidden=!enabled;
 $('gradientControls').hidden=enabled;
 $('stepRow').hidden=enabled&&(!r.blend||r.economy);
 $('loop').parentElement.hidden=enabled;
 $('radial').parentElement.hidden=enabled;
 const fadeBtn=document.querySelector('[data-t="fade"]');
 fadeBtn.disabled=enabled;fadeBtn.title=enabled?'Choose Gradient for a fading stroke.':'';
 if(enabled&&tool==='fade')selectTool('brush');
 updatePatternTip();
 $('blend').disabled=r.economy;
 for(const k of ['scaleMM','density','strength','rotation','seed']){
  $(k).value=r[k];$(k+'Val').textContent=r[k]+({rotation:'°',scaleMM:' mm',seed:''}[k]??'%')
 }
 $('economy').checked=r.economy;$('blend').checked=r.blend&&!r.economy;
 $('hint').textContent=enabled?'Brush, Bucket, Face Groups or Fill model. Changes affect this region only.':'Brush or fill the model. Add a region for a different blend.';
 if(!enabled)return;
 const canvas=$('sample'),context=canvas.getContext('2d'),w=canvas.width,h=canvas.height;
 const data=context.createImageData(w,h),sample=makeSampler(r),colors=bands(r);
 for(let y=0;y<h;y++)for(let x=0;x<w;x++){
  const color=colors[Math.round(sample((x-w/2)*.22,0,(h/2-y)*.22)*(colors.length-1))],i=(y*w+x)*4;
  data.data[i]=color[0];data.data[i+1]=color[1];data.data[i+2]=color[2];data.data[i+3]=255
 }
 context.putImageData(data,0,0)
}
for(const [key,name] of Object.entries(patterns))$('pattern').add(new Option(name,key));
let patternFrame=0;
for(const k of Object.keys(defaults))$(k).oninput=()=>{
 const r=regions[active];if(!r)return;
 r[k]=$(k).type==='checkbox'?$(k).checked:k==='pattern'?$(k).value:Number($(k).value);
 if(r.count)dirty=true;
 if(k==='pattern')status();
 if(k==='pattern'&&r.pattern&&tool==='orbit')selectTool('brush');
 if(!patternFrame)patternFrame=requestAnimationFrame(()=>{patternFrame=0;if(!busy)controls()})
};
$('shuffle').onclick=()=>{const seed=$('seed');seed.value=(+seed.value+1+Math.floor(Math.random()*998))%1000;seed.oninput()};

function updatePatternTip(){
 const showing=regions[active]?.pattern;
 $('tip').textContent=(showing&&({groups:'Click a group to apply this pattern. Guide colors stay out of the export.',bucket:'Click a surface to fill it with the current pattern.',brush:'Drag to paint the pattern. Size below the model controls brush width.'})[tool])||tips[tool]
}


function bands(r){
 const steps=texturedSteps(r);
 let colors=r.ids.map(id=>spools.find(f=>f.id===id)?.color||'#888888').map(hex=>[1,3,5].map(i=>parseInt(hex.slice(i,i+2),16)));
 if(!colors.length)return [[147,151,166]];
 if(!r.pattern&&r.loop)colors.push(colors[0]);
 let ramp=[colors[0]];
 for(let j=1;j<colors.length;j++)for(let k=1;k<=steps;k++)ramp.push(colors[j].map((v,i)=>Math.round((colors[j-1][i]*(steps-k)+v*k)/steps)));
 return ramp
}
function draw(){
 if(!n||!pixels||!regions.length)return;
 const data=pixels.data;let used=0;
 for(let r of regions){r.axis=axis(r);r.extent=[Infinity,-Infinity];r.colors=bands(r);r.count=0}
 preparePatterns();
 for(let i=0;i<n;i++)if(mask[i]){
 let r=regions[mask[i]-1];r.count++;used++;if(r.pattern||fade[i])continue;
 let [x,y,z]=r.axis;
 for(let j=9*i;j<9*i+9;j+=3){let f=verts[j]*x+verts[j+1]*y+verts[j+2]*z;r.extent[0]=Math.min(f,r.extent[0]);r.extent[1]=Math.max(f,r.extent[1])}
 }
 for(let r of regions)if(r.extent[1]-r.extent[0]<.00001)r.extent=[0,1];
 const neutral=[177,184,196],guides=tool==='groups'&&groupFaces&&$('groupGuides').checked;
 for(let i=0;i<hit.length;i++){
 let t=hit[i],j=i*4;if(t<0){data[j+3]=0;continue}
 let rgb=guides?(groupLocks.has(groupFaces[t])?[99,103,116]:guideColors[groupFaces[t]%guideColors.length]):neutral;
 if(mask[t]){
 let r=regions[mask[t]-1],a=r.axis,p=t*3;
 if(r.pattern)rgb=r.colors[textureSlot(t,r)];else{
 let ratio=fade[t]?(fade[t]-1)/254:(centers[p]*a[0]+centers[p+1]*a[1]+centers[p+2]*a[2]-r.extent[0])/(r.extent[1]-r.extent[0]);
 rgb=r.colors[Math.min(r.colors.length-1,Math.max(0,Math.round(ratio*(r.colors.length-1))))]}}
 if(guides&&((i>=W&&hit[i-W]>=0&&groupFaces[hit[i-W]]!==groupFaces[t])||(i%W&&hit[i-1]>=0&&groupFaces[hit[i-1]]!==groupFaces[t])))rgb=[42,49,64];
 data[j]=rgb[0]*shade[t];data[j+1]=rgb[1]*shade[t];data[j+2]=rgb[2]*shade[t];data[j+3]=255
 }
 ctx.putImageData(pixels,0,0);$('stat').textContent=used?'Painted regions · '+regions.filter(r=>r.count).length+'    /    Gray areas unchanged':'Unpainted · Gray areas unchanged';
 if(guides)$('stat').textContent=groupTotal+(groupTotal===1?' face group':' face groups')+' · Guides only on unpainted faces';
 $('undo').disabled=!undo.length;
 $('apply').disabled=busy||!used||regions.some(r=>r.count&&r.ids.length<2)
}
function queue(){if(!frame)frame=requestAnimationFrame(()=>{frame=0;draw()})}
function save(){undo.push([mask.slice(),fade.slice()]);if(undo.length>Math.min(14,Math.max(2,Math.floor(64000000/n))))undo.shift();dirty=true}
function selectTool(t){
 tool=t;bucketControls();$('groupPanel').style.display=t==='groups'?'block':'none';queue();updatePatternTip();cv.style.cursor=t==='orbit'?'grab':'crosshair';
 for(let button of $('tools').querySelectorAll('[data-t]'))button.classList.toggle('on',button.dataset.t===t);
 $('ring').style.display='none'
}
function addRegion(){
 if(regions.length>=12)return status('Up to 12 regions per model.',true);
 const r=regions[active];
 regions.push(r?{...r,ids:[...r.ids]}:{...defaults,ids:spools.slice(0,4).map(f=>f.id),loop:false,direction:'custom',angle:-25,steps:4});
 active=regions.length-1;
 $('active').replaceChildren(...regions.map((r,i)=>new Option('Region '+(i+1),i)));$('active').value=active;
 if(active&&tool!=='groups')selectTool('brush');controls()
}
function controls(){
 let r=regions[active];if(!r)return;
 patternUI(r);
 $('effectTitle').textContent=r.pattern?'03   COLOR TEXTURE':'03   GRADIENT';
 $('active').value=active;$('direction').value=r.direction;$('angle').value=r.angle;$('deg').textContent=r.angle+'°';$('angles').style.display=['xy','custom'].includes(r.direction)?'flex':'none';$('steps').value=r.steps;$('loop').checked=r.loop;
 $('swatches').replaceChildren();
 for(let f of spools){
 let btn=document.createElement('button'),i=r.ids.indexOf(f.id);btn.className='chip'+(i>=0?' on':'');btn.title=f.name;
 let dot=document.createElement('span');dot.className='dot';dot.style.background=f.color;dot.textContent=i>=0?i+1:'';
 let txt=document.createElement('div');txt.textContent=(live?'T'+f.tool+' · ':'')+'Slot '+f.id+' '+f.material;
 let hex=document.createElement('small');hex.textContent=f.color;txt.append(document.createElement('br'),hex);
 btn.append(dot,txt);btn.onclick=()=>{if(i>=0)r.ids.splice(i,1);else if(r.ids.length<4)r.ids.push(f.id);else return status('Select up to four colors.',true);controls()};$('swatches').append(btn)}
 const b=bands(r);$('ramp').style.background=b.length<2?'#474958':'linear-gradient(90deg,'+b.map((c,i)=>'rgb('+c.join(',')+') '+(100*i/b.length)+'% '+(100*(i+1)/b.length)+'%').join(',')+')';
 $('notes').textContent=r.pattern?(r.economy?'Economy enlarges patterns and softens small specks. Check changes in Slice Preview.':r.blend?b.length+' shades · Uses whole-layer mixing.':'Spool colors only. Fine details depend on face size and nozzle width.'):b.length+' bands · '+project.free+' free slots. Fade follows your stroke instead of the axis.';
 $('msg').textContent=source;$('live').classList.toggle('on',live);$('project').classList.toggle('on',!live);draw()
}
function changeSource(fromPrinter,items){
 live=fromPrinter;spools=items;source=live?'AFC colors will update selected project slots. Verify T numbers before printing.':'Physical project slots · Not verified on printer.';
 for(let r of regions){r.ids=r.ids.filter(id=>items.some(f=>f.id===id));if(r.ids.length<2)r.ids=items.slice(0,4).map(f=>f.id)}
 controls()
}
function coords(e){let b=cv.getBoundingClientRect();return [(e.clientX-b.left)*W/b.width,(e.clientY-b.top)*H/b.height]}
function dab(x,y){
 let rad=Number($('radius').value)*W/cv.clientWidth;
 for(let j=Math.max(0,Math.floor(y-rad));j<=Math.min(H-1,y+rad);j++)for(let i=Math.max(0,Math.floor(x-rad));i<=Math.min(W-1,x+rad);i++){
 let id=hit[j*W+i],d=(x-i)**2+(y-j)**2;if(id<0||d>rad*rad)continue;
 if(tool==='erase'){if(mask[id]===active+1){mask[id]=0;fade[id]=0}continue}
 mask[id]=active+1;fade[id]=0;
 if(tool==='fade'&&d<stroke.best[id]){stroke.best[id]=d;stroke.at.set(id,stroke.length)}
 }}
function trace(x,y){
 let dx=x-pointer.x,dy=y-pointer.y,len=Math.hypot(dx,dy),steps=Math.max(1,Math.ceil(len/Math.max(1,Number($('radius').value)/5)));
 for(let i=1;i<=steps;i++){stroke.length+=len/steps;dab(pointer.x+dx*i/steps,pointer.y+dy*i/steps)}
 if(tool==='fade')for(let [id,d] of stroke.at)fade[id]=1+Math.round(254*d/Math.max(.01,stroke.length));
 queue()
}
// Shared Prism navigation. Keep camera gestures separate from editing tools.
let panX=0,panY=0;
function resetCamera(front=false){
 if(!n||busy)return;
 yaw=front?0:-.32;pitch=front?0:.22;panX=panY=0;zoom=1;
 if(restoreTimer)finishMotion();else render()
}
function beginCamera(e){
 return {id:e.pointerId,cx:e.clientX,cy:e.clientY,pan:e.button!==0,moved:false}
}
function moveCamera(e,state){
 const dx=e.clientX-state.cx,dy=e.clientY-state.cy;
 if(!state.moved&&Math.hypot(dx,dy)<3)return;
 state.moved=true;state.cx=e.clientX;state.cy=e.clientY;
 if(state.pan){
  const box=cv.getBoundingClientRect();
  panX+=dx*W/box.width;panY+=dy*H/box.height
 }else{
  yaw+=dx*.009;pitch=Math.max(-Math.PI,Math.min(Math.PI,pitch+dy*.009))
 }
 previewMotion()
}
function zoomBy(scale){
 if(!n||busy)return;
 zoom=Math.min(15,Math.max(.3,zoom*scale));previewMotion();
 if(n>500000){clearTimeout(restoreTimer);restoreTimer=setTimeout(finishMotion,160)}
}
cv.oncontextmenu=e=>e.preventDefault();
cv.onwheel=e=>{
 e.preventDefault();
 const unit=e.deltaMode===1?16:e.deltaMode===2?cv.clientHeight:1;
 zoomBy(Math.exp(-e.deltaY*unit*.001))
};
cv.tabIndex=0;cv.setAttribute('aria-label','3D model');
const viewFront=$('reset'),view3D=$('iso');
viewFront.onclick=()=>resetCamera(true);view3D.onclick=()=>resetCamera();
const modKey=/Mac/i.test(navigator.platform)?'⌘':'Ctrl+';
$('keyUndo').textContent=modKey+'Z';$('keySave').textContent=modKey+'S';
for(const [el,description,key] of [[viewFront,'Front view','F'],[view3D,'Reset 3D view','Home'],[$('undo'),'Undo',modKey+'Z'],[$('apply'),'Save 3MF as…',modKey+'S']]){
 el.title=description+' ('+key+')';
 el.setAttribute('aria-keyshortcuts',key.replace('Ctrl+','Control+').replace('⌘','Meta+'))
}
window.addEventListener('keydown',e=>{
 if(e.defaultPrevented||e.isComposing||e.altKey||(e.shiftKey&&e.code!=="Equal")||busy||!n||pointer||
    $('saveAs').open||e.target.closest?.('input:not([type=range]):not([type=checkbox]),textarea,select,[contenteditable]'))return;
 let run;
 if(e.ctrlKey||e.metaKey){
  if(e.code==='KeyZ')run=()=>$('undo').click();
  if(e.code==='KeyS')run=()=>$('apply').click()
 }else{
  if(e.code==='Home')run=()=>view3D.click();
  if(e.code==='KeyF')run=()=>viewFront.click();
  if(e.code==='Escape')run=()=>{selectTool('orbit')};
  if(e.code==='Equal'||e.code==='NumpadAdd')run=()=>zoomBy(1.2);
  if(e.code==='Minus'||e.code==='NumpadSubtract')run=()=>zoomBy(1/1.2)
 }
 if(!run)return;
 e.preventDefault();e.stopPropagation();
 if(!e.repeat||/^(Equal|Minus|NumpadAdd|NumpadSubtract)$/.test(e.code))run()
},true);

cv.onpointerdown=e=>{
 if(!n||busy||pointer||e.button>2||!e.isPrimary)return;
 if(restoreTimer)finishMotion();
 e.preventDefault();cv.focus({preventScroll:true});cv.setPointerCapture(e.pointerId);
 if(tool==='orbit'||e.shiftKey||e.button!==0){
  pointer=beginCamera(e);$('ring').style.display='none';return
 }
 status();let [x,y]=coords(e);
 if(tool==='groups'){paintGroup(x,y);return}
 if(tool==='bucket'){bucket(x,y);return}
 pointer={x,y,id:e.pointerId,painting:true};
 save();stroke={length:0,at:new Map(),best:new Float32Array(n).fill(Infinity)};trace(x,y)
};
cv.onpointermove=e=>{
 if(pointer&&pointer.id!==e.pointerId)return;
 if(pointer&&!pointer.painting){moveCamera(e,pointer);return}
 let s=$('ring').style;
 if(['brush','fade','erase'].includes(tool)&&!e.shiftKey){
  s.display='block';s.left=e.offsetX+'px';s.top=e.offsetY+'px';s.width=s.height=2*$('radius').value+'px'
 }else s.display='none';
 if(!pointer)return;
 let [x,y]=coords(e);trace(x,y);pointer.x=x;pointer.y=y
};
cv.onpointerleave=()=>$('ring').style.display='none';
cv.onpointerup=cv.onpointercancel=cv.onlostpointercapture=e=>{
 if(pointer?.id!==e.pointerId)return;
 if(pointer.moved)finishMotion();
 const painted=pointer.painting;pointer=null;stroke=null;if(painted)queue()
};
$('tools').onclick=e=>{if(e.target.dataset.t)selectTool(e.target.dataset.t)};
$('radius').oninput=()=>$('px').textContent=$('radius').value+' px';$('radius').oninput();
$('undo').onclick=()=>{if(undo.length){dirty=true;[mask,fade]=undo.pop();draw()}};
$('fill').onclick=()=>{save();mask.fill(active+1);fade.fill(0);draw()};
$('clear').onclick=()=>{save();for(let i=0;i<n;i++)if(mask[i]===active+1){mask[i]=0;fade[i]=0}draw()};
$('add').onclick=addRegion;$('active').onchange=()=>{active=+$('active').value;controls()};
$('reverse').onclick=()=>{regions[active].ids.reverse();controls()};
$('all').onclick=()=>{regions[active].ids=spools.slice(0,4).map(f=>f.id);controls()};
for(let key of ['angle','direction','loop','steps'])$(key).oninput=()=>{regions[active][key]=key==='loop'?$(key).checked:key==='direction'?$(key).value:Number($(key).value);controls()};
$('project').onclick=()=>changeSource(false,project.spools);
$('live').onclick=()=>send('lanes');
$('apply').onclick=openSave;
function exportCopy(dest){
 draw();let used=regions.filter(r=>r.count),map=[0,...regions.map(r=>used.indexOf(r)+1)];
 // Texture regions store a 1-based palette index in the existing per-face channel.
 // Keep stroke distances intact so switching back to Gradient is reversible.
 const out=used.some(r=>r.pattern)?fade.slice():fade;
 if(out!==fade)for(let i=0;i<n;i++)if(mask[i]){
  const r=regions[mask[i]-1];if(r.pattern)out[i]=textureSlot(i,r)+1
 }
 send('apply',{...dest,live,regions:used.map(r=>({ids:r.ids,axis:r.axis,extent:r.extent,loop:!r.pattern&&r.loop,steps:texturedSteps(r),texture:!!r.pattern})),mask:encode(mask.map(x=>map[x])),fade:encode(out)})
};
let current;
function discard(){return !dirty||confirm('Discard current brush strokes and reload the model?')}
$('refresh').onclick=()=>{if(discard())send('list')};
$('object').onchange=()=>{if(!discard()){$('object').value=current;return}send('mesh')};
let saveTicket=0, saveOptions=null, saveParent='', saveAttempt=false;
function requestFolder(action,folder){
 $('directories').replaceChildren();$('upFolder').disabled=true;
 $('saveNote').textContent='Loading…';
 orca.postMessage({action,folder,ticket:++saveTicket})
}
function browseFolder(folder){
 $('saveFolder').value=folder;
 requestFolder('browseFolder',folder)
}
function openSave(){
 if(busy||$('saveAs').open)return;
 saveOptions=null;$('saveName').value=$('saveFolder').value='';
 $('confirmSave').disabled=true;$('saveAs').showModal();requestFolder('saveOptions','')
}
function folderReply(m){
 if(m.browser!==saveTicket||!$('saveAs').open)return;
 if(m.problem){$('saveNote').textContent=m.problem;return}
 $('saveFolder').value=m.folder;
 $('saveNote').textContent='Existing files are protected. The .3mf extension is added automatically.';
 if(m.filename){
  saveOptions=m;$('confirmSave').disabled=false;
  $('projectFolder').textContent=m.folder===m.home?'Default folder':'Project folder';
  $('saveName').value=m.filename;$('saveName').focus();$('saveName').setSelectionRange(0,m.filename.length-4);
  return
 }
 saveParent=m.up;$('upFolder').disabled=m.up===m.folder;
 const separator=m.folder.startsWith('/')?'/':'\\';
 for(const name of m.folders){
  const btn=document.createElement('button');btn.textContent='▸  '+name;
  btn.onclick=()=>browseFolder(m.folder+(m.folder.endsWith(separator)?'':separator)+name);
  $('directories').append(btn)
 }
 if(!m.folders.length)$('saveNote').textContent='No subfolders. You can save here.'
}
$('saveFolder').oninput=()=>{saveTicket++;$('directories').replaceChildren();$('upFolder').disabled=true;$('saveNote').textContent=''};
$('saveFolder').onkeydown=e=>{if(e.key==='Enter')$('browseFolder').click()};
$('browseFolder').onclick=()=>browseFolder($('saveFolder').value);
$('upFolder').onclick=()=>browseFolder(saveParent);
for(const [id,key] of [['homeFolder','home'],['projectFolder','folder'],['storageFolder','storage']]){
 $(id).onclick=()=>{if(saveOptions)browseFolder(saveOptions[key])}
}
$('cancelSave').onclick=()=>$('saveAs').close();
$('saveName').onkeydown=e=>{if(e.key==='Enter')$('confirmSave').click()};
$('confirmSave').onclick=()=>{
 if(busy||!saveOptions)return;
 const folder=$('saveFolder').value,filename=$('saveName').value.trim();
 if(!folder||!filename){$('saveNote').textContent='Choose a folder and enter a file name.';return}
 $('saveAs').close();saveAttempt=true;exportCopy({folder,filename})
};
function handleSaveReply(m){
 if(m.browser!==undefined){folderReply(m);return true}
 if(saveAttempt&&m.draft===undefined&&(m.error||m.ok)){
  saveAttempt=false;
  if(m.error){$('saveNote').textContent=m.error;$('saveAs').showModal();$('saveName').focus()}
 }
 return false
}

function receive(m){
 if(handleSaveReply(m))return;
 if(m.draft===undefined){
  if(m.progress||m.streamed||stopped){
   try{return consume(m)}catch(e){orca.postMessage({action:'cancel'});return stopLoad(e.message)}
  }
  $('loading').hidden=true;batch=null
 }
 busy=false;$('busy').textContent='';$('refresh').disabled=false;$('object').disabled=false;document.querySelector('.layout').inert=!n;
 if(m.error){clearInterval(retry);status(m.error,true);if(current&&n)$('object').value=current;draw();return}
 if(m.project){clearInterval(retry);
 project=m.project;regions=[];active=0;n=0;dirty=false;changeSource(false,project.spools);
 $('height').textContent=project.height+' mm';$('object').replaceChildren(...project.objects.map(o=>new Option(o.name,o.id)));send('mesh');return}
 if(m.mesh){document.querySelector('.layout').inert=false;current=$('object').value;
 if(m.prepared){
  mask=new Uint8Array(n);fade=new Uint8Array(n);undo=[];dirty=false;regions=[];yaw=-.32;pitch=.22;panX=panY=0;zoom=1;active=0;addRegion();resize()
 }else{graph=null;topology=unpack(m.topology,Uint32Array);loadMesh(m.mesh)}
 setGroups(m);selectTool(groupFaces?'groups':'orbit')}
 if(!m.mesh&&m.groupData){setGroups(m);selectTool('groups');status('Loaded '+groupTotal+' groups. Existing strokes kept.')}
 if(m.live){changeSource(true,m.live);if(m.live.length<m.detected)status('Only '+m.live.length+' of '+m.detected+' spools matched. Check presets in Prepare.',true)}
 if(m.ok){dirty=false;status(m.ok)}
 draw()
}
new ResizeObserver(resize).observe($('scene'));
let tries=0;
document.querySelector('.layout').inert=true;
const retry=setInterval(()=>{if(project)clearInterval(retry);else if(++tries>20){clearInterval(retry);receive({error:'Orca did not respond. Refresh the plate.'})}else if(window.orca)orca.postMessage({action:'list'})},1000);
function connect(){if(window.orca){orca.onMessage(receive);send('list')}else if(++tries<80)setTimeout(connect,150);else status('Reload Prism Paint in OrcaSlicer.',true)}
connect();
</script></html>
'''
def snapshot(z,project,oid):
    cfg,model,fs,objs=project
    mesh=list(parts(z,project,oid))
    return mesh,mesh_stamp(mesh,project)

def mesh_stamp(mesh,project):
    cfg,model,fs,objs=project
    stamp=hashlib.sha256()
    for path,_,_,data,_ in mesh:stamp.update(data)
    stamp.update(ET.tostring(model.find(CORE+'build')))
    for comp in model.iter(CORE+'component'):
        stamp.update(repr((component_path(comp),comp.get('objectid'),transform(comp))).encode())
    stamp.update(str(fs).encode())
    return stamp.hexdigest()


# Prism Groups 0.4.1 hashes welded ORIGINAL triangle indices and the vertex XML.
# Prism Paint's preview has extra triangles per face. Never hash those instead.
import io, zlib


def group_identity(mesh,topology,fs):
    native=array.array('I')
    raw = base64.b64decode(topology, validate=True)
    if not raw or len(raw) % (4*native.itemsize):
        raise PaintError('Invalid mesh topology. Refresh the model.')
    native.frombytes(raw)
    del raw
    welded=array.array('I')
    points=array.array('f')
    vertex_map=array.array('I')
    for _,_,_,_,vs in mesh:
        lookup={}
        base=len(welded)
        # The offset in Prism Groups is the number of preceding triangle indices.
        local_base=len(vertex_map)
        for v in vs:vertex_map.append(lookup.setdefault(v,len(lookup)))
        del lookup
        while len(welded)//3*4<len(native):
            j=len(welded)//3*4
            if native[j]>=len(vertex_map):break
            for k in range(j,j+3):
                if not local_base<=native[k]<len(vertex_map):raise PaintError('Invalid mesh part.')
                welded.append(base+vertex_map[native[k]])
                points.extend(vs[native[k]-local_base])
    if len(welded)*4!=len(native)*3:raise PaintError('Missing mesh faces.')
    encoded=base64.b64encode(welded)
    old=hashlib.sha256(base64.b64encode(points))
    old.update(encoded)
    old.update(str(fs).encode())
    key=hashlib.sha256(encoded)
    for _,_,_,data,_ in mesh:
        start=data.index(b'<vertices')
        key.update(data[start:data.index(b'</vertices>',start)])
    return (key.hexdigest(),len(native)//4),old.hexdigest()


def group_member(key):
    return 'Metadata/PrismGroups/'+key+'.json'


def read_embedded(archive,key,count):
    name=group_member(key)
    if name not in archive.namelist():return None
    if archive.getinfo(name).file_size>40*count+2048:raise PaintError('Group metadata is too large.')
    return base64.b64decode(json.loads(archive.read(name))['session'],validate=True)


def decode_groups(blob,count):
    if blob[:4]!=b'PG01' or len(blob)>30*count+1024:
        raise PaintError('Invalid group file. Export again from Prism Groups 0.4.1 or later.')
    raw=inflate(blob[36:],count)
    labels=memoryview(raw)[:4*count].cast('I')
    if not all(labels) or max(labels)>=4294967295:raise PaintError('Invalid face group IDs.')
    tree=memoryview(raw)[5*count:].cast('I')
    locked=[]
    for i in range(0,len(tree),2):
        child,parent=tree[i],tree[i+1]
        if not child:locked.append(parent)
        elif not 0<parent<child:raise PaintError('Invalid group hierarchy.')
    return raw,locked


def group_source(archive,storage,source,oid,legacy,key,count,original=None):
    root=storage.parent/'prism_groups'
    scope=hashlib.sha256(str((str(source or ''),oid)).encode()).hexdigest()[:20]
    def local(suffix):
        file=root/(key+suffix)
        if file.is_file() and file.stat().st_size<=30*count+1024:return file.read_bytes()
    def old_checkpoint():
        file=root/(legacy+'.groups')
        if file.is_file() and file.stat().st_size<=30*count+1024:
            return b'PG01'+bytes(32)+file.read_bytes()
    def project():
        path=Path(source or '')
        if path.is_absolute() and path.suffix.lower()=='.3mf' and path.is_file():
            with ZipFile(path) as original:return read_embedded(original,key,count)
    for title,reader in [('Local autosave',lambda:local('-'+scope+'.draft')),
                         ('Project',lambda:read_embedded(archive,key,count)),
                         ('Project',project),('Local checkpoint',lambda:local('.groups')),('Legacy checkpoint',old_checkpoint)]:
        try:
            data=reader()
            if data:return data,title
        except (OSError,BadZipFile,PermissionError,RuntimeError,ValueError,KeyError):
            continue
    if original and original!=key:
        return group_source(archive,storage,source,oid,legacy,original,count)
    return None,''


def group_info(studio,blob,source):
    key,count=studio.group_key
    if not blob:
        studio.groups=None
        return {'groupData':'','groupSource':''}
    raw,locks=decode_groups(blob,count)
    studio.groups=raw
    return {'groupData':base64.b64encode(raw[:4*count]).decode(),'groupSource':source,'groupLocks':locks}


def import_groups(studio,msg):
    key,count=studio.group_key
    filename=msg['filename']
    if len(msg['data'])>96*1024*1024:raise PaintError('Choose a file up to 64 MB.')
    data=base64.b64decode(msg['data'],validate=True)
    if filename.lower().endswith('.3mf'):
        with ZipFile(io.BytesIO(data)) as archive:data=read_embedded(archive,key,count)
    elif filename==studio.legacy_key+'.groups':
        data=b'PG01'+bytes(32)+data
    elif not (filename==key+'.groups' or (filename.startswith(key+'-') and filename.endswith('.draft'))):
        data=None
    if not data:raise PaintError('No matching groups for this mesh. Choose its Prism Groups 3MF export or original checkpoint.')
    return group_info(studio,data,'Imported file')


def export_groups(studio,changes,fs):
    if not studio.groups:return
    key,count=studio.group_key
    raw=studio.groups
    # Native paint already holds the gradient. Do not replay earlier solid colors over it.
    clean=raw[:4*count]+bytes(count)+raw[5*count:]
    packed=b'PG01'+hashlib.sha256(str(fs).encode()).digest()+zlib.compress(clean,2)
    changes[group_member(key)]=json.dumps({'session':base64.b64encode(packed).decode()}).encode()



def error_message(exc):
    if isinstance(exc, MemoryError):
        return "Not enough memory. Close other applications and try again."
    return str(exc).strip() or type(exc).__name__


def mac_available_memory():
    # XNU HOST_VM_INFO64 starts with free, active, inactive and wired page counts.
    # The free count already includes speculative pages. Inactive is an estimate.
    import ctypes as c
    import os
    lib = c.CDLL('/usr/lib/libSystem.B.dylib')
    uint = c.c_uint32
    lib.mach_host_self.restype = uint
    lib.host_statistics64.argtypes = [uint, c.c_int, c.POINTER(uint), c.POINTER(uint)]
    lib.mach_port_deallocate.argtypes = [uint, uint]
    task = uint.in_dll(lib, 'mach_task_self_').value
    stats = (uint * 64)()
    count = uint(len(stats))
    port = lib.mach_host_self()
    if not port:
        return 0
    try:
        if lib.host_statistics64(port, 4, stats, c.byref(count)) or count.value < 4:
            return 0
        return (stats[0] + stats[2]) * os.sysconf('SC_PAGE_SIZE')
    finally:
        lib.mach_port_deallocate(task, port)


def memory_budget(renderer):
    import os, sys
    available = 0
    try:
        if sys.platform == 'darwin':
            available = mac_available_memory()
        elif os.name == 'nt':
            import ctypes
            stats = (ctypes.c_uint64 * 8)()
            stats[0] = ctypes.sizeof(stats)
            if ctypes.WinDLL('kernel32').GlobalMemoryStatusEx(ctypes.byref(stats)):
                available = stats[2]
        elif hasattr(os, 'sysconf'):
            pages = os.sysconf('SC_AVPHYS_PAGES')
            if pages > 0:
                available = pages * os.sysconf('SC_PAGE_SIZE')
    except (ImportError, AttributeError, OSError, ValueError, RuntimeError):
        available = 0
    heap = int(renderer or 2**31)
    return min((available if available > 0 else 3*2**30)*.70, heap*2)


def inflate(data, count):
    if count <= 0:
        raise PaintError('Invalid face count.')
    decoder = zlib.decompressobj()
    try:
        raw = decoder.decompress(data, 29*count+1)
    except zlib.error as exc:
        raise PaintError('Damaged group data.') from exc
    if (not decoder.eof or decoder.unused_data or decoder.unconsumed_tail
            or not 5*count <= len(raw) <= 29*count or (len(raw)-5*count)%8):
        raise PaintError('Damaged group data.')
    return raw


def staged(z,project,oid,msg):
    yield {'progress':'Reading geometry…'}
    budget=memory_budget(msg.get('heap'))
    mesh=[]
    for part in parts(z,project,oid,True,budget):
        if isinstance(part,dict):yield part
        else:mesh.append(part)
    stamp=mesh_stamp(mesh,project)
    count=sum(data.count(b'<triangle')-data.count(b'<triangles') for _,_,_,data,_ in mesh)
    if not count:raise PaintError('No triangles found.')
    if count*375>budget:
        raise PaintError(f'{count:,} triangles need more free memory. Close other applications and refresh.')
    if count<=500000:
        return mesh,stamp,None
    # Preserve source order and hash the same base64 stream as Prism Groups.
    # Every chunk of welded triangle indices is a multiple of three bytes.
    geo=hashlib.sha256()
    old=hashlib.sha256()
    legacy_links=bytearray()
    welded=array.array('I')
    verts=array.array('f')
    ids=array.array('I')
    done=base=0
    for _,_,_,data,vs in mesh:
        lookup={}
        local=array.array('I')
        for i,v in enumerate(vs):
            local.append(lookup.setdefault(v,3*done+len(lookup)))
            if i and not i%100000:yield {'progress':f'Indexing vertices · {i:,} / {len(vs):,}'}
        del lookup
        for match in TRI.finditer(data):
            tag=match[0]
            for j in triangle_indices(tag,vs):
                verts.extend(vs[j])
                welded.append(local[j])
                ids.append(base+j)
            ids.append(1)
            done+=1
            if done%60000==0 or done==count:
                links=base64.b64encode(welded)
                geo.update(links)
                if count<=1000000:
                    old.update(base64.b64encode(verts))
                    legacy_links.extend(links)
                packet=dict(progress=f'Loading faces · {done:,} / {count:,}',total=count,done=done,
                            xyz=base64.b64encode(verts).decode(),links=base64.b64encode(ids).decode())
                yield packet
                verts=array.array('f')
                ids=array.array('I')
                welded=array.array('I')
        base+=len(vs)
    if done!=count:raise PaintError('Triangle count changed during load.')
    for _,_,_,data,_ in mesh:
        start=data.index(b'<vertices')
        geo.update(memoryview(data)[start:data.index(b'</vertices>',start)])
    key=geo.hexdigest()
    old.update(legacy_links)
    old.update(str(project[2]).encode())
    return mesh,stamp,dict(streamed=True,count=count,key=key,legacy=old.hexdigest() if count<=1000000 else 'dense-'+key)


def rewrite_faces(data,edit):
    # Bound temporary replacement lists when saving a dense mesh.
    import io
    out=io.BytesIO()
    start=0
    while start<len(data):
        end=data.find(b'<triangle',start+4194304)
        if end<0:end=len(data)
        out.write(TRI.sub(edit,data[start:end]))
        start=end
    return out.getvalue()

class Studio:
    def __init__(self,storage):
        self.storage=Path(storage)
        self.storage.mkdir(exist_ok=True,parents=True)
        self.loaded=None
        self.cache=None
        self.group_key=None
        self.groups=None

    def handle(self,msg):
        action=msg.get('action')
        if action in ('saveOptions','browseFolder'):return save_browser(self,msg)
        if action=='draft':return self.process_one(msg)
        if action=='cancel':
            if getattr(self,'pending',None):self.pending.close()
            self.pending=None
            self.cache=None
            return {'error':'Loading cancelled. Refresh to reload.'}
        try:
            if action!='next':
                if getattr(self,'pending',None):self.pending.close()
                self.pending=self.process(msg)
            if not getattr(self,'pending',None):return {'error':'Refresh to reload the model.'}
            return next(self.pending)
        except StopIteration as end:
            self.pending=None
            return end.value
        except Exception as e:
            self.pending=None
            return {'error':error_message(e)}

    def process_one(self,msg):
        job=self.process(dict(msg,stream=False))
        try:next(job)
        except StopIteration as end:return end.value
        raise PaintError('Stream required.')

    def process(self,msg):
        try:
            action=msg['action']
            if action=='importGroups':
                if not self.cache or self.cache[0]!=msg['object']:raise PaintError('Refresh the model first.')
                return import_groups(self,msg)
            if action=='lanes':
                path=self.storage/'printer.txt'
                if not path.exists():raise PaintError("Optional AFC setup: place your Moonraker base URL in printer.txt inside "+str(self.storage)+". Project mode works offline.")
                lanes=loaded_spools(path.read_text(encoding='utf-8-sig').strip())
                found=match_lanes(self.fs,lanes)
                if len(found)<2:raise PaintError("Match at least two filament presets in Prepare to the loaded materials first.")
                self.loaded=found
                return {'live':found,'detected':len(lanes)}
            if action=='apply':output=save_destination(msg.get('folder',''),msg.get('filename',''))
            plater=orca.host.plater()
            if not plater.model().objects():raise PaintError("Add an object and at least two filaments in Prepare, then refresh.")
            with tempfile.TemporaryDirectory(dir=self.storage,ignore_cleanup_errors=True) as tmp:
                path=Path(tmp)/'source.3mf'
                plater.export_3mf_copy(str(path))
                with ZipFile(path) as z:
                    project=read_project(z)
                    cfg,_,fs,objs=project
                    if action=='list':
                        self.fs=fs
                        self.loaded=None
                        return {'project':{'spools':fs,'objects':[{'id':o['id'],'name':o['name']} for o in objs],
                                           'height':cfg.get('layer_height','?'),'free':32-len(cfg['filament_colour'])}}
                    oid=msg['object']
                    if fs!=self.fs:raise PaintError("The filament list changed. Refresh first.")
                    large=None
                    if action=='mesh' and msg.get('stream'):
                        mesh,stamp,large=yield from staged(z,project,oid,msg)
                    else:mesh,stamp=snapshot(z,project,oid)
                    if action=='mesh':
                        if large:
                            result=large
                            self.cache=(oid,stamp,float('inf'),result['count'])
                            self.group_key=(result['key'],result['count'])
                            self.legacy_key=result.pop('legacy')
                            self.groups=None
                        else:
                            blob,step,count,topology=preview(mesh)
                            self.cache=(oid,stamp,step,count)
                            self.group_key,self.legacy_key=group_identity(mesh,topology,fs)
                            self.groups=None
                            result={'mesh':blob,'count':count,'topology':topology}
                        self.original_geo=self.group_key[0]
                        self.group_key=(scoped_key(self.original_geo,oid,objs),self.group_key[1])
                        try:
                            result.update(group_info(self,*group_source(z,self.storage,plater.project_path(),oid,self.legacy_key,*self.group_key,self.original_geo)))
                        except Exception:
                            result.update(group_info(self,None,''))
                        return result
                    if action=='groups':
                        if not self.cache or self.cache[:2]!=(oid,stamp):raise PaintError('Model changed. Refresh first.')
                        data,title=group_source(z,self.storage,plater.project_path(),oid,self.legacy_key,*self.group_key,self.original_geo)
                        if not data:raise PaintError('No accessible groups for this mesh. Import the matching Prism Groups 3MF.')
                        return group_info(self,data,title)
                    if action!='apply':return {}
                    old_id,old_stamp,step,count=self.cache
                    if oid!=old_id or stamp!=old_stamp:raise PaintError("The model changed in Prepare. Refresh before painting.")
                    if msg.get('live'):
                        if not self.loaded:raise PaintError("Read the printer again.")
                        source=self.loaded
                    else:source=fs
                    regions=msg['regions']
                    if not 1<=len(regions)<=12:raise PaintError("Choose at least one area.")
                    plans=ramp(cfg,{f['id']:f for f in source},regions)
                    fade=base64.b64decode(msg['fade'],validate=True) if msg.get('fade') else bytes(count)
                    if len(fade)!=count:raise PaintError('Refresh and redraw the stroke.')
                    edits=paint_mesh(mesh,step,count,regions,base64.b64decode(msg['mask'],validate=True),plans,fade)
                    changes={PROJECT:json.dumps(cfg,ensure_ascii=False,indent=2).encode()}
                    export_groups(self,changes,fs)
                    del mesh
                    save_mesh_edits(z,project,oid,edits,changes)
                    edits.clear()
                    result=write_copy(z,output,changes)
            return {'ok':'Saved. Open as project in OrcaSlicer and verify tool mapping in Preview. File: '+str(result)}
        except Exception as e:
            return {'error':error_message(e)}


try:
    import orca
except ImportError:
    orca=None

if orca is not None:
    class PrismPage(orca.pages.PagesPluginCapabilityBase):
        def get_name(self):return 'Prism Paint'
        def on_load(self):self.studio=Studio(orca.host.plugin.storage())
        def get_ui(self):return PAGE
        def on_message(self,message):self.post_message(self.studio.handle(message))

    @orca.plugin
    class PrismPaint(orca.base):
        def register_capabilities(self):orca.register_capability(PrismPage)
