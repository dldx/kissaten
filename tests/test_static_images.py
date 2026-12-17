"""Tests for resized bean images (kissaten.api.static_images)."""

import io
import os

import pytest
from PIL import Image
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.testclient import TestClient

from kissaten.api import static_images
from kissaten.api.static_images import BeanImageStaticFiles

FOLDER = "some_roaster/20261201"


def save(path, size=(1000, 500), mode="RGB", fmt="PNG", color=None, **kwargs):
    path.parent.mkdir(parents=True, exist_ok=True)
    image = Image.new(mode, size, color) if color is not None else Image.new(mode, size)
    image.save(path, fmt, **kwargs)
    return path


def opened(response) -> Image.Image:
    return Image.open(io.BytesIO(response.content))


@pytest.fixture
def folder(tmp_path):
    path = tmp_path / "roasters" / FOLDER
    path.mkdir(parents=True)
    return path


@pytest.fixture
def client(folder):
    app = Starlette(routes=[Mount("/data/roasters", BeanImageStaticFiles(directory=folder.parent.parent))])
    return TestClient(app)


def url(name: str) -> str:
    return f"/data/roasters/{FOLDER}/{name}"


def test_creates_resized_copy_next_to_original(client, folder):
    save(folder / "bean_120000.png")
    response = client.get(url("bean_120000.w400.webp"))

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/webp"
    assert response.headers["cache-control"] == "public, max-age=360000"
    assert opened(response).format == "WEBP"
    assert opened(response).size == (400, 200)
    assert sorted(p.name for p in folder.iterdir()) == ["bean_120000.png", "bean_120000.w400.webp"]


def test_second_request_serves_the_saved_file(client, folder, monkeypatch):
    save(folder / "bean.png")
    first = client.get(url("bean.w400.webp"))

    def fail(*args):
        raise AssertionError("resized twice")

    monkeypatch.setattr(static_images, "resize_to_webp", fail)
    second = client.get(url("bean.w400.webp"))
    assert second.content == first.content
    assert second.headers["content-type"] == "image/webp"
    unchanged = client.get(url("bean.w400.webp"), headers={"If-None-Match": second.headers["etag"]})
    assert unchanged.status_code == 304


def test_never_scales_up(client, folder):
    save(folder / "bean.png", size=(300, 450))
    assert opened(client.get(url("bean.w800.webp"))).size == (300, 450)


@pytest.mark.parametrize("name", ["bean.w401.webp", "bean.w9999.webp", "bean.webp", "other.w400.webp"])
def test_other_widths_and_missing_originals_are_not_found(client, folder, name):
    save(folder / "bean.png")
    assert client.get(url(name)).status_code == 404
    assert [p.name for p in folder.iterdir()] == ["bean.png"]


def test_only_dated_folders_are_resized(client, folder):
    save(folder.parent / "logo.png")
    assert client.get("/data/roasters/some_roaster/logo.w400.webp").status_code == 404


def test_cannot_reach_files_outside_the_directory(client, folder):
    save(folder.parent.parent.parent / "20261201" / "secret.png")
    response = client.get("/data/roasters/%2e%2e/20261201/secret.w400.webp")
    assert response.status_code == 404
    assert not (folder.parent.parent.parent / "20261201" / "secret.w400.webp").exists()


def test_original_is_still_served(client, folder):
    original = save(folder / "bean.png")
    assert client.get(url("bean.png")).content == original.read_bytes()


def test_unreadable_original_redirects_to_it(client, folder):
    (folder / "bean.png").write_text("<!doctype html>")
    response = client.get(url("bean.w400.webp"), follow_redirects=False)
    assert response.status_code == 307
    assert response.headers["location"] == "bean.png"
    assert response.headers["cache-control"] == "public, max-age=300"
    assert client.get(url("bean.w400.webp")).text == "<!doctype html>"


def test_too_large_original_redirects_to_it(client, folder, monkeypatch):
    save(folder / "bean.png")
    monkeypatch.setattr(static_images, "MAX_SOURCE_PIXELS", 1000)
    assert client.get(url("bean.w400.webp"), follow_redirects=False).status_code == 307


def test_serves_image_when_it_cannot_be_saved(client, folder, monkeypatch):
    save(folder / "bean.png")

    def read_only(*args):
        raise PermissionError("read-only")

    monkeypatch.setattr(static_images.Path, "replace", read_only)
    response = client.get(url("bean.w400.webp"))
    assert response.status_code == 200
    assert opened(response).size == (400, 200)
    assert [p.name for p in folder.iterdir()] == ["bean.png"]


@pytest.mark.parametrize(
    ("mode", "fmt", "color", "expected"),
    [
        ("RGB", "JPEG", (200, 30, 30), "RGB"),
        ("CMYK", "JPEG", (0, 200, 200, 20), "RGB"),
        ("L", "JPEG", 120, "RGB"),
        ("RGBA", "PNG", (200, 30, 30, 0), "RGBA"),
        ("LA", "PNG", (120, 0), "RGBA"),
        ("P", "GIF", 3, "RGB"),
        ("1", "PNG", 1, "RGB"),
        ("RGB", "WEBP", (200, 30, 30), "RGB"),
    ],
)
def test_source_formats(folder, mode, fmt, color, expected):
    """Scraped images are all named .png, whatever their real format is."""
    source = save(folder / "bean.png", mode=mode, fmt=fmt, color=color)
    result = Image.open(io.BytesIO(static_images.resize_to_webp(source, 400)))
    assert (result.size, result.mode) == ((400, 200), expected)


def test_palette_transparency_is_kept(folder):
    source = save(folder / "bean.png", mode="P", color=0, transparency=0)
    result = Image.open(io.BytesIO(static_images.resize_to_webp(source, 400)))
    assert result.mode == "RGBA"
    assert result.getpixel((10, 10))[3] == 0


def test_exif_rotation_is_applied(folder):
    exif = Image.Exif()
    exif[0x0112] = 6
    source = save(folder / "bean.png", size=(1000, 500), fmt="JPEG", exif=exif)
    assert Image.open(io.BytesIO(static_images.resize_to_webp(source, 400))).size == (400, 800)


def test_file_permissions_follow_umask(client, folder):
    save(folder / "bean.png")
    client.get(url("bean.w400.webp"))
    assert (folder / "bean.w400.webp").stat().st_mode & 0o777 == 0o666 & ~_umask()


def _umask() -> int:
    current = os.umask(0)
    os.umask(current)
    return current
