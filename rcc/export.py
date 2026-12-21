"""Export a recording's transcript to SRT, TXT or DOCX. Pure stdlib + python-docx."""
from __future__ import annotations


def _srt_stamp(seconds: float) -> str:
    total_ms = round(max(0.0, float(seconds)) * 1000)
    whole_seconds, milliseconds = divmod(total_ms, 1000)
    hours, remainder = divmod(whole_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{milliseconds:03d}"


def _spk(s: dict) -> str:
    return f"{s['speaker']}: " if s.get("speaker") else ""


def to_srt(segments: list[dict]) -> str:
    blocks = []
    for i, s in enumerate(segments, 1):
        blocks.append(f"{i}\n{_srt_stamp(s['start'])} --> {_srt_stamp(s['end'])}\n{_spk(s)}{s['text']}\n")
    return "\n".join(blocks)


def to_txt(rec: dict, segments: list[dict]) -> str:
    lines = [
        f"Recording: {rec['filename']}",
        f"Status: {rec['status']}  (unverified machine transcript — review against the audio)",
        "",
    ]
    for s in segments:
        total_cs = round(max(0.0, float(s['start'])) * 100)
        whole_seconds, centiseconds = divmod(total_cs, 100)
        minutes, seconds = divmod(whole_seconds, 60)
        stamp = f"[{minutes:02d}:{seconds:02d}.{centiseconds:02d}]"
        lines.append(f"{stamp} {_spk(s)}{s['text']}")
    return "\n".join(lines) + "\n"


def to_docx_bytes(rec: dict, segments: list[dict]) -> bytes:
    import io

    import docx

    doc = docx.Document()
    doc.add_heading(f"Transcript — {rec['filename']}", level=1)
    doc.add_paragraph("Unverified machine transcript (local Whisper). Review against the audio.")
    for s in segments:
        p = doc.add_paragraph()
        p.add_run(f"[{s['start']:.1f}s] ").bold = True
        if s.get("speaker"):
            p.add_run(f"{s['speaker']}: ").bold = True
        p.add_run(s["text"])
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


FORMATS = {"srt": "text/plain", "txt": "text/plain", "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}


def render(fmt: str, rec: dict, segments: list[dict]):
    if fmt == "srt":
        return to_srt(segments).encode("utf-8"), FORMATS["srt"]
    if fmt == "txt":
        return to_txt(rec, segments).encode("utf-8"), FORMATS["txt"]
    if fmt == "docx":
        return to_docx_bytes(rec, segments), FORMATS["docx"]
    raise ValueError(f"unknown format: {fmt} (choose srt, txt or docx)")
