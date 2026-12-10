"""macOS 原生「拖出去就下載」：用 NSFilePromiseProvider（檔案承諾）。

使用者把遠端檔案拖到桌面或 Finder 資料夾時，Finder 會告訴我們放下的位置，
我們再把檔案下載到那裡。只在 macOS 上可用。
"""
import os
import sys

AVAILABLE = False
_ERROR = ""

if sys.platform == "darwin":
    try:
        import objc
        from Foundation import NSObject, NSOperationQueue, NSError, NSMakeRect, NSDictionary
        from AppKit import (NSFilePromiseProvider, NSDraggingItem, NSApp, NSWorkspace,
                            NSEvent)
        AVAILABLE = True
    except Exception as e:  # noqa: BLE001
        _ERROR = str(e)

if AVAILABLE:
    NSDragOperationCopy = 1
    NSEventTypeLeftMouseUp = 2

    _PromiseProto = objc.protocolNamed("NSFilePromiseProviderDelegate")
    _SourceProto = objc.protocolNamed("NSDraggingSource")

    class FtpPromiseDelegate(NSObject, protocols=[_PromiseProto]):
        """所有拖曳項目共用一個 delegate；用 provider.userInfo() 的 key 找出是哪個遠端項目。"""

        def init(self):
            self = objc.super(FtpPromiseDelegate, self).init()
            if self is None:
                return None
            self.entries = {}
            self.download = None  # callable(entry, local_path) — 同步下載，失敗時丟例外
            self.queue = NSOperationQueue.alloc().init()
            self.queue.setMaxConcurrentOperationCount_(3)
            return self

        def filePromiseProvider_fileNameForType_(self, provider, fileType):
            return self.entries[str(provider.userInfo())]["name"]

        def filePromiseProvider_writePromiseToURL_completionHandler_(self, provider, url, handler):
            try:
                entry = self.entries[str(provider.userInfo())]
                self.download(entry, str(url.path()))
                handler(None)
            except Exception as e:  # noqa: BLE001
                err = NSError.errorWithDomain_code_userInfo_(
                    "FTPDownloader", 1, NSDictionary.dictionaryWithObject_forKey_(str(e), "NSLocalizedDescription"))
                handler(err)

        def operationQueueForFilePromiseProvider_(self, provider):
            return self.queue

    class FtpDragSource(NSObject, protocols=[_SourceProto]):
        def init(self):
            self = objc.super(FtpDragSource, self).init()
            if self is None:
                return None
            self.window = None
            return self

        def draggingSession_sourceOperationMaskForDraggingContext_(self, session, context):
            return NSDragOperationCopy

        def draggingSession_endedAtPoint_operation_(self, session, point, operation):
            # AppKit 的拖曳會吃掉放開滑鼠的事件，補送一個給 Qt，避免介面以為滑鼠還按著
            win = self.window
            if win is None:
                return
            loc = win.convertPointFromScreen_(point) if hasattr(win, "convertPointFromScreen_") else point
            ev = NSEvent.mouseEventWithType_location_modifierFlags_timestamp_windowNumber_context_eventNumber_clickCount_pressure_(
                NSEventTypeLeftMouseUp, loc, 0, 0, win.windowNumber(), None, 0, 1, 0.0)
            if ev is not None:
                NSApp.postEvent_atStart_(ev, False)

    _delegate = None
    _source = None
    _counter = [0]

    def _shared():
        global _delegate, _source
        if _delegate is None:
            _delegate = FtpPromiseDelegate.alloc().init()
            _source = FtpDragSource.alloc().init()
        return _delegate, _source

    def _icon(entry):
        ws = NSWorkspace.sharedWorkspace()
        if entry["is_dir"]:
            return ws.iconForFileType_("public.folder")
        ext = os.path.splitext(entry["name"])[1].lstrip(".")
        return ws.iconForFileType_(ext or "public.data")

    def start_drag(win_id, entries, download):
        """win_id：Qt 視窗的 winId()（NSView 指標）。entries：[{name,is_dir,remote_path,size}]。
        download(entry, local_path)：在背景執行緒被呼叫，負責實際下載。回傳是否成功開始拖曳。"""
        delegate, source = _shared()
        delegate.download = download
        view = objc.objc_object(c_void_p=int(win_id))
        event = NSApp.currentEvent()
        if event is None:
            return False
        source.window = view.window()
        loc = view.convertPoint_fromView_(event.locationInWindow(), None)
        items = []
        for i, entry in enumerate(entries):
            _counter[0] += 1
            key = f"item{_counter[0]}"
            delegate.entries[key] = entry
            ftype = "public.folder" if entry["is_dir"] else "public.data"
            prov = NSFilePromiseProvider.alloc().initWithFileType_delegate_(ftype, delegate)
            prov.setUserInfo_(key)
            item = NSDraggingItem.alloc().initWithPasteboardWriter_(prov)
            img = _icon(entry)
            img.setSize_((48, 48))
            item.setDraggingFrame_contents_(NSMakeRect(loc.x - 24 + i * 6, loc.y - 24 - i * 6, 48, 48), img)
            items.append(item)
        view.beginDraggingSessionWithItems_event_source_(items, event, source)
        return True

    def selftest(download):
        """給 CI 用：確認 PyObjC 類別、承諾物件與 delegate 方法都正常。"""
        import tempfile
        from Foundation import NSURL
        delegate, source = _shared()
        delegate.download = download
        delegate.entries["t"] = {"name": "test.txt", "is_dir": False, "remote_path": "/test.txt", "size": 0}
        prov = NSFilePromiseProvider.alloc().initWithFileType_delegate_("public.data", delegate)
        prov.setUserInfo_("t")
        assert prov.delegate() is not None
        name = prov.delegate().filePromiseProvider_fileNameForType_(prov, "public.data")
        assert name == "test.txt", name
        assert prov.delegate().operationQueueForFilePromiseProvider_(prov) is not None
        assert source.draggingSession_sourceOperationMaskForDraggingContext_(None, 0) == NSDragOperationCopy
        out = os.path.join(tempfile.mkdtemp(), "test.txt")
        result = []
        prov.delegate().filePromiseProvider_writePromiseToURL_completionHandler_(
            prov, NSURL.fileURLWithPath_(out), lambda err: result.append(err))
        assert result == [None], result
        NSDraggingItem.alloc().initWithPasteboardWriter_(prov)
        return out
else:
    def start_drag(win_id, entries, download):
        return False
