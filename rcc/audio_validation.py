"""Lightweight audio container inspection for the portal upload boundary.

No decoding: these checks reject missing media, mismatched formats and common
malformed headers before a file or database row is created.
"""
from __future__ import annotations

import mmap
import struct


def _wav(data):
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return False
    end = struct.unpack_from("<I", data, 4)[0] + 8
    if end > len(data) or end < 12:
        return False
    pos, align, data_size = 12, None, 0
    while pos + 8 <= end:
        kind, size = struct.unpack_from("<4sI", data, pos)
        start = pos + 8
        stop = start + size
        if stop > end:
            return False
        if kind == b"fmt " and size >= 16:
            tag, channels, rate, _, block, bits = struct.unpack_from("<HHIIHH", data, start)
            if not tag or not channels or not rate or not block:
                return False
            if tag == 0xfffe:  # WAVE_FORMAT_EXTENSIBLE: use the subtype.
                if size < 40:
                    return False
                tag = struct.unpack_from("<I", data, start + 24)[0]
            if tag in (1, 3) and (not bits or block != channels * ((bits + 7) // 8)):
                return False
            align = block
        elif kind == b"data":
            data_size += size
        pos = stop + ((size & 1) if stop < end else 0)
    return pos == end and bool(align and data_size >= align and data_size % align == 0)


def _mp3_frame(data, offset):
    if offset + 4 > len(data):
        return None
    a, b, c, d = data[offset:offset + 4]
    if a != 255 or b & 0xe0 != 0xe0 or (b >> 1) & 3 != 1:
        return None
    version, bitrate_index, rate_index = (b >> 3) & 3, c >> 4, (c >> 2) & 3
    if version == 1 or bitrate_index in (0, 15) or rate_index == 3:
        return None
    rate = (44100, 48000, 32000)[rate_index] // {3: 1, 2: 2, 0: 4}[version]
    bitrates = ((32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
                if version == 3 else
                (8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160))
    length = (144000 if version == 3 else 72000) * bitrates[bitrate_index - 1] // rate + ((c >> 1) & 1)
    side = (17 if d >> 6 == 3 else 32) if version == 3 else (9 if d >> 6 == 3 else 17)
    header_end = offset + 4 + (0 if b & 1 else 2) + side
    if offset + length > len(data) or header_end >= offset + length:
        return None
    metadata = data[header_end:header_end + 4] in (b"Xing", b"Info") or data[offset + 36:offset + 40] == b"VBRI"
    return length, version, rate, metadata


def _mp3(data):
    pos = 0
    if data[:3] == b"ID3":
        if len(data) < 10 or any(x & 0x80 for x in data[6:10]):
            return False
        pos = 10 + sum(x << (7 * (3 - i)) for i, x in enumerate(data[6:10]))
        if data[3] == 4 and data[5] & 0x10:
            pos += 10
    for offset in range(pos, min(len(data) - 3, pos + 65536)):
        frame = _mp3_frame(data, offset)
        if not frame:
            continue
        length, version, rate, metadata = frame
        tail = offset + length
        following = _mp3_frame(data, tail)
        if following and following[1:3] == (version, rate) and (not metadata or not following[3]):
            return True
        if offset == pos and not metadata and (tail == len(data) or (len(data) - tail == 128 and data[tail:tail + 3] == b"TAG")):
            return True
    return False


def _mp4_boxes(data, start, end):
    while start < end:
        if start + 8 > end:
            raise ValueError("truncated MP4 box")
        size, kind = struct.unpack_from(">I4s", data, start)
        header = 8
        if size == 1:
            if start + 16 > end:
                raise ValueError("truncated extended MP4 box")
            size = struct.unpack_from(">Q", data, start + 8)[0]
            header = 16
        elif size == 0:
            size = end - start
        if size < header or start + size > end:
            raise ValueError("invalid MP4 box extent")
        yield kind, start + header, start + size
        start += size


def _mp4_children(data, bounds):
    return {} if bounds is None else {kind: (start, end) for kind, start, end in _mp4_boxes(data, *bounds)}


def _mp4_audio_track(data, start, end):
    track = _mp4_children(data, (start, end))
    mdia = _mp4_children(data, track.get(b"mdia"))
    handler = mdia.get(b"hdlr")
    if handler is None or handler[1] - handler[0] < 12 or data[handler[0] + 8:handler[0] + 12] != b"soun":
        return None
    tkhd = track.get(b"tkhd")
    if tkhd is None or tkhd[1] - tkhd[0] < 20:
        return None
    offset = tkhd[0] + (20 if data[tkhd[0]] == 1 else 12)
    if offset + 4 > tkhd[1]:
        return None
    track_id = struct.unpack_from(">I", data, offset)[0]
    stbl = _mp4_children(data, _mp4_children(data, mdia.get(b"minf")).get(b"stbl"))
    return track_id, stbl


def _mp4_first_sample(data, tables):
    sizes = tables.get(b"stsz")
    compact = tables.get(b"stz2")
    offset_box = tables.get(b"stco") or tables.get(b"co64")
    if offset_box is None or offset_box[1] - offset_box[0] < 12:
        return None
    start, end = offset_box
    count = struct.unpack_from(">I", data, start + 4)[0]
    width = 4 if b"stco" in tables else 8
    if not count or start + 8 + count * width > end:
        return None
    offset = int.from_bytes(data[start + 8:start + 8 + width], "big")
    if sizes and sizes[1] - sizes[0] >= 12:
        start, end = sizes
        fixed, count = struct.unpack_from(">II", data, start + 4)
        if not count or (not fixed and start + 12 + count * 4 > end):
            return None
        size = fixed or struct.unpack_from(">I", data, start + 12)[0]
    elif compact and compact[1] - compact[0] >= 13:
        start, end = compact
        bits, count = data[start + 7], struct.unpack_from(">I", data, start + 8)[0]
        if not count or bits not in (4, 8, 16) or start + 12 + (count * bits + 7) // 8 > end:
            return None
        size = data[start + 12] >> 4 if bits == 4 else int.from_bytes(data[start + 12:start + 12 + bits // 8], "big")
    else:
        return None
    stsc = tables.get(b"stsc")
    if not stsc or stsc[1] - stsc[0] < 20 or not struct.unpack_from(">I", data, stsc[0] + 4)[0]:
        return None
    first, samples, description = struct.unpack_from(">III", data, stsc[0] + 8)
    return (offset, size) if first == 1 and samples and description and size else None


def _m4a(data):
    brand = False
    media = []
    tracks = []
    fragments = []
    for kind, start, end in _mp4_boxes(data, 0, len(data)):
        if kind == b"ftyp" and end - start >= 8:
            brand = True
        elif kind == b"mdat" and end > start:
            media.append((start, end))
        elif kind == b"moov":
            for typ, a, b in _mp4_boxes(data, start, end):
                if typ == b"trak":
                    track = _mp4_audio_track(data, a, b)
                    if track:
                        tracks.append(track)
        elif kind == b"moof":
            fragments.append((start, end))
    if not brand or not media or not tracks:
        return False
    for _, table in tracks:
        first = _mp4_first_sample(data, table)
        if first and any(a <= first[0] and first[0] + first[1] <= b for a, b in media):
            return True
    # Phone MediaRecorder may supply fragmented MP4 with no classic sample table.
    # Require a nonempty run for a known audio track and an actual media box.
    audio_ids = {track_id for track_id, _ in tracks}
    for fragment in fragments:
        for kind, start, end in _mp4_boxes(data, *fragment):
            if kind != b"traf":
                continue
            fields = _mp4_children(data, (start, end))
            tfhd, trun = fields.get(b"tfhd"), fields.get(b"trun")
            if not tfhd or not trun or tfhd[1] - tfhd[0] < 8 or trun[1] - trun[0] < 8:
                continue
            track_id = struct.unpack_from(">I", data, tfhd[0] + 4)[0]
            count = struct.unpack_from(">I", data, trun[0] + 4)[0]
            if track_id in audio_ids and count:
                return True
    return False


def _ogg(data):
    pos, streams, media = 0, {}, False
    while pos < len(data):
        if pos + 27 > len(data) or data[pos:pos + 5] != b"OggS\0":
            return False
        flags, serial, count = data[pos + 5], data[pos + 14:pos + 18], data[pos + 26]
        start = pos + 27 + count
        if start > len(data):
            return False
        laces = data[pos + 27:start]
        end = start + sum(laces)
        if end > len(data):
            return False
        if flags & 2:
            if serial in streams or len(streams) >= 256:
                return False
            streams[serial] = {"codec": None, "packet": 0, "prefix": b"", "size": 0}
        state = streams.get(serial)
        if state is None or bool(flags & 1) != bool(state["size"]):
            return False
        cursor = start
        for lace in laces:
            want = max(0, 80 - len(state["prefix"]))
            state["prefix"] += data[cursor:cursor + min(lace, want)]
            state["size"] += lace
            cursor += lace
            if lace == 255:
                continue
            packet, size, number = state["prefix"], state["size"], state["packet"]
            if number == 0:
                if packet.startswith(b"OpusHead") and size >= 19:
                    state["codec"] = "opus"
                elif packet.startswith(b"\x01vorbis") and size >= 30:
                    state["codec"] = "vorbis"
                elif packet.startswith(b"\x7fFLAC"):
                    state["codec"] = "flac"
                elif packet.startswith(b"Speex   ") and size >= 80:
                    state["codec"] = "speex"
                    state["headers"] = 2 + int.from_bytes(packet[68:72], "little")
            elif state["codec"] == "opus":
                if number == 1 and not packet.startswith(b"OpusTags"):
                    return False
                if number >= 2 and size:
                    media = True
            elif state["codec"] == "vorbis":
                if number in (1, 2) and not packet.startswith((b"\x03vorbis", b"\x05vorbis")[number - 1]):
                    return False
                if number >= 3 and size and packet[0] & 1 == 0:
                    media = True
            elif state["codec"] == "flac" and size > 6 and packet[0] == 255 and packet[1] & 0xfe == 0xf8:
                media = True
            elif state["codec"] == "speex" and number >= state["headers"] and size:
                media = True
            state.update(packet=number + 1, prefix=b"", size=0)
        if flags & 4:
            if state["size"]:
                return False
            del streams[serial]
        pos = end
    return media and not any(state["size"] for state in streams.values())


def _flac(data):
    if len(data) < 44 or data[:4] != b"fLaC" or data[4] & 0x7f or data[5:8] != b"\0\0\x22":
        return False
    sample_rate = int.from_bytes(data[18:21], "big") >> 4
    if not sample_rate:
        return False
    pos = 4
    while pos + 4 <= len(data):
        last = data[pos] & 0x80
        size = int.from_bytes(data[pos + 1:pos + 4], "big")
        pos += 4 + size
        if pos > len(data):
            return False
        if last:
            return pos + 6 <= len(data) and data[pos] == 255 and data[pos + 1] & 0xfe == 0xf8
    return False


def _vint(data, pos, end, *, identifier=False):
    if pos >= end:
        raise ValueError("missing EBML field")
    first = data[pos]
    length = 9 - first.bit_length()
    if length > (4 if identifier else 8) or pos + length > end:
        raise ValueError("invalid EBML field")
    value = int.from_bytes(data[pos:pos + length], "big")
    if not identifier:
        value &= (1 << (7 * length)) - 1
        if value == (1 << (7 * length)) - 1:
            return None, pos + length
    return value, pos + length


def _ebml(data, pos, end):
    while pos < end:
        kind, pos = _vint(data, pos, end, identifier=True)
        size, pos = _vint(data, pos, end)
        stop = end if size is None else pos + size
        if stop > end:
            raise ValueError("truncated EBML element")
        yield kind, pos, stop
        pos = stop


def _webm(data):
    doc_type, media = False, False
    audio_tracks = set()
    for kind, start, end in _ebml(data, 0, len(data)):
        if kind == 0x1a45dfa3:
            doc_type = any(k == 0x4282 and b - a == 4 and data[a:b] == b"webm" for k, a, b in _ebml(data, start, end))
        elif kind == 0x18538067:
            for typ, a, b in _ebml(data, start, end):
                if typ == 0x1654ae6b:  # Tracks
                    for entry, x, y in _ebml(data, a, b):
                        if entry != 0xae:
                            continue
                        fields = {k: (m, n) for k, m, n in _ebml(data, x, y)}
                        def value(k):
                            m, n = fields.get(k, (0, 0))
                            return data[m:n] if n - m <= 32 else b""
                        if int.from_bytes(value(0x83), "big") == 2 and value(0x86) in (b"A_OPUS", b"A_VORBIS"):
                            number = int.from_bytes(value(0xd7), "big")
                            if number:
                                audio_tracks.add(number)
                elif typ == 0x1f43b675 and audio_tracks:  # Cluster
                    for block, x, y in _ebml(data, a, b):
                        candidates = [(block, x, y)] if block == 0xa3 else (
                            _ebml(data, x, y) if block == 0xa0 else [])
                        for block_kind, x, y in candidates:
                            if block_kind not in (0xa3, 0xa1) or x >= y:
                                continue
                            track, payload = _vint(data, x, y)
                            if track in audio_tracks and y - payload > 3:
                                media = True
                    if media:
                        return doc_type
    return doc_type and media


_CHECKS = {
    ".wav": _wav, ".mp3": _mp3, ".m4a": _m4a,
    ".ogg": _ogg, ".flac": _flac, ".webm": _webm,
}


def validate_audio_file(path, extension: str, declared_length: int) -> None:
    """The same checks on a file already on disk, without reading it all into memory."""
    with open(path, "rb") as fh:
        if fh.seek(0, 2) != declared_length:
            raise ValueError("incomplete upload")
        if not declared_length:
            raise ValueError("empty audio upload")
        with mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as data:
            validate_audio_upload(data, extension, declared_length)


def validate_audio_upload(body: bytes, extension: str, declared_length: int) -> None:
    if len(body) != declared_length:
        raise ValueError("incomplete upload")
    if not body:
        raise ValueError("empty audio upload")
    check = _CHECKS.get(extension)
    try:
        valid = check is not None and check(body)
    except (ValueError, struct.error, IndexError):
        valid = False
    if not valid:
        raise ValueError("audio data does not match a supported " + extension.lstrip(".").upper() + " recording")


def audio_length(path) -> float | None:
    """Seconds, or None when it can't be measured: a recording is never refused for that."""
    try:
        import transcriber
        return transcriber.probe(path)
    except Exception:
        return None
