import datetime as dt

import pytest

import rcc.plaud as plaud
from rcc.storage import Store
from audio_fixtures import wav_bytes

A, B, OLD = "a" * 32, "b" * 32, "c" * 32


def listing(rows, page=1):
    """What Plaud's tool 0.3.21 prints for `plaud files`."""
    body = "".join(f"  {i.ljust(34)}  {n.ljust(36)}  {d.ljust(12)}  {t}\n" for i, n, d, t in rows)
    return (f"\nFiles on this page: {len(rows)}\n\n  {'ID'.ljust(34)}  {'NAME'.ljust(36)}  {'DATE'.ljust(12)}  DURATION\n"
            f"  {chr(0x2500) * 98}\n{body}\nPage {page}\n")


ROWS = [(A, "Walk: part 1/2 on 2026-12-20", "2026-12-24", "5m30s"), (B, "", "2026-12-24", "45s"),
        (OLD, "Old one", "2026-12-01", "1h05m")]


class Fake:
    def __init__(self, rows=ROWS):
        self.rows, self.no_sound, self.calls = rows, set(), []

    def __call__(self, *args):
        self.calls.append(args)
        if args[0] == "files":
            return listing(self.rows)
        if args[1] in self.no_sound:
            return "Audio not available for this recording.\n"
        return f"\nAudio Download URL:\n\nhttps://example.test/{args[1]}?sig=SECRET\n\nNote: This URL expires in 24 hours.\n\n"


def download(url, part):
    part.write_bytes(wav_bytes(ord(url.split("/")[-1][0])))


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
    kw = {"download": download, **kw}
    return plaud.one_pass(*place, "2026-12-24", kw.pop("transcriber", words), run=run, **kw)


def texts(out):
    return sorted(p.name for p in out.iterdir() if p.name != plaud.STATUS)


def test_new_recordings_become_text_files_once_and_old_ones_are_left_alone(place):
    store, inbox, out = place
    run = Fake()
    assert go(place, run) == []
    assert texts(out) == [f"2026-12-24 - Recording [{B}].txt",
                          f"2026-12-24 - Walk- part 1-2 on 2026-12-20 [{A}].txt"]
    assert "a thought about the river" in (out / texts(out)[0]).read_text(encoding="utf-8")
    assert "Everything found so far is transcribed" in (out / plaud.STATUS).read_text(encoding="utf-8")
    run.calls.clear()
    assert go(place, run) == []
    assert [c[0] for c in run.calls] == ["files"]  # nothing fetched twice
    assert len(texts(out)) == 2


def test_a_recording_named_by_its_time_keeps_that_name_and_can_be_found_by_topic(place):
    store, inbox, out = place
    go(place, Fake([(A, "2026-12-24 19:47:34", "2026-12-24", "25m4s")]))
    assert texts(out) == [f"2026-12-24 19-47-34 [{A}].txt"]
    listing_text = (out / plaud.STATUS).read_text(encoding="utf-8")
    assert f"2026-12-24 19-47-34 [{A}].txt" in listing_text and "a thought about the river" in listing_text
    # Plaud gives it a title later: still the same recording, not a second copy.
    go(place, Fake([(A, "12-24 Planning Session: Website", "2026-12-24", "25m4s")]))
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
    assert {c[0] for c in run.calls} == {"files", "audio"}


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
    problems = go(place, Fake(), download=lambda u, p: p.write_bytes(wav_bytes()[:-10]))
    assert len(problems) == 2 and "SECRET" not in str(problems)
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


def test_an_unknown_list_is_refused_instead_of_read_as_empty():
    with pytest.raises(RuntimeError, match="does not know"):
        plaud.list_recordings("2026-12-24", lambda *a: "Files on this page: 2\n\n  something else\n")


def test_every_page_is_read_until_the_day_is_passed(monkeypatch):
    monkeypatch.setattr(plaud, "PAGE", 2)
    pages = {"1": [(A, "one", "2026-12-26", "1s"), (B, "two", "2026-12-25", "1s")],
             "2": [("d" * 32, "three", "2026-12-24", "1s"), (OLD, "old", "2026-12-01", "1s")],
             "3": [("e" * 32, "older", "2026-11-01", "1s"), ("f" * 32, "older", "2026-11-01", "1s")]}
    asked = []

    def run(*args):
        asked.append(args[2])
        return listing(pages[args[2]])

    assert [r["name"] for r in plaud.list_recordings("2026-12-24", run)] == ["one", "two", "three"]
    assert asked == ["1", "2", "3"]


def test_status_is_rewritten_only_when_something_changed(tmp_path):
    plaud.write_status(tmp_path, [], [], dt.datetime(2026, 12, 24, 19, 5))
    first = (tmp_path / plaud.STATUS).stat().st_mtime_ns
    plaud.write_status(tmp_path, [], [], dt.datetime(2026, 12, 24, 19, 55))
    assert (tmp_path / plaud.STATUS).stat().st_mtime_ns == first
    plaud.write_status(tmp_path, [], [], dt.datetime(2026, 12, 24, 20, 5))
    assert "after 20:00" in (tmp_path / plaud.STATUS).read_text(encoding="utf-8")


def test_the_tool_is_run_with_the_sign_in_that_gives_sound(tmp_path, monkeypatch):
    seen = {}

    class Done:
        returncode, stdout, stderr = 2, "", ""

    def fake_run(cmd, **kw):
        seen.update(cmd=cmd, env=kw["env"])
        return Done

    monkeypatch.setattr(plaud.shutil, "which", lambda name: "plaud.cmd")
    monkeypatch.setattr(plaud.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="sign-in"):
        plaud.run_plaud("files")
    assert seen["cmd"] == ["plaud.cmd", "files"] and seen["env"]["PLAUD_AUTH_MODE"] == "portal"


def test_it_will_not_start_where_transcription_is_missing(place, monkeypatch):
    store, inbox, out = place
    import rcc.transcribe
    monkeypatch.setattr(rcc.transcribe, "model_ready", lambda: True)
    monkeypatch.setattr(plaud.importlib.util, "find_spec", lambda name: None)
    with pytest.raises(RuntimeError, match="not installed"):
        plaud.follow(store, inbox, out, "2026-12-24", once=True)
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
    gone = out / f"2026-12-24 - Recording [{B}].txt"
    gone.unlink()
    assert go(place, Fake()) == []
    assert not gone.exists() and len(texts(out)) == 1
    assert B not in (out / plaud.STATUS).read_text(encoding="utf-8")


def test_the_same_sound_twice_is_said(place):
    store, inbox, out = place
    go(place, Fake(ROWS[:2]), download=lambda u, p: p.write_bytes(wav_bytes(5)))
    assert len(texts(out)) == 1
    assert "the same sound as another recording" in (out / plaud.STATUS).read_text(encoding="utf-8")
