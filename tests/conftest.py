import pytest

from playlist_garden.models import Artist, BandInput, Candidate, GenerationRequest, Snapshot, Track


@pytest.fixture(autouse=True)
def _private_key_file(tmp_path_factory, monkeypatch):
    """Every test gets its own key file, so no test ever touches a real one."""
    key = tmp_path_factory.mktemp("keys") / "secret.key"
    monkeypatch.setenv("PLAYLIST_KEY_FILE", str(key))


def track(i, artist=None, **kwargs):
    artist = artist or Artist(id="other", name="Other Band")
    return Track(id=f"{i:022d}", name=f"Song {i:03d}", artists=[artist], isrc=f"ISRC{i}", **kwargs)


@pytest.fixture
def fixture_profile():
    bands = [Artist(id=f"{i:022d}", name=f"Band {i}") for i in range(7)]
    inputs = []
    number = 0
    for i, artist in enumerate(bands):
        songs = []
        for _ in range(4 if i < 2 else 3):
            number += 1
            songs.append(track(number, artist))
        inputs.append(BandInput(artist=artist, tracks=songs))
    candidates = []
    for i in range(1, 161):
        artist = bands[i % 7] if i <= 80 else Artist(id=f"outside-{i % 20}", name=f"New {i % 20}")
        t = track(i, artist)
        # Match seed metadata exactly.
        t = next((s for b in inputs for s in b.tracks if s.id == t.id), t)
        candidates.append(
            Candidate(
                track=t, affinities={b.id: ((i + j) % 10 + 1) / 10 for j, b in enumerate(bands)}
            )
        )
    return GenerationRequest(bands=inputs), Snapshot(
        candidates=candidates, captured_at="2026-10-24T12:00:00Z"
    )


class _NoNetworkLB:
    """The app builds an LBApi per job; tests must never reach ListenBrainz."""

    def __init__(self, *a, **k):
        self.notes, self.events, self.calls, self.wait_s = [], {}, {}, 0.0

    def available(self, source):
        return False

    def pause(self, seconds):
        return None

    def _pace(self):
        async def nothing():
            return None

        return nothing()

    def _read_limits(self, response):
        return None

    async def radio_artists(self, *a, **k):
        return None

    async def tag_radio(self, *a, **k):
        return None

    async def recording_counts(self, *a, **k):
        return None


@pytest.fixture(autouse=True)
def _no_listenbrainz_from_the_app(monkeypatch):
    import playlist_garden.app as app_module

    monkeypatch.setattr(app_module, "LBApi", _NoNetworkLB)
