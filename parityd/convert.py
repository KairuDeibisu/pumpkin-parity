"""Keeps a vanilla-26.4-readable copy of the Pumpkin SMP world.

Pumpkin rewrites chunks in its own Anvil layout. `sync()` mirrors the SMP world into a cache
directory and converts only chunks whose stored bytes changed since the last sync, so each
compare start pays only for recent changes. Conversions:

* block chunks: `Status` -> `status`; palette `{Name, Properties}` -> `{id, properties}`;
  4x4x4 section biomes expanded to vanilla's per-block layout
* points of interest: separate `x`/`y`/`z` -> `pos: [I; x, y, z]`
* block-attached entities (item frames, paintings, leash knots) gain `block_pos`
* saved data (`data/minecraft/*.dat`): `DataVersion` moved out of `data` to the root
* player advancements are not copied (Pumpkin's format differs; the Parity mod blocks them)
"""
import hashlib
import json
import math
import os
import shutil
import struct
import sys
import time
import zlib
from concurrent.futures import ProcessPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import nbt  # noqa: E402
from nbt import COMPOUND, INT_ARRAY, LIST, LONG_ARRAY, STRING, Tag  # noqa: E402

SKIP_DIRS = {os.path.join("players", "advancements")}
SKIP_FILES = {"session.lock"}
ATTACHED = (b"minecraft:item_frame", b"minecraft:glow_item_frame", b"minecraft:painting", b"minecraft:leash_knot")


# ---- chunk conversions ----

def _expand_biomes(biomes):
    """Pumpkin stores 64 (4x4x4) biome cells per section; vanilla 26.4 stores 4096 (one per block)."""
    palette = biomes.get("palette")
    data = biomes.get("data")
    if palette is None or data is None or data.type != LONG_ARRAY:
        return False
    n = len(palette.value[1])
    if n <= 1:
        return False
    bits = max(1, (n - 1).bit_length())
    per_long = 64 // bits
    longs = data.value
    if len(longs) == math.ceil(4096 / per_long):
        return False  # already per-block
    if len(longs) != math.ceil(64 / per_long):
        raise ValueError(f"unexpected biome data length {len(longs)} for palette {n}")
    mask = (1 << bits) - 1
    cells = [((longs[i // per_long] & 0xFFFFFFFFFFFFFFFF) >> ((i % per_long) * bits)) & mask for i in range(64)]
    out = [0] * math.ceil(4096 / per_long)
    for i in range(4096):
        x, z, y = i & 15, (i >> 4) & 15, i >> 8
        value = cells[((y >> 2) * 4 + (z >> 2)) * 4 + (x >> 2)]
        out[i // per_long] |= value << ((i % per_long) * bits)
    data.value = [v - (1 << 64) if v >= 1 << 63 else v for v in out]
    return True


def _fix_block_chunk(root):
    changed = False
    r = root.value
    if "Status" in r and "status" not in r:
        r["status"] = r.pop("Status")
        changed = True
    sections = r.get("sections")
    for section in (sections.value[1] if sections else []):
        s = section.value
        states = s.get("block_states")
        palette = states.value.get("palette") if states else None
        if palette and palette.value[0] == COMPOUND:
            for entry in palette.value[1]:
                e = entry.value
                if "Name" in e or "Properties" in e:
                    fixed = {}
                    for key, tag in e.items():
                        fixed[{"Name": "id", "Properties": "properties"}.get(key, key)] = tag
                    entry.value = fixed
                    changed = True
        biomes = s.get("biomes")
        if biomes and _expand_biomes(biomes.value):
            changed = True
    return changed


def _fix_poi_chunk(root):
    changed = False
    sections = root.value.get("Sections")
    for section in (sections.value.values() if sections else []):
        records = section.value.get("Records")
        for record in (records.value[1] if records else []):
            rec = record.value
            if "pos" not in rec and all(k in rec for k in ("x", "y", "z")):
                pos = [rec.pop("x").value, rec.pop("y").value, rec.pop("z").value]
                record.value = {"pos": Tag(INT_ARRAY, pos), **rec}
                changed = True
    return changed


def _fix_entity(entity):
    changed = False
    e = entity.value
    kind = e.get("id")
    if kind and kind.type == STRING and kind.value.encode() in ATTACHED and "block_pos" not in e and "Pos" in e:
        x, y, z = (t.value for t in e["Pos"].value[1])
        e["block_pos"] = Tag(INT_ARRAY, [math.floor(x), math.floor(y), math.floor(z)])
        changed = True
    passengers = e.get("Passengers")
    for p in (passengers.value[1] if passengers and passengers.type == LIST else []):
        changed |= _fix_entity(p)
    return changed


def _fix_entity_chunk(root):
    entities = root.value.get("Entities")
    changed = False
    for entity in (entities.value[1] if entities else []):
        changed |= _fix_entity(entity)
    return changed


def convert_chunk(folder, kind, raw):
    """Returns (kind, raw) for the vanilla-readable chunk; unchanged chunks keep their bytes."""
    data = nbt.decompress(kind, raw)
    if folder == "region":
        if b"\x08\x00\x06Status" not in data and b"\x08\x00\x04Name" not in data:
            return kind, raw
        fix = _fix_block_chunk
    elif folder == "poi":
        if b"\x03\x00\x01x" not in data:
            return kind, raw
        fix = _fix_poi_chunk
    elif folder == "entities":
        if not any(a in data for a in ATTACHED):
            return kind, raw
        fix = _fix_entity_chunk
    else:
        return kind, raw
    name, root = nbt.loads(data)
    if not fix(root):
        return kind, raw
    return 2, zlib.compress(nbt.dumps(name, root), 4)


# ---- region sync with a per-file index of source chunk hashes ----

def _index_path(cache, rel):
    return os.path.join(cache + ".index", rel + ".json")


def sync_region(args):
    src, dst, cache, rel, folder = args
    with open(src, "rb") as f:
        source = f.read()
    if len(source) < 8192:
        shutil.copyfile(src, dst)
        return (0, 0, 0)
    timestamps = source[4096:8192]
    index_file = _index_path(cache, rel)
    try:
        with open(index_file) as f:
            index = json.load(f)
    except (FileNotFoundError, ValueError):
        index = {}
    cached = {}
    if index and os.path.exists(dst):
        _, chunks = nbt.read_region(dst)
        cached = {i: (k, r) for i, k, r in chunks}
    out, new_index, converted, failed = [], {}, 0, 0
    for i in range(1024):
        loc = struct.unpack_from(">I", source, i * 4)[0]
        off = loc >> 8
        if not off:
            continue
        try:
            length, kind = struct.unpack_from(">IB", source, off * 4096)
            raw = source[off * 4096 + 5:off * 4096 + 4 + length]
            digest = hashlib.blake2b(raw, digest_size=12).hexdigest()
            key = str(i)
            if index.get(key) == digest and i in cached:
                k2, r2 = cached[i]
            else:
                k2, r2 = convert_chunk(folder, kind, raw)
                converted += 1
            out.append((i, k2, r2))
            new_index[key] = digest
        except Exception:  # noqa: BLE001 - keep the last good copy of a chunk we can't read now
            failed += 1
            if i in cached:
                out.append((i, *cached[i]))
                new_index[str(i)] = index.get(str(i), "")
    if converted or not os.path.exists(dst) or new_index.keys() != index.keys():
        nbt.write_region(dst, timestamps, out)
    os.makedirs(os.path.dirname(index_file), exist_ok=True)
    with open(index_file, "w") as f:
        json.dump(new_index, f)
    return (len(out), converted, failed)


def _fix_saved_data(path):
    try:
        name, root = nbt.read_dat(path)
    except Exception:  # noqa: BLE001 - not NBT; leave it alone
        return False
    data = root.value.get("data")
    if data and data.type == COMPOUND and "DataVersion" in data.value and "DataVersion" not in root.value:
        root.value["DataVersion"] = data.value.pop("DataVersion")
        nbt.write_dat(path, name, root)
        return True
    return False


def sync(src, cache, workers=4):
    """Mirrors `src` into `cache`, converting as needed. Returns stats."""
    started = time.time()
    jobs, seen = [], set()
    files = dirs_made = 0
    for dirpath, dirnames, filenames in os.walk(src):
        rel_dir = os.path.relpath(dirpath, src)
        dirnames[:] = [d for d in dirnames if os.path.normpath(os.path.join(rel_dir, d)) not in SKIP_DIRS]
        os.makedirs(os.path.join(cache, rel_dir), exist_ok=True)
        dirs_made += 1
        folder = os.path.basename(dirpath)
        for name in filenames:
            if name in SKIP_FILES or name.endswith(".parity-tmp"):
                continue
            rel = os.path.normpath(os.path.join(rel_dir, name))
            seen.add(rel)
            s, d = os.path.join(src, rel), os.path.join(cache, rel)
            if name.endswith(".mca") and folder in ("region", "poi", "entities"):
                jobs.append((s, d, cache, rel, folder))
                continue
            st = os.stat(s)
            try:
                dt = os.stat(d)
                if dt.st_size == st.st_size and int(dt.st_mtime) == int(st.st_mtime):
                    continue
            except FileNotFoundError:
                pass
            shutil.copy2(s, d)
            files += 1
            if rel.startswith(os.path.join("data", "minecraft")) and name.endswith(".dat"):
                _fix_saved_data(d)
                os.utime(d, (st.st_atime, st.st_mtime))
    chunks = converted = failed = 0
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for c, v, f in pool.map(sync_region, jobs, chunksize=4):
            chunks, converted, failed = chunks + c, converted + v, failed + f
    # Remove files that no longer exist in the SMP world.
    for dirpath, _, filenames in os.walk(cache):
        for name in filenames:
            rel = os.path.normpath(os.path.relpath(os.path.join(dirpath, name), cache))
            if rel not in seen:
                os.remove(os.path.join(dirpath, name))
    return {"regions": len(jobs), "chunks": chunks, "converted": converted, "failed": failed,
            "files_copied": files, "seconds": round(time.time() - started, 1)}


if __name__ == "__main__":
    print(json.dumps(sync(sys.argv[1], sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else 4)))
