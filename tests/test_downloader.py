from dataclasses import dataclass, field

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
    removed: list = field(default_factory=list)
    fail_search: bool = False

    def search(self, text):
        if self.fail_search:
            raise SlskdError("slskd down")
        return self.offers.get(text, [])

    def enqueue(self, username, filename, size):
        self.enqueued.append((username, filename))
        return f"t-{username}"

    def transfer(self, username, transfer_id):
        script = self.scripts.get(username, [("Completed, Succeeded", 100)])
        state, done = script.pop(0) if len(script) > 1 else script[0]
        if state == "Completed, Succeeded":
            filename = next(f for u, f in self.enqueued if u == username)
            target = self.incoming / filename.split("\\")[-2] / filename.split("\\")[-1]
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
                                    "recording_mbid": "rec-Song 2", "artist_mbid": "art"})]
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


def test_started_over_during_a_pass_does_not_crash(conn, tmp_path):
    add_run(conn)
    downloader, slskd, *_ = make(conn, tmp_path)
    slskd.offers["blur song 2"] = [offer("a", SONG2)]

    def reset_then_succeed(username, transfer_id):
        conn.execute("DELETE FROM downloads")
        conn.commit()
        return Transfer(transfer_id, "Completed, Succeeded", 100)

    slskd.transfer = reset_then_succeed
    assert downloader.run_pass(1, pass_no=1) == {}


def test_file_renamed_by_slskd_is_found_by_its_size(conn, tmp_path):
    add_run(conn)
    downloader, slskd, _clock, folders, _ = make(conn, tmp_path)
    slskd.offers["blur song 2"] = [offer("a", SONG2, size=7)]

    def finished_under_another_name(username, transfer_id):
        renamed = folders.incoming / "Blur" / "02 - Song 2_639000000.flac"
        renamed.parent.mkdir(parents=True, exist_ok=True)
        renamed.write_bytes(b"x" * 7)
        return Transfer(transfer_id, "Completed, Succeeded", 7)

    slskd.transfer = finished_under_another_name
    assert downloader.run_pass(1, pass_no=1) == {"done": 1}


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
