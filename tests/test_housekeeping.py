import json
from pathlib import Path

import pytest

from scout import housekeeping as hk
from scout.db import kv_get
from scout.models import LibTrack

DAY = 86400
NOW = 1_000_000_000.0


def touch(root: Path, rel: str, data: str = "x") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data)
    return path


def ages(mapping):
    """Arrival time from a {relative path suffix: age in days} map; unknown files are new."""

    def arrival(path: Path) -> float:
        for suffix, days in mapping.items():
            if str(path).endswith(suffix):
                return NOW - days * DAY
        return NOW

    return arrival


def fav(path: Path, item_id="old") -> LibTrack:
    return LibTrack("T", ("A",), str(path), None, True, item_id)


class FakeManagedLibrary:
    def __init__(self, tracks, after_refresh=None, fail=False):
        self.discoveries_path = ""
        self._tracks = tracks
        self._after = after_refresh
        self.fail = fail
        self.refreshed = 0
        self.favorited = []

    def tracks(self):
        if self.fail:
            raise RuntimeError("jellyfin down")
        return self._tracks

    def refresh(self):
        self.refreshed += 1
        if self._after is not None:
            self._tracks = self._after

    def set_favorite(self, item_id):
        self.favorited.append(item_id)


def plan_for(root, favorites=(), days=30, dest=None, arrival=None):
    return hk.plan(root, {str(p) for p in favorites}, NOW, days * DAY, dest, arrival or ages({}))


def test_plan_deletes_old_non_favorites_and_keeps_recent_ones(tmp_path):
    old = touch(tmp_path, "A/Album/01.flac")
    recent = touch(tmp_path, "B/Album/01.mp3")

    plan = plan_for(tmp_path, arrival=ages({"A/Album/01.flac": 31, "B/Album/01.mp3": 29}))

    assert plan.deletes == [str(old)]
    assert str(recent) not in plan.deletes
    assert plan.moves == []


def test_plan_ignores_non_audio_files(tmp_path):
    touch(tmp_path, "A/Album/cover.jpg")

    plan = plan_for(tmp_path, arrival=ages({"cover.jpg": 90}))

    assert plan.deletes == []


def test_plan_keeps_favorites_in_place_without_destination(tmp_path):
    liked = touch(tmp_path, "A/Album/01.flac")

    plan = plan_for(tmp_path, favorites=[liked], arrival=ages({"01.flac": 90}))

    assert plan.deletes == [] and plan.moves == []
    assert plan.favorites_kept == 1


def test_plan_moves_favorites_into_the_destination_reusing_an_artist_folder(tmp_path):
    root, dest = tmp_path / "disc", tmp_path / "music"
    liked = touch(root, "blur/Blur/02 Song 2.flac")
    (dest / "Blur").mkdir(parents=True)

    plan = plan_for(root, favorites=[liked], dest=dest)

    assert plan.moves == [(str(liked), str(dest / "Blur" / "Blur" / "02 Song 2.flac"))]


def test_plan_skips_a_favorite_whose_destination_exists(tmp_path):
    root, dest = tmp_path / "disc", tmp_path / "music"
    liked = touch(root, "A/Album/01.flac")
    touch(dest, "A/Album/01.flac")

    plan = plan_for(root, favorites=[liked], dest=dest)

    assert plan.moves == []
    assert plan.skipped == [(str(liked), "destination exists")]


def test_apply_moves_deletes_and_prunes_emptied_folders(tmp_path):
    root, dest = tmp_path / "disc", tmp_path / "music"
    liked = touch(root, "A/Album/01.flac")
    old = touch(root, "B/Album/01.flac")
    cover = touch(root, "B/Album/cover.jpg")
    plan = hk.Plan(moves=[(str(liked), str(dest / "A/Album/01.flac"))], deletes=[str(old)])

    errors = hk.apply(plan, root)

    assert errors == []
    assert (dest / "A/Album/01.flac").exists()
    assert not old.exists() and not cover.exists()
    assert not (root / "A").exists() and not (root / "B").exists()
    assert root.exists()


def test_apply_reports_a_failed_delete_and_continues(tmp_path):
    missing = str(tmp_path / "gone.flac")
    other = touch(tmp_path, "x.flac")

    errors = hk.apply(hk.Plan(deletes=[missing, str(other)]), tmp_path)

    assert len(errors) == 1 and "gone.flac" in errors[0]
    assert not other.exists()


def test_run_dry_run_changes_nothing_and_stores_the_report(conn, tmp_path):
    old = touch(tmp_path, "A/Album/01.flac")
    library = FakeManagedLibrary([])

    report = hk.run(conn, library, tmp_path, "dry_run", NOW, 30, None, arrival=ages({"01.flac": 40}))

    assert old.exists()
    assert report.deletes == [str(old)] and report.mode == "dry_run"
    assert library.refreshed == 0
    stored = json.loads(kv_get(conn, hk.REPORT_KEY))
    assert stored["deletes"] == ["A/Album/01.flac"] and stored["mode"] == "dry_run"


def test_run_on_moves_refreshes_and_restores_the_favorite(conn, tmp_path):
    root, dest = tmp_path / "disc", tmp_path / "music"
    liked = touch(root, "A/Album/01.flac")
    moved = dest / "A/Album/01.flac"
    library = FakeManagedLibrary(
        [fav(liked)], after_refresh=[LibTrack("T", ("A",), str(moved), None, False, "new-id")]
    )

    report = hk.run(conn, library, root, "on", NOW, 30, dest, sleep=lambda s: None)

    assert moved.exists() and not liked.exists()
    assert library.refreshed == 1
    assert library.favorited == ["new-id"]
    assert report.errors == []


def test_run_reports_a_favorite_that_could_not_be_restored(conn, tmp_path):
    root, dest = tmp_path / "disc", tmp_path / "music"
    liked = touch(root, "A/Album/01.flac")
    library = FakeManagedLibrary([fav(liked)], after_refresh=[])

    report = hk.run(conn, library, root, "on", NOW, 30, dest, sleep=lambda s: None, wait_s=60)

    assert library.favorited == []
    assert any("favorite" in e for e in report.errors)


def test_run_does_nothing_when_the_library_is_unavailable(conn, tmp_path):
    old = touch(tmp_path, "A/01.flac")

    report = hk.run(conn, FakeManagedLibrary([], fail=True), tmp_path, "on", NOW, 30, None,
                    arrival=ages({"01.flac": 90}))

    assert old.exists()
    assert report.deletes == [] and report.errors


def test_run_reports_a_missing_folder(conn, tmp_path):
    report = hk.run(conn, FakeManagedLibrary([]), tmp_path / "nope", "on", NOW, 30, None)

    assert report.errors and "nope" in report.errors[0]


def test_run_records_likes_before_moving_them(conn, tmp_path):
    root, dest = tmp_path / "disc", tmp_path / "music"
    liked = touch(root, "A/Album/01.flac")
    conn.execute("INSERT INTO runs (id, trigger, started_at, status) VALUES (1, 'manual', 1, 'success')")
    conn.execute(
        "INSERT INTO suggestions (run_id, category, seed, artist_name, artist_mbid, title, "
        "recording_mbid, reason, confidence, source, published_at) "
        "VALUES (1, 'new', 'S', 'A', 'a', 'T', 'r', 'why', 'high', 'llm', 1)"
    )
    conn.commit()
    library = FakeManagedLibrary([fav(liked)], after_refresh=[])

    hk.run(conn, library, root, "on", NOW, 30, dest, sleep=lambda s: None, wait_s=0)

    assert conn.execute("SELECT liked_at FROM suggestions").fetchone()[0] == int(NOW)


@pytest.mark.parametrize("mode", ["off", "bogus"])
def test_run_refuses_other_modes(conn, tmp_path, mode):
    with pytest.raises(ValueError):
        hk.run(conn, FakeManagedLibrary([]), tmp_path, mode, NOW, 30, None)


def test_wipe_deletes_every_non_favorite_whatever_its_age(conn, tmp_path):
    liked = touch(tmp_path, "A/Album/01.flac")
    fresh = touch(tmp_path, "B/Album/01.flac")

    report = hk.wipe(conn, FakeManagedLibrary([fav(liked)]), tmp_path, NOW)

    assert liked.exists() and not fresh.exists()
    assert report.errors == []
