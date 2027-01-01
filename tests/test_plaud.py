import datetime as dt
import hashlib
import json
import sys

import pytest

import rcc.plaud as plaud
from rcc.storage import Store
from audio_fixtures import wav_bytes

A, B, OLD = "a" * 32, "b" * 32, "c" * 32


def ms(day, clock="19:47:34"):
    return int(dt.datetime.fromisoformat(f"{day}T{clock}").timestamp() * 1000)


def listing(rows, after=None):
    """The parts used of what Plaud's tool 0.3.21 prints for `plaud recordings list --json`."""
    return json.dumps({"recordings": [{"file_id": i, "name": n, "created_at_ms": ms(d)} for i, n, d in rows],
                       "next_cursor": after})


SINCE = dt.datetime(2026, 12, 24)
ROWS = [(A, "Walk: part 1/2 on 2026-12-20", "2026-12-25"), (B, "", "2026-12-24"), (OLD, "Old one", "2026-12-01")]


class Fake:
    def __init__(self, rows=ROWS, cut=None):
        self.rows, self.cut, self.no_sound, self.calls = rows, cut, set(), []

    def __call__(self, *args):
        self.calls.append(args)
        if args[1] == "list":
            return listing(self.rows)
        if args[2] in self.no_sound:
            raise RuntimeError("Plaud's tool stopped: NOT_FOUND")
        with open(args[args.index("--output") + 1], "xb") as f:
            f.write(wav_bytes(ord(args[2][0]))[:self.cut])
        return "{}"


@pytest.fixture
def place(tmp_path, monkeypatch):
    monkeypatch.setattr(plaud, "SETTLE", 0)
    monkeypatch.setattr(plaud, "LOCK_WAITS", (0, 0), raising=False)
    inbox, out = tmp_path / "sound", tmp_path / "text"
    inbox.mkdir(), out.mkdir()
    store = Store(tmp_path / "db.sqlite")
    yield store, inbox, out
    store.close()


def words(path, threads):
    return [{"start": 0.0, "end": 1.0, "text": "a thought about the river"}]


def go(place, run, **kw):
    return plaud.one_pass(*place, SINCE, kw.pop("transcriber", words), run=run, **kw)


def texts(out):
    return sorted(p.name for p in out.iterdir() if p.name != plaud.STATUS)


def test_new_recordings_become_text_files_once_and_old_ones_are_left_alone(place):
    store, inbox, out = place
    run = Fake()
    assert go(place, run) == []
    assert texts(out) == [f"2026-12-24 19-47-34 [{B}].txt",
                          f"2026-12-25 19-47-34 - Walk- part 1-2 on 2026-12-20 [{A}].txt"]
    assert "a thought about the river" in (out / texts(out)[0]).read_text(encoding="utf-8")
    assert "Everything found so far is transcribed" in (out / plaud.STATUS).read_text(encoding="utf-8")
    run.calls.clear()
    assert go(place, run) == []
    assert [c[1] for c in run.calls] == ["list"]  # nothing fetched twice
    assert len(texts(out)) == 2


def test_a_marker_without_its_sound_is_not_a_recording(place):
    """The nine reviews, December 29, 2026: the sound was gone, its ".filed" note was still there, and it was never fetched again."""
    store, inbox, out = place
    run = Fake()
    go(place, run)
    before = {p.name: p.read_bytes() for p in inbox.iterdir()}
    sound = next(p for p in inbox.iterdir() if p.suffix == ".wav" and A in p.name)
    assert sound.with_suffix(".filed").exists()
    for lost in (sound.unlink, lambda: sound.write_bytes(b"")):  # gone, or only its name is left
        lost()
        run.calls.clear()
        heard = []
        assert go(place, run, transcriber=lambda *a: heard.append(a) or words(*a)) == []
        assert [c[2] for c in run.calls if c[1] == "get"] == [A]  # only the missing one
        assert {p.name: p.read_bytes() for p in inbox.iterdir()} == before
        assert heard == [] and len(texts(out)) == 2  # the text it already has is kept, not made again


def test_a_recording_named_by_its_time_keeps_that_name_and_can_be_found_by_topic(place):
    store, inbox, out = place
    go(place, Fake([(A, "2026-12-24 19:47:34", "2026-12-24")]))
    assert texts(out) == [f"2026-12-24 19-47-34 [{A}].txt"]
    listing_text = (out / plaud.STATUS).read_text(encoding="utf-8")
    assert f"2026-12-24 19-47-34 [{A}].txt" in listing_text and "a thought about the river" in listing_text
    # Plaud gives it a title later: still the same recording, not a second copy.
    go(place, Fake([(A, "12-24 Planning Session: Website", "2026-12-24")]))
    assert len(texts(out)) == 1


def test_a_finished_one_is_filed_before_the_next_one_starts(place):
    store, inbox, out = place
    seen = []

    def slow(path, threads):
        seen.append((texts(out), (out / plaud.STATUS).read_text(encoding="utf-8")))
        return words(path, threads)

    go(place, Fake(), transcriber=slow)
    assert [len(files) for files, _ in seen] == [0, 1]
    assert "Being transcribed now" in seen[1][1] and "Everything found" not in seen[1][1]
    assert "Being transcribed now" not in (out / plaud.STATUS).read_text(encoding="utf-8")


def test_only_reading_commands_are_ever_sent_to_plaud(place):
    run = Fake()
    go(place, run)
    assert {c[:2] for c in run.calls} == {("recordings", "list"), ("recordings", "get")}


def test_a_recording_without_sound_waits_and_comes_in_later(place):
    store, inbox, out = place
    run = Fake()
    run.no_sound.add(A)
    problems = go(place, run)
    assert len(problems) == 1 and "tried again" in problems[0]
    assert len(texts(out)) == 1
    assert "Needs attention" in (out / plaud.STATUS).read_text(encoding="utf-8")
    run.no_sound.clear()
    assert go(place, run) == []
    assert len(texts(out)) == 2


def test_half_a_download_is_never_kept_or_transcribed(place):
    store, inbox, out = place
    problems = go(place, Fake(cut=-10))
    assert len(problems) == 2
    assert list(inbox.iterdir()) == [] and texts(out) == []


def test_a_failed_transcription_is_said_out_loud(place):
    store, inbox, out = place

    def broken(path, threads):
        raise RuntimeError("no")

    go(place, Fake(ROWS[:1]), transcriber=broken)
    assert texts(out) == []
    assert "could not be transcribed" in (out / plaud.STATUS).read_text(encoding="utf-8")
    assert len(list(inbox.iterdir())) == 1  # the sound is kept


def test_a_transcription_cut_off_by_a_shutdown_is_done_again(place):
    store, inbox, out = place

    def switched_off(path, threads):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        go(place, Fake(ROWS[:1]), transcriber=switched_off)
    assert store.list_recordings()[0]["status"] == "transcribing"
    plaud.resume_interrupted(store, inbox)
    assert go(place, Fake(ROWS[:1])) == []
    assert len(texts(out)) == 1


def test_signed_out_is_reported_and_sound_already_here_is_still_done(place):
    store, inbox, out = place
    (inbox / f"2026-12-24 - Here [{A}].wav").write_bytes(wav_bytes())

    def signed_out(*args):
        raise RuntimeError(plaud.SIGN_IN)

    assert go(place, signed_out) == [plaud.SIGN_IN]
    assert texts(out) == [f"2026-12-24 - Here [{A}].txt"]


@pytest.mark.parametrize("text", ["Files on this page: 2", '{"items": []}', "[]", listing([("../x", "n", "2026-12-24")])])
def test_an_unknown_list_is_refused_instead_of_read_as_empty(text):
    with pytest.raises(RuntimeError, match="does not know"):
        plaud.list_recordings(SINCE, lambda *a: text)


def test_every_page_is_read():
    pages = {None: listing([(A, "one", "2026-12-26"), (OLD, "old", "2026-12-01")], "next"), "next": listing([(B, "two", "2026-12-24")])}
    found = plaud.list_recordings(SINCE, lambda *a: pages[a[a.index("--cursor") + 1] if "--cursor" in a else None])
    assert [r["name"] for r in found] == ["one", "two"]


def test_status_is_rewritten_only_when_something_changed(tmp_path):
    plaud.write_status(tmp_path, [], [], dt.datetime(2026, 12, 24, 19, 5))
    first = (tmp_path / plaud.STATUS).stat().st_mtime_ns
    plaud.write_status(tmp_path, [], [], dt.datetime(2026, 12, 24, 19, 55))
    assert (tmp_path / plaud.STATUS).stat().st_mtime_ns == first
    plaud.write_status(tmp_path, [], [], dt.datetime(2026, 12, 24, 20, 5))
    assert "after 20:00" in (tmp_path / plaud.STATUS).read_text(encoding="utf-8")


@pytest.mark.parametrize("code, said", [(2, "sign-in"), (1, "stopped: RATE_LIMITED$")])
def test_what_went_wrong_is_said_without_private_details(monkeypatch, code, said):
    class Done:
        returncode = code

        def __init__(self, *_, **kw):
            pass

        def communicate(self, timeout=None):
            return "", "x [RATE_LIMITED] https://example.test/?sig=SECRET"

    monkeypatch.setattr(plaud.shutil, "which", lambda name: "plaud.cmd")
    monkeypatch.setattr(plaud.subprocess, "Popen", Done)
    with pytest.raises(RuntimeError, match=said):
        plaud.run_plaud("recordings", "list")


def test_it_will_not_start_where_transcription_is_missing(place, monkeypatch):
    store, inbox, out = place
    import rcc.transcribe
    monkeypatch.setattr(rcc.transcribe, "model_ready", lambda: True)
    monkeypatch.setattr(plaud.importlib.util, "find_spec", lambda name: None)
    with pytest.raises(RuntimeError, match="not installed"):
        plaud.follow(store, inbox, out, SINCE, once=True)
    assert store.list_recordings() == [] and list(out.iterdir()) == []


def held(monkeypatch, wanted, times):
    """Another program (Dropbox, Notepad) holds the wanted file: Windows refuses to write or replace it."""
    left, replace, write = [times], plaud.os.replace, plaud.Path.write_bytes

    def check(path):
        if wanted(plaud.Path(path).name) and left[0]:
            left[0] -= 1
            raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(plaud.os, "replace", lambda a, b: (check(b), replace(a, b))[1])
    monkeypatch.setattr(plaud.Path, "write_bytes", lambda self, data: (check(self), write(self, data))[1])


def test_a_held_start_file_never_costs_a_recording(place, monkeypatch):
    store, inbox, out = place
    held(monkeypatch, lambda n: n == plaud.STATUS, 6)  # longer than every wait, before and after the transcription
    assert any("tried again" in p for p in go(place, Fake(ROWS[:1])))
    assert [r["status"] for r in store.list_recordings()] == ["transcribed"] and len(texts(out)) == 1
    assert go(place, Fake(ROWS[:1])) == []
    assert "a thought about the river" in (out / plaud.STATUS).read_text(encoding="utf-8")


def test_a_held_transcript_is_saved_on_the_next_look_and_the_program_goes_on(place, monkeypatch):
    store, inbox, out = place
    held(monkeypatch, lambda n: n.endswith("].txt"), 6)
    assert any("could not be saved" in p for p in go(place, Fake()))
    assert go(place, Fake()) == []
    assert len(texts(out)) == 2 and not list(out.glob("*.part"))


def test_a_short_hold_is_waited_out(place, monkeypatch):
    held(monkeypatch, lambda n: n.endswith("].txt"), 1)
    assert go(place, Fake(ROWS[:1])) == [] and len(texts(place[2])) == 1


def test_a_transcript_jason_takes_out_stays_out(place):
    store, inbox, out = place
    go(place, Fake())
    gone = out / f"2026-12-24 19-47-34 [{B}].txt"
    gone.unlink()
    assert go(place, Fake()) == []
    assert not gone.exists() and len(texts(out)) == 1
    assert B not in (out / plaud.STATUS).read_text(encoding="utf-8")


_same = wav_bytes(5)


def test_the_same_sound_twice_is_said(place, monkeypatch):
    store, inbox, out = place
    monkeypatch.setattr(sys.modules[__name__], "wav_bytes", lambda n=5: _same)
    go(place, Fake(ROWS[:2]))
    assert len(texts(out)) == 1
    assert "the same sound as another recording" in (out / plaud.STATUS).read_text(encoding="utf-8")


@pytest.mark.parametrize("status, attention", [("failed", True), ("new", False)])
def test_the_same_sound_failed_in_the_portal_needs_attention(place, tmp_path, status, attention):
    store, inbox, out = place
    there = tmp_path / "portal.wav"
    there.write_bytes(wav_bytes(ord("a")))
    rec = store.add_recording("portal.wav", there, hashlib.sha256(there.read_bytes()).hexdigest())
    store.set_status(rec["id"], status)
    go(place, Fake(ROWS[:1]))
    said = (out / plaud.STATUS).read_text(encoding="utf-8")
    assert ("could not be transcribed there" in said) == attention and ("not transcribed there yet" in said) != attention
    assert "Everything found so far is transcribed" not in said  # it is not, whether it failed or still waits
