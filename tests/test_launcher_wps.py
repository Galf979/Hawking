"""Synthetic WPS install and process records. No user data, UI or launches."""

from pathlib import Path
from unittest.mock import Mock

import pytest

from galfdesk import launcher as l

ROOT = Path(r"R:\工具\Office Suite\13.8.5.103")
HOST = ROOT / "office6" / "wps.exe"
WINDOW = {"hwnd": 81, "pid": 503, "title": "WPS Office", "exe": "wps.exe"}


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(l, "_launch", Mock(side_effect=AssertionError("unexpected launch")))
    monkeypatch.setattr(l, "_links", Mock(side_effect=AssertionError("unexpected menu scan")))
    l._vendor.cache_clear()
    yield
    l._vendor.cache_clear()


@pytest.mark.parametrize(
    "name,image",
    [("WPS", "wps.exe"), ("WPS Office", "wps.exe"), ("WPS表格", "et.exe"), ("WPS演示", "wpp.exe")],
)
def test_registered_build_wins_over_stale_app_paths(monkeypatch, name, image):
    def reg(key, value=""):
        if key == r"Software\Kingsoft\Office\6.0\Common" and value == "InstallRoot":
            yield ROOT
        elif key.endswith("exe"):
            yield ROOT.parent / "13.8.5.33" / "office6" / "wps.exe"

    verify = Mock(side_effect=lambda path, app: path if path.name in app.images else None)
    monkeypatch.setattr(l, "_reg", reg)
    monkeypatch.setattr(l, "_verified", verify)
    assert l.resolve_application(name) == HOST.with_name(image)
    verify.assert_called_once_with(HOST.with_name(image), l._spec(name))


@pytest.mark.parametrize("registry_image", ["et.exe", "wps.exe"])
def test_unified_app_path_finds_sibling_and_never_substitutes_host(monkeypatch, registry_image):
    def reg(key, value=""):
        if key == rf"Software\Microsoft\Windows\CurrentVersion\App Paths\{registry_image}":
            yield HOST

    monkeypatch.setattr(l, "_reg", reg)
    monkeypatch.setattr(l, "_verified", lambda path, app: path if path.name in app.images else None)
    assert l.resolve_application("金山表格") == HOST.with_name("et.exe")
    assert "wps.exe" not in l._spec("WPS表格").images


@pytest.mark.parametrize(
    "file,original,product,internal,signed,accepted",
    [
        ("wps.exe", "wps_host.exe", "WPS Office", "wps_host", True, True),
        ("wps.exe", "wps_host.exe", "WPS Office", "wps_host", False, False),
        ("wps.exe", "wps_host.exe", "Other", "wps_host", True, False),
        ("wps.exe", "wps_host.exe", "WPS Office", "other", True, False),
        ("wps.exe", "other.exe", "WPS Office", "wps_host", True, False),
        ("et.exe", "wps_host.exe", "WPS Office", "wps_host", True, False),
        ("wpscenter.exe", "wpscloudsvr.exe", "WPS Office", "wpscloudsvr", True, False),
    ],
)
def test_only_verified_host_has_an_alternate_original_name(
    monkeypatch, file, original, product, internal, signed, accepted
):
    attrs = {
        "Translation": [(1, 2)],
        "CompanyName": "Kingsoft",
        "OriginalFilename": original,
        "ProductName": product,
        "InternalName": internal,
    }
    monkeypatch.setattr(l.api, "GetFileVersionInfo", lambda _, key: attrs[key.split("\\")[-1]])
    monkeypatch.setattr(l, "_signed", lambda _: signed)
    assert bool(l._vendor(HOST.with_name(file), 1, 2, 3)) == accepted


@pytest.mark.parametrize("app", ["WPS表格", "WPS演示"])
def test_shared_host_must_be_verified_against_actual_pid(monkeypatch, app):
    spec = l._spec(app)
    image = Mock(return_value=HOST)
    monkeypatch.setattr(l, "_image", image)
    monkeypatch.setattr(l, "_verified", lambda path, check: path if path.name in check.images else None)
    assert l._matches(spec, WINDOW)
    image.assert_called_once_with(WINDOW["pid"])
    image.return_value = HOST.with_name("et.exe")
    assert not l._matches(spec, WINDOW)
    image.return_value = HOST
    monkeypatch.setattr(l, "_verified", lambda *_: None)
    assert not l._matches(spec, WINDOW)


def test_table_does_not_match_other_document_types(monkeypatch):
    monkeypatch.setattr(l, "_running_image", lambda *_: True)
    sheet = l._spec("WPS表格")
    assert l._matches(sheet, {**WINDOW, "title": "工作簿.xlsx - WPS Office"})
    for title in ("演示.pptx - WPS Office", "文档.docx - WPS Office", "WPS 文字", "WPS 演示"):
        assert not l._matches(sheet, {**WINDOW, "title": title})
    assert not l._matches(l._spec("Excel"), WINDOW)
