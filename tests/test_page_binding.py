"""In-memory COM doubles only. No real processes, windows or documents."""

from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from galfdesk import page_binding as pb


def obj(**values):
    identity = object()
    return NS(_oleobj_=NS(QueryInterface=lambda _: identity), **values)


def collection(*items):
    return NS(Count=len(items), Item=lambda i: items[i - 1])


@pytest.fixture
def target(monkeypatch):
    win = dict(hwnd=723, pid=905, exe="wps.exe", title="demo.pptx - Editor")
    root = NS(hwnd=723, pid=905, tid=12, exe="wps.exe", created=55)
    placeholder = NS(
        Type=14, HasTextFrame=-1, TextFrame=NS(HasText=0), PlaceholderFormat=NS(ContainedType=1)
    )
    doc = obj(
        Name="demo.pptx",
        FullName=r"R:\Synthetic\demo.pptx",
        ReadOnly=False,
        PageSetup=NS(SlideWidth=960.0, SlideHeight=540.0),
    )
    slide = obj(SlideID=302, SlideIndex=1, Parent=doc, Shapes=collection(placeholder, placeholder))
    doc.Slides = collection(slide)
    window = obj(Caption="demo.pptx", Presentation=doc, ViewType=9, View=NS(Slide=slide))
    app = obj(ActiveWindow=window, ActivePresentation=doc)
    app.Windows = doc.Windows = collection(window)
    # The ROT proxy is deliberately distinct from the active presentation.
    proxy = obj(FullName=doc.FullName, Application=app)
    records = [NS(GetDisplayName=lambda *_: doc.FullName)]
    raw = NS(QueryInterface=lambda _: app)
    rot = NS(EnumRunning=lambda: records, GetObject=lambda _: NS(QueryInterface=lambda _: proxy))
    com = NS(
        IID_IUnknown=1,
        IID_IDispatch=2,
        COINIT_APARTMENTTHREADED=3,
        CoInitializeEx=Mock(),
        CoUninitialize=Mock(),
        GetActiveObject=Mock(return_value=raw),
        CreateBindCtx=Mock(),
        GetRunningObjectTable=Mock(return_value=rot),
    )
    native = NS(window_info=lambda _: dict(win), foreground=Mock(return_value=win["hwnd"]))
    gui = NS(
        GetClassName=Mock(return_value="PP12FrameClass"),
        IsWindow=lambda _: True,
        GetAncestor=lambda h, _: h,
    )
    monkeypatch.setattr(pb, "gui", gui)
    monkeypatch.setattr(pb, "pythoncom", com)
    monkeypatch.setattr(pb, "dynamic", NS(Dispatch=lambda raw: raw))
    monkeypatch.setattr(pb, "NativeDesktop", native)
    monkeypatch.setattr(pb.window_ops, "_identify", lambda _: root)
    monkeypatch.setattr(pb.visibility, "_status", lambda *_: "active")
    signature = Mock(return_value=True)
    monkeypatch.setattr(pb.launcher, "_matches", signature)
    return NS(
        win=win,
        root=root,
        app=app,
        window=window,
        doc=doc,
        slide=slide,
        proxy=proxy,
        records=records,
        com=com,
        native=native,
        gui=gui,
        signature=signature,
    )


def test_existing_page_only_and_portable_identity(target):
    t = target
    assert pb.supported(t.win)
    t.com.GetActiveObject.assert_not_called()
    with pb.active_page(t.win) as page:
        app, doc, slide, identity = page
        assert app is t.app and doc is t.doc and slide is t.slide
        assert (identity.width, identity.height, identity.slide_id) == (960, 540, 302)
        assert identity.count == 2 and identity.blank
        assert "demo.pptx" not in repr(identity)
        pb.check_page(t.win, *page)
        t.com.GetRunningObjectTable.assert_called_once()
    with pb.active_page(t.win) as second:
        assert second[-1] == identity
    assert t.com.CoUninitialize.call_count == 2


def test_adding_shapes_does_not_look_like_a_page_switch(target):
    t = target
    with pb.active_page(t.win) as page:
        t.slide.Shapes = collection(NS(Type=1))
        pb.check_page(t.win, *page)
    with pb.active_page(t.win) as newer:
        assert not newer[-1].blank and newer[-1].count == 1


def test_powerpoint_binds_by_document_window_and_rejects_foreign_hwnd(target):
    t = target
    t.root.exe = t.win["exe"] = "powerpnt.exe"
    t.gui.GetClassName.return_value = "PPTFrameClass"
    t.window.HWND = t.app.HWND = t.root.hwnd
    with pb.active_page(t.win) as page:
        pb.check_page(t.win, *page)
    t.com.GetActiveObject.assert_called_once_with("PowerPoint.Application")
    t.com.GetRunningObjectTable.assert_not_called()
    t.window.HWND = 889
    with pytest.raises(ValueError):
        with pb.active_page(t.win):
            pytest.fail("wrong hwnd")


@pytest.mark.parametrize(
    "reason",
    [
        "ambiguous",
        "owner",
        "path",
        "readonly",
        "caption",
        "windows",
        "view",
        "unknown",
        "signature",
        "obscured",
    ],
)
def test_cannot_attach_without_proof(target, reason, monkeypatch):
    t = target
    if reason == "ambiguous":
        t.records.append(NS(GetDisplayName=lambda *_: r"R:\Other\demo.pptx"))
    elif reason == "owner":
        t.proxy.Application = obj()
    elif reason == "path":
        t.proxy.FullName = r"R:\Other\demo.pptx"
    elif reason == "readonly":
        t.doc.ReadOnly = True
    elif reason == "caption":
        t.window.Caption = "another.pptx"
    elif reason == "windows":
        t.app.Windows.Count = 2
    elif reason == "view":
        t.window.ViewType = 7
    elif reason == "unknown":
        t.gui.GetClassName.return_value = "XLMAIN"
        assert not pb.supported(t.win)
    elif reason == "signature":
        t.signature.return_value = False
    else:
        monkeypatch.setattr(pb.visibility, "_status", lambda *_: "visible")
    with pytest.raises(ValueError):
        with pb.active_page(t.win):
            pytest.fail("unverified page")
    t.com.CoUninitialize.assert_called_once()


@pytest.mark.parametrize("change", ["root", "birth", "foreground", "doc", "size", "slide", "title"])
def test_recheck_stops_before_cross_document_operation(target, change):
    t = target
    with pb.active_page(t.win) as page:
        if change == "root":
            t.root.pid += 1
        elif change == "birth":
            t.root.created += 1
        elif change == "foreground":
            t.native.foreground.return_value = 999
        elif change == "doc":
            t.app.ActivePresentation = obj()
        elif change == "size":
            t.doc.PageSetup.SlideHeight += 1
        elif change == "slide":
            t.slide.SlideID += 1
        else:
            t.win["title"] = "different.pptx"
        with pytest.raises(ValueError):
            pb.check_page(t.win, *page)
