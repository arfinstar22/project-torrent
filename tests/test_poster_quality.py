import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bot


def test_tmdb_uses_large_backdrop_source():
    result = bot._pick_tmdb_backdrop(
        [{"title": "Arrival", "release_date": "2016-11-11", "backdrop_path": "/arrival.jpg"}],
        "Arrival", 2016, 0,
    )
    assert result == "https://image.tmdb.org/t/p/w780/arrival.jpg"


def test_movie_art_resized_to_telegram_limits():
    source = Image.new("RGB", (1600, 900), (30, 80, 120))
    data_path = Path(tempfile.mkdtemp()) / "Arrival.2016.mkv"
    data_path.write_bytes(b"fake")
    with patch.object(bot, "_get_backdrop_url", return_value="https://image.tmdb.org/t/p/w780/arrival.jpg"), \
         patch.object(bot.urllib.request, "urlopen") as open_url, \
         patch.object(bot, "_watermark"):
        from io import BytesIO
        payload = BytesIO()
        source.save(payload, "JPEG", quality=95)
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self): return payload.getvalue()
        open_url.return_value = Response()
        thumb = bot._movie_backdrop_thumb(data_path)
    assert thumb is not None
    assert thumb.stat().st_size <= bot.THUMB_MAX_BYTES
    with Image.open(thumb) as image:
        assert max(image.size) <= bot.THUMB_MAX_SIDE
        assert image.size == (320, 180)
