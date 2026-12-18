"""Export a recording's transcript to SRT, TXT or DOCX. Pure stdlib + python-docx."""
from __future__ import annotations


def _srt_stamp(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = seconds % 60
    return f"{h:02d}:{m:02d}:{s:06.3f}".replace(".", ",")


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
        stamp = f"[{int(s['start'] // 60):02d}:{s['start'] % 60:05.2f}]"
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
