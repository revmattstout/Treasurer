from PIL import Image
import io


def test_icons_available_without_login(tmp_path, monkeypatch):
    monkeypatch.setenv("TREASURER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("APP_PASSWORD", "pw")
    from treasurer import create_app
    c = create_app({"SECRET_KEY": "x", "EMAIL_POLLER": False}).test_client()
    for url in ("/apple-touch-icon.png", "/apple-touch-icon-precomposed.png", "/static/apple-touch-icon.png",
                "/static/manifest.webmanifest", "/static/icon-512.png", "/favicon.ico"):
        assert c.get(url).status_code == 200, url
    img = Image.open(io.BytesIO(c.get("/apple-touch-icon.png").data))
    assert img.size == (180, 180) and img.mode == "RGB"  # opaque: iOS shows transparency as black
    assert c.get("/").status_code == 302  # the app itself still needs the password
    login = c.get("/login").data.decode()
    assert 'rel="apple-touch-icon"' in login and 'content="Wesley Treasurer"' in login
