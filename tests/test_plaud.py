import datetime as dt
import json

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
        returncode, stdout, stderr = code, "", "x [RATE_LIMITED] https://example.test/?sig=SECRET"

    monkeypatch.setattr(plaud.shutil, "which", lambda name: "plaud.cmd")
    monkeypatch.setattr(plaud.subprocess, "run", lambda cmd, **kw: Done)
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
