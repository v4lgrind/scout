import errno
import os
from dataclasses import dataclass, field

from scout import downloader as downloader_module
from scout import downloads
from scout.db import kv_get
from scout.downloader import PASS_KEY, Downloader, Folders
from scout.listenbrainz import RecordingInfo
from scout.slskd import SlskdError, SlskdFile, Transfer


def add_run(conn, run_id=1, tracks=(("Blur", "Song 2"),)):
    conn.execute("INSERT INTO runs (id, trigger, started_at, status) VALUES (?, 'manual', 1, 'success')", (run_id,))
    for artist, title in tracks:
        conn.execute(
            "INSERT INTO suggestions (run_id, category, seed, artist_name, artist_mbid, title, "
            "recording_mbid, reason, confidence, source) VALUES (?, 'new', 'S', ?, 'art', ?, ?, 'r', 'high', 'llm')",
            (run_id, artist, title, f"rec-{title}"),
        )
    conn.commit()
    downloads.queue(conn, run_id, now_ts=0)


def offer(user, path, size=100, length=121):
    return SlskdFile(user, path, size, path.rsplit(".", 1)[-1], None, length, False, True, 0, 1000)


@dataclass
class FakeSlskd:
    """Plays slskd: each transfer follows a script of states; a finished one drops the file in incoming."""

    incoming: object
    offers: dict = field(default_factory=dict)       # search text -> files
    scripts: dict = field(default_factory=dict)      # username -> list of (state, bytes)
    enqueued: list = field(default_factory=list)
    destinations: dict = field(default_factory=dict)  # transfer id -> (remote file, folder asked for)
    removed: list = field(default_factory=list)
    fail_search: bool = False
    search_failures: int = 0  # the next searches that fail as if slskd were down
    enqueue_failures: int = 0

    def search(self, text):
        if self.fail_search or self.search_failures:
            self.search_failures = max(0, self.search_failures - 1)
            raise SlskdError("slskd down")
        return self.offers.get(text, [])

    def enqueue(self, username, filename, size, destination):
        if self.enqueue_failures:
            self.enqueue_failures -= 1
            raise SlskdError("slskd answered 503", 503)
        self.enqueued.append((username, filename))
        transfer_id = f"t-{username}" if len(self.enqueued) == 1 else f"t-{username}-{len(self.enqueued)}"
        self.destinations[transfer_id] = (filename, destination)
        return transfer_id

    def transfer(self, username, transfer_id):
        script = self.scripts.get(username, [("Completed, Succeeded", 100)])
        state, done = script.pop(0) if len(script) > 1 else script[0]
        if state == "Completed, Succeeded":
            filename, folder = self.destinations.get(transfer_id) or next(
                (f, f.split("\\")[-2]) for u, f in self.enqueued if u == username)
            target = self.incoming / folder / filename.split("\\")[-1]
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                target.write_bytes(b"x" * 100)
        return Transfer(transfer_id, state, done)

    def remove(self, username, transfer_id):
        self.removed.append(username)


class FakeLB:
    def __init__(self, info=None):
        self.info = info or {}

    def recording_info(self, mbids):
        return {m: self.info.get(m, RecordingInfo(121, "Blur")) for m in mbids}


class Clock:
    def __init__(self):
        self.t = 1000

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


def make(conn, tmp_path, slskd=None, lb=None, tags=None):
    folders = Folders(incoming=tmp_path / "slskd", discoveries=tmp_path / "discoveries")
    folders.incoming.mkdir()
    slskd = slskd or FakeSlskd(folders.incoming)
    clock = Clock()
    written = [] if tags is None else tags
    downloader = Downloader(conn, slskd, lb or FakeLB(), folders, now=clock.now, sleep=clock.sleep,
                            tag=lambda path, **kw: written.append((path, kw)))
    return downloader, slskd, clock, folders, written


SONG2 = "@@a\\Music\\Blur\\Blur\\02 - Song 2.flac"


def only(conn):
    return conn.execute(
        "SELECT status, attempts, path, error FROM downloads ORDER BY suggestion_id").fetchall()


def test_found_track_is_downloaded_moved_tagged_and_cleared_from_slskd(conn, tmp_path):
    add_run(conn)
    downloader, slskd, _clock, folders, written = make(conn, tmp_path)
    slskd.offers["blur song 2"] = [offer("alice", SONG2)]
    slskd.scripts["alice"] = [("Queued, Remotely", 0), ("InProgress", 50), ("Completed, Succeeded", 100)]

    assert downloader.run_pass(1, pass_no=1) == {"done": 1}

    dest = folders.discoveries / "Blur" / "Blur" / "02 - Song 2.flac"
    (status, attempts, path, error), = only(conn)
    assert (status, attempts, path, error) == ("done", 1, str(dest), None)
    assert dest.exists() and not list(folders.incoming.rglob("*.flac"))
    assert slskd.removed == ["alice"]
    assert written == [(dest, {"artist": "Blur", "title": "Song 2", "album": "Blur",
                                    "recording_mbid": "rec-Song 2", "artist_mbid": "art",
                                    "album_artist": None, "year": None, "release_mbid": None,
                                    "release_group_mbid": None, "cover": written[0][1]["cover"]})]
    assert kv_get(conn, PASS_KEY) is None


def test_no_matching_file_marks_the_track_missing(conn, tmp_path):
    add_run(conn)
    downloader, slskd, *_ = make(conn, tmp_path)
    slskd.offers["blur song 2"] = [offer("alice", "@@a\\Blur\\Parklife.flac")]
    assert downloader.run_pass(1, pass_no=1) == {"missing": 1}
    assert only(conn)[0]["error"] == "no matching file on Soulseek"


def test_failed_transfers_move_to_the_next_peer_then_give_up_after_three(conn, tmp_path):
    add_run(conn)
    downloader, slskd, *_ = make(conn, tmp_path)
    slskd.offers["blur song 2"] = [offer(u, SONG2.replace("@@a", f"@@{u}")) for u in ("a", "b", "c", "d")]
    for user in "abcd":
        slskd.scripts[user] = [("Completed, Rejected", 0)]

    assert downloader.run_pass(1, pass_no=1) == {"missing": 1}
    assert [u for u, _ in slskd.enqueued] == ["a", "b", "c"]
    assert only(conn)[0]["attempts"] == 3


def test_second_peer_succeeds_after_the_first_fails(conn, tmp_path):
    add_run(conn)
    downloader, slskd, *_ = make(conn, tmp_path)
    slskd.offers["blur song 2"] = [offer("a", SONG2), offer("b", SONG2.replace("@@a", "@@b"))]
    slskd.scripts["a"] = [("Completed, Errored", 0)]
    assert downloader.run_pass(1, pass_no=1) == {"done": 1}
    assert slskd.removed == ["a", "b"]


def test_download_without_progress_for_15_minutes_is_cancelled(conn, tmp_path):
    add_run(conn)
    downloader, slskd, *_ = make(conn, tmp_path)
    slskd.offers["blur song 2"] = [offer("slow", SONG2), offer("b", SONG2.replace("@@a", "@@b"))]
    slskd.scripts["slow"] = [("Queued, Remotely", 0)]

    assert downloader.run_pass(1, pass_no=1) == {"done": 1}
    assert slskd.removed[0] == "slow" and [u for u, _ in slskd.enqueued] == ["slow", "b"]


def test_pass_stops_after_two_hours_and_cancels_what_still_runs(conn, tmp_path):
    add_run(conn)
    downloader, slskd, clock, *_ = make(conn, tmp_path)
    slskd.offers["blur song 2"] = [offer("a", SONG2)]
    progress = iter(range(1, 10_000))
    slskd.transfer = lambda u, t: Transfer(t, "InProgress", next(progress))  # creeps forward, never ends

    assert downloader.run_pass(1, pass_no=1) == {"missing": 1}
    assert only(conn)[0]["error"] == "time limit reached"
    assert slskd.removed == ["a"]
    assert 7200 <= clock.t - 1000 < 7200 + 120


def test_a_restarted_pass_keeps_its_original_start(conn, tmp_path):
    add_run(conn)
    downloader, slskd, clock, *_ = make(conn, tmp_path)
    conn.execute("INSERT INTO kv (key, value) VALUES (?, ?)", (PASS_KEY, '{"run_id": 1, "pass_no": 1, "started_at": -6200}'))
    conn.commit()
    slskd.offers["blur song 2"] = [offer("a", SONG2)]
    progress = iter(range(1, 10_000))
    slskd.transfer = lambda u, t: Transfer(t, "InProgress", next(progress))

    downloader.run_pass(1, pass_no=1)
    assert clock.t - 1000 < 300  # 7200 s from -6200 ends right after 1000


def test_other_runs_are_left_alone(conn, tmp_path):
    add_run(conn, 1)
    add_run(conn, 2, tracks=(("Pulp", "Common People"),))
    downloader, slskd, *_ = make(conn, tmp_path)
    slskd.offers["blur song 2"] = [offer("a", SONG2)]
    assert downloader.run_pass(1, pass_no=1) == {"done": 1}
    assert downloads.summary(conn, 2) == {"pending": 1}


def test_slskd_down_during_search_marks_missing_with_the_reason(conn, tmp_path):
    add_run(conn)
    downloader, slskd, *_ = make(conn, tmp_path)
    slskd.fail_search = True
    assert downloader.run_pass(1, pass_no=1) == {"missing": 1}
    assert only(conn)[0]["error"] == "slskd: slskd down"


def test_started_over_during_a_pass_leaves_the_file_and_cancels_the_transfer(conn, tmp_path):
    add_run(conn)
    downloader, slskd, _clock, folders, _ = make(conn, tmp_path)
    slskd.offers["blur song 2"] = [offer("a", SONG2)]
    finished = FakeSlskd.transfer

    def reset_then_succeed(username, transfer_id):
        conn.execute("DELETE FROM downloads")
        conn.commit()
        return finished(slskd, username, transfer_id)

    slskd.transfer = reset_then_succeed
    assert downloader.run_pass(1, pass_no=1) == {}
    assert not folders.discoveries.exists()
    assert list(folders.incoming.rglob("*.flac")) and slskd.removed == ["a"]


def test_file_renamed_by_slskd_is_found_by_its_size_and_name(conn, tmp_path):
    add_run(conn)
    downloader, slskd, _clock, folders, _ = make(conn, tmp_path)
    slskd.offers["blur song 2"] = [offer("a", SONG2, size=7)]

    def finished_under_another_name(username, transfer_id):
        other = folders.incoming / "elsewhere"
        other.mkdir(exist_ok=True)
        (other / "Other song.flac").write_bytes(b"x" * 7)  # same size, another track
        (other / "02 - Song 2_639000000.flac").write_bytes(b"x" * 7)
        return Transfer(transfer_id, "Completed, Succeeded", 7)

    slskd.transfer = finished_under_another_name
    assert downloader.run_pass(1, pass_no=1) == {"done": 1}
    assert (folders.discoveries / "Blur" / "Blur" / "02 - Song 2_639000000.flac").exists()
    assert (folders.incoming / "elsewhere" / "Other song.flac").exists()


def test_an_older_file_with_the_same_name_is_not_taken(conn, tmp_path):
    add_run(conn)
    downloader, slskd, _clock, folders, _ = make(conn, tmp_path)
    slskd.offers["blur song 2"] = [offer("a", SONG2)]
    old = folders.incoming / "Blur" / "02 - Song 2.flac"
    old.parent.mkdir()
    old.write_bytes(b"x" * 100)
    os.utime(old, (10, 10))  # long before the download started (clock at 1000)
    slskd.transfer = lambda u, t: Transfer(t, "Completed, Succeeded", 100)

    downloader.run_pass(1, pass_no=1)
    assert old.exists() and not folders.discoveries.exists()


def test_finished_file_not_there_yet_is_waited_for_then_the_next_peer_is_tried(conn, tmp_path):
    add_run(conn)
    downloader, slskd, clock, *_ = make(conn, tmp_path)
    slskd.offers["blur song 2"] = [offer("a", SONG2), offer("b", SONG2.replace("@@a", "@@b"))]
    real = slskd.transfer

    def a_never_arrives(username, transfer_id):
        if username == "a":
            return Transfer(transfer_id, "Completed, Succeeded", 100)
        return real(username, transfer_id)

    slskd.transfer = a_never_arrives
    assert downloader.run_pass(1, pass_no=1) == {"done": 1}
    assert clock.t - 1000 >= 300 and slskd.removed == ["a", "b"]


def test_slskd_briefly_down_is_tried_again_without_using_attempts(conn, tmp_path):
    add_run(conn)
    downloader, slskd, *_ = make(conn, tmp_path)
    slskd.offers["blur song 2"] = [offer("a", SONG2)]
    slskd.search_failures = 2
    slskd.enqueue_failures = 1
    assert downloader.run_pass(1, pass_no=1) == {"done": 1}
    assert only(conn)[0]["attempts"] == 1


def test_a_finished_transfer_is_filed_even_after_the_time_limit(conn, tmp_path):
    add_run(conn)
    downloader, slskd, _clock, _folders, _ = make(conn, tmp_path)
    (row,) = downloads.unfinished(conn)
    downloads.update(conn, row.suggestion_id, 0, status="downloading", username="a", filename=SONG2,
                     size=100, transfer_id="t-a", started_at=0, progress_at=0, bytes=0, attempts=1)
    slskd.enqueued.append(("a", SONG2))
    conn.execute("INSERT INTO kv (key, value) VALUES (?, ?)", (PASS_KEY, '{"run_id": 1, "pass_no": 1, "started_at": -9000}'))
    conn.commit()
    assert downloader.run_pass(1, pass_no=1) == {"done": 1}


def test_restart_after_the_move_keeps_the_filed_track_and_tags_it(conn, tmp_path):
    add_run(conn)
    downloader, slskd, _clock, folders, written = make(conn, tmp_path)
    filed = folders.discoveries / "Blur" / "Blur" / "02 - Song 2.flac"
    filed.parent.mkdir(parents=True)
    filed.write_bytes(b"x")
    (row,) = downloads.unfinished(conn)
    downloads.update(conn, row.suggestion_id, 0, status="downloading", username="a", filename=SONG2,
                     size=100, transfer_id="t-a", path=str(filed), attempts=1)
    assert downloader.run_pass(1, pass_no=1) == {"done": 1}
    assert slskd.removed == ["a"] and list(folders.discoveries.rglob("*.flac")) == [filed]
    assert [path for path, _ in written] == [filed]


def test_a_failed_move_marks_the_track_missing_and_goes_on(conn, tmp_path, monkeypatch):
    add_run(conn, tracks=(("Blur", "Song 2"), ("Blur", "Parklife")))
    downloader, slskd, *_ = make(conn, tmp_path)
    slskd.offers["blur song 2"] = [offer("a", SONG2)]
    slskd.offers["blur parklife"] = [offer("b", "@@b\\Blur\\Parklife.flac")]

    def disk_full(source, target):
        if "Song 2" in source.name:
            raise OSError(28, "No space left on device")
        target.parent.mkdir(parents=True, exist_ok=True)
        source.rename(target)

    monkeypatch.setattr(downloader_module, "_move", disk_full)
    assert downloader.run_pass(1, pass_no=1) == {"done": 1, "missing": 1}
    assert "No space left" in only(conn)[0]["error"]


def test_move_across_disks_copies_without_leaving_partial_files(tmp_path, monkeypatch):
    source = tmp_path / "in" / "a.flac"
    source.parent.mkdir()
    source.write_bytes(b"audio")

    def cross_device(src, dst):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(downloader_module.os, "rename", cross_device)
    target = tmp_path / "out" / "x" / "a.flac"
    downloader_module._move(source, target)
    assert target.read_bytes() == b"audio" and not source.exists()
    assert [p.name for p in target.parent.iterdir()] == ["a.flac"]


def test_long_and_non_latin_names_keep_their_extension_within_255_bytes():
    name = downloader_module.safe_file_name("日本語の曲" * 40 + ".flac")
    assert name.endswith(".flac") and len(name.encode()) <= 200


def test_disc_folders_fall_back_to_the_album_folder():
    assert downloader_module._album_folder("@@u\\Music\\Blur - 13\\CD1\\01 Tender.flac") == "Blur - 13"


def test_existing_destination_is_not_overwritten(conn, tmp_path):
    add_run(conn)
    downloader, slskd, _clock, folders, _ = make(conn, tmp_path)
    slskd.offers["blur song 2"] = [offer("a", SONG2)]
    taken = folders.discoveries / "Blur" / "Blur" / "02 - Song 2.flac"
    taken.parent.mkdir(parents=True)
    taken.write_bytes(b"older")
    downloader.run_pass(1, pass_no=1)
    assert taken.read_bytes() == b"older"
    assert (taken.parent / "02 - Song 2 (2).flac").exists()


def test_unsafe_names_become_safe_folders(conn, tmp_path):
    add_run(conn, tracks=(("AC/DC", "Thunderstruck"),))
    info = FakeLB({"rec-Thunderstruck": RecordingInfo(292, "../The Razors Edge")})
    downloader, slskd, _clock, folders, _ = make(conn, tmp_path, lb=info)
    slskd.offers["ac dc thunderstruck"] = [offer("a", "@@a\\AC-DC\\Razors\\Thunderstruck.flac", length=292)]
    downloader.run_pass(1, pass_no=1)
    (path,) = list(folders.discoveries.rglob("*.flac"))
    assert path.relative_to(folders.discoveries).parts == ("AC_DC", "_The Razors Edge", "Thunderstruck.flac")


def test_move_across_disks_keeps_the_copy_when_slskd_folder_is_read_only(tmp_path, monkeypatch):
    source = tmp_path / "in" / "a.flac"
    source.parent.mkdir()
    source.write_bytes(b"audio")
    monkeypatch.setattr(downloader_module.os, "rename", lambda s, d: (_ for _ in ()).throw(OSError(errno.EXDEV, "x")))
    real_unlink = type(source).unlink

    def read_only(self, missing_ok=False):
        if self == source:
            raise PermissionError("read-only")
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(type(source), "unlink", read_only)
    target = tmp_path / "out" / "a.flac"
    downloader_module._move(source, target)
    assert target.read_bytes() == b"audio"


def test_each_download_lands_in_its_own_folder_which_is_removed_after_filing(conn, tmp_path):
    add_run(conn, tracks=(("Blur", "Song 2"), ("Blur", "Song 2 ")))  # two tracks, same remote file name
    downloader, slskd, _clock, folders, _ = make(conn, tmp_path)
    slskd.offers["blur song 2"] = [offer("a", SONG2), offer("b", SONG2.replace("@@a", "@@b"))]
    elsewhere = folders.incoming / "Blur" / "02 - Song 2.flac"  # same name and size, not Scout's
    elsewhere.parent.mkdir()
    elsewhere.write_bytes(b"x" * 100)

    assert downloader.run_pass(1, pass_no=1) == {"done": 2}
    assert sorted(folder for _file, folder in slskd.destinations.values()) == ["scout/1-1", "scout/2-1"]
    assert elsewhere.exists() and not (folders.incoming / "scout" / "1-1").exists()
    assert len(list(folders.discoveries.rglob("*.flac"))) == 2
