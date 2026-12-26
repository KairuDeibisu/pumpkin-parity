"""Minimal NBT reader/writer for Parity's world converter (region files and gzip .dat files)."""
import gzip
import struct
import zlib

END, BYTE, SHORT, INT, LONG, FLOAT, DOUBLE, BYTE_ARRAY, STRING, LIST, COMPOUND, INT_ARRAY, LONG_ARRAY = range(13)


class Tag:
    """A typed NBT value. Compounds hold dicts of name -> Tag; lists hold (element type, [Tag])."""
    __slots__ = ("type", "value")

    def __init__(self, type_, value):
        self.type, self.value = type_, value

    def __repr__(self):
        return f"Tag({self.type}, {self.value!r})"


def _read(b, p, t):
    if t == BYTE:
        return struct.unpack_from(">b", b, p)[0], p + 1
    if t == SHORT:
        return struct.unpack_from(">h", b, p)[0], p + 2
    if t == INT:
        return struct.unpack_from(">i", b, p)[0], p + 4
    if t == LONG:
        return struct.unpack_from(">q", b, p)[0], p + 8
    if t == FLOAT:
        return struct.unpack_from(">f", b, p)[0], p + 4
    if t == DOUBLE:
        return struct.unpack_from(">d", b, p)[0], p + 8
    if t == BYTE_ARRAY:
        n = struct.unpack_from(">i", b, p)[0]
        return bytes(b[p + 4:p + 4 + n]), p + 4 + n
    if t == STRING:
        n = struct.unpack_from(">H", b, p)[0]
        return bytes(b[p + 2:p + 2 + n]).decode("utf-8", "surrogateescape"), p + 2 + n
    if t == LIST:
        et = b[p]
        n = struct.unpack_from(">i", b, p + 1)[0]
        p += 5
        items = []
        for _ in range(max(n, 0)):
            v, p = _read(b, p, et)
            items.append(Tag(et, v))
        return (et, items), p
    if t == COMPOUND:
        d = {}
        while True:
            tt = b[p]
            p += 1
            if tt == END:
                return d, p
            n = struct.unpack_from(">H", b, p)[0]
            name = bytes(b[p + 2:p + 2 + n]).decode("utf-8", "surrogateescape")
            p += 2 + n
            v, p = _read(b, p, tt)
            d[name] = Tag(tt, v)
    if t == INT_ARRAY:
        n = struct.unpack_from(">i", b, p)[0]
        return list(struct.unpack_from(f">{n}i", b, p + 4)), p + 4 + 4 * n
    if t == LONG_ARRAY:
        n = struct.unpack_from(">i", b, p)[0]
        return list(struct.unpack_from(f">{n}q", b, p + 4)), p + 4 + 8 * n
    raise ValueError(f"bad tag type {t}")


def _write(t, v, out):
    if t == BYTE:
        out += struct.pack(">b", v)
    elif t == SHORT:
        out += struct.pack(">h", v)
    elif t == INT:
        out += struct.pack(">i", v)
    elif t == LONG:
        out += struct.pack(">q", v)
    elif t == FLOAT:
        out += struct.pack(">f", v)
    elif t == DOUBLE:
        out += struct.pack(">d", v)
    elif t == BYTE_ARRAY:
        out += struct.pack(">i", len(v)) + v
    elif t == STRING:
        e = v.encode("utf-8", "surrogateescape")
        out += struct.pack(">H", len(e)) + e
    elif t == LIST:
        et, items = v
        out += struct.pack(">bi", et if items else (et or END), len(items))
        for item in items:
            _write(et, item.value, out)
    elif t == COMPOUND:
        for name, tag in v.items():
            e = name.encode("utf-8", "surrogateescape")
            out += struct.pack(">bH", tag.type, len(e)) + e
            _write(tag.type, tag.value, out)
        out += b"\0"
    elif t == INT_ARRAY:
        out += struct.pack(f">i{len(v)}i", len(v), *v)
    elif t == LONG_ARRAY:
        out += struct.pack(f">i{len(v)}q", len(v), *v)
    else:
        raise ValueError(f"bad tag type {t}")


def loads(data):
    """Parses an uncompressed root compound; returns (root name, Tag)."""
    if data[0] != COMPOUND:
        raise ValueError("root is not a compound")
    n = struct.unpack_from(">H", data, 1)[0]
    name = data[3:3 + n].decode()
    value, _ = _read(data, 3 + n, COMPOUND)
    return name, Tag(COMPOUND, value)


def dumps(name, root):
    out = bytearray(b"\x0a")
    e = name.encode()
    out += struct.pack(">H", len(e)) + e
    _write(COMPOUND, root.value, out)
    return bytes(out)


def read_dat(path):
    with open(path, "rb") as f:
        raw = f.read()
    return loads(gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw)


def write_dat(path, name, root):
    with open(path, "wb") as f:
        f.write(gzip.compress(dumps(name, root)))


# ---- LZ4 (Java LZ4BlockOutputStream framing, as Pumpkin writes it) ----

def _lz4_block(src):
    out = bytearray()
    i = 0
    while i < len(src):
        tok = src[i]
        i += 1
        n = tok >> 4
        if n == 15:
            while True:
                b = src[i]
                i += 1
                n += b
                if b != 255:
                    break
        out += src[i:i + n]
        i += n
        if i >= len(src):
            break
        off = src[i] | (src[i + 1] << 8)
        i += 2
        m = tok & 15
        if m == 15:
            while True:
                b = src[i]
                i += 1
                m += b
                if b != 255:
                    break
        m += 4
        start = len(out) - off
        if off >= m:
            out += out[start:start + m]
        else:
            for k in range(m):
                out.append(out[start + k])
    return bytes(out)


try:
    import lz4.block as _lz4c
except ImportError:  # pure-Python fallback
    _lz4c = None


def lz4_java(raw):
    out = bytearray()
    i = 0
    while i + 21 <= len(raw) and raw[i:i + 8] == b"LZ4Block":
        token = raw[i + 8]
        clen, dlen = struct.unpack_from("<ii", raw, i + 9)
        body = raw[i + 21:i + 21 + clen]
        i += 21 + clen
        if dlen == 0:
            break
        if token & 0xF0 == 0x10:
            out += body
        elif _lz4c is not None:
            out += _lz4c.decompress(body, uncompressed_size=dlen)
        else:
            out += _lz4_block(body)
    return bytes(out)


def decompress(kind, raw):
    if kind == 1:
        return gzip.decompress(raw)
    if kind == 2:
        return zlib.decompress(raw)
    if kind == 3:
        return raw
    if kind == 4:
        return lz4_java(raw)
    raise ValueError(f"unknown chunk compression {kind}")


def read_region(path):
    """Yields (index, compression, raw compressed bytes) for every chunk in a region file."""
    with open(path, "rb") as f:
        data = f.read()
    if len(data) < 8192:
        return data, []
    chunks = []
    for i in range(1024):
        loc = struct.unpack_from(">I", data, i * 4)[0]
        off = loc >> 8
        if not off:
            continue
        length, kind = struct.unpack_from(">IB", data, off * 4096)
        chunks.append((i, kind, data[off * 4096 + 5:off * 4096 + 4 + length]))
    return data, chunks


def write_region(path, timestamps, chunks):
    """chunks: list of (index, compression, raw compressed bytes)."""
    head = bytearray(4096)
    body = bytearray()
    sector = 2
    for i, kind, raw in sorted(chunks):
        rec = struct.pack(">IB", len(raw) + 1, kind) + raw
        n = (len(rec) + 4095) // 4096
        if n >= 256:
            raise ValueError("chunk too large for region sector count")
        struct.pack_into(">I", head, i * 4, (sector << 8) | n)
        body += rec + b"\0" * (n * 4096 - len(rec))
        sector += n
    tmp = path + ".parity-tmp"
    with open(tmp, "wb") as f:
        f.write(bytes(head) + timestamps + bytes(body))
    import os
    os.replace(tmp, path)


def show(tag, depth=0, max_depth=4, max_items=6):
    """Debug view of an NBT tree's structure."""
    pad = "  " * depth
    if tag.type == COMPOUND:
        if depth >= max_depth:
            return f"{{...{len(tag.value)} keys}}"
        inner = ",\n".join(f"{pad}  {k}: {show(v, depth + 1, max_depth, max_items)}" for k, v in tag.value.items())
        return "{\n" + inner + "\n" + pad + "}"
    if tag.type == LIST:
        et, items = tag.value
        shown = ", ".join(show(x, depth + 1, max_depth, max_items) for x in items[:max_items])
        return f"list<{et}>[{len(items)}]({shown}{', ...' if len(items) > max_items else ''})"
    if tag.type in (INT_ARRAY, LONG_ARRAY, BYTE_ARRAY):
        return f"array<{tag.type}>[{len(tag.value)}]"
    return repr(tag.value)
