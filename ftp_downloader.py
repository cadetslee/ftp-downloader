#!/usr/bin/env python3
"""FTP 下載器 — 書籤、檔案瀏覽、傳輸視窗，支援拖曳到 Finder／桌面直接下載。"""
import base64
import json
import os
import posixpath
import subprocess
import sys
import threading
import time
import uuid

from PySide6.QtCore import (Qt, QObject, Signal, QSortFilterProxyModel, QTimer, QSize,
                            QUrl)
from PySide6.QtGui import (QStandardItemModel, QStandardItem, QAction, QKeySequence,
                           QDesktopServices)
from PySide6.QtWidgets import (QApplication, QMainWindow, QToolBar, QTreeView, QWidget,
                               QVBoxLayout, QHBoxLayout, QToolButton, QComboBox, QLineEdit,
                               QStackedWidget, QListWidget, QListWidgetItem, QDialog,
                               QFormLayout, QSpinBox, QCheckBox, QDialogButtonBox, QLabel,
                               QMessageBox, QFileDialog, QMenu, QTableWidget, QHeaderView,
                               QProgressBar, QAbstractItemView, QStyle, QPushButton,
                               QSizePolicy)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ftp_core import FTPClient, Cancelled, human_size, run_transfer  # noqa: E402
import mac_drag  # noqa: E402

APP_NAME = "FTP 下載器"
CONFIG_PATH = os.path.expanduser("~/.ftp_downloader.json")
ENCODINGS = ["utf-8", "big5", "cp950", "gbk", "latin-1"]
IS_MAC = sys.platform == "darwin"

ROLE_PATH = Qt.UserRole + 1
ROLE_ISDIR = Qt.UserRole + 2
ROLE_SIZE = Qt.UserRole + 3
ROLE_LOADED = Qt.UserRole + 4
ROLE_SORT = Qt.UserRole + 5


# ---------------------------------------------------------------- 設定與鑰匙圈
def load_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def _kc_service(bm):
    return f"FTP 下載器: {bm.get('host')}:{bm.get('port', 21)}"


def keychain_get(bm):
    if not IS_MAC or not bm.get("user"):
        return ""
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", _kc_service(bm),
                            "-a", bm["user"], "-w"], capture_output=True, text=True, timeout=10)
        return r.stdout.rstrip("\n") if r.returncode == 0 else ""
    except Exception:
        return ""


def keychain_set(bm, password):
    """存到 macOS 鑰匙圈，成功回傳 True。"""
    if not IS_MAC or not bm.get("user") or not password:
        return False
    try:
        r = subprocess.run(["security", "add-generic-password", "-U", "-s", _kc_service(bm),
                            "-a", bm["user"], "-w", password], capture_output=True, timeout=10)
        return r.returncode == 0
    except Exception:
        return False


def keychain_delete(bm):
    if not IS_MAC or not bm.get("user"):
        return
    try:
        subprocess.run(["security", "delete-generic-password", "-s", _kc_service(bm),
                        "-a", bm["user"]], capture_output=True, timeout=10)
    except Exception:
        pass


def get_password(bm):
    """先找鑰匙圈；鑰匙圈不能用時，改用設定檔裡的備用儲存。"""
    pw = keychain_get(bm)
    if not pw and bm.get("pw_fallback"):
        try:
            pw = base64.b64decode(bm["pw_fallback"]).decode("utf-8")
        except Exception:
            pw = ""
    return pw


def set_password(bm, password):
    """儲存密碼到 bm（會修改 bm）。回傳存放位置的說明。"""
    bm.pop("pw_fallback", None)
    if not bm.get("user") or not password:
        bm["has_pw"] = False
        return ""
    if keychain_set(bm, password):
        bm["has_pw"] = True
        return "鑰匙圈"
    bm["pw_fallback"] = base64.b64encode(password.encode("utf-8")).decode("ascii")
    bm["has_pw"] = True
    return "設定檔"


def forget_password(bm):
    keychain_delete(bm)
    bm.pop("pw_fallback", None)
    bm["has_pw"] = False


# ---------------------------------------------------------------- 傳輸
class Transfer:
    def __init__(self, name, remote_path, is_dir, local_path, size):
        self.id = uuid.uuid4().hex
        self.name = name
        self.remote_path = remote_path
        self.is_dir = is_dir
        self.local_path = local_path
        self.size = size
        self.done = 0
        self.total = size
        self.current = ""
        self.status = "等待中"
        self.speed = 0.0
        self.state = "queued"  # queued / running / done / failed / cancelled
        self.cancel = threading.Event()
        self.started = 0.0


class TransferManager(QObject):
    changed = Signal(str)   # transfer id
    added = Signal(str)
    finished = Signal(str)

    def __init__(self, max_parallel=3):
        super().__init__()
        self.transfers = {}
        self.order = []
        self.sem = threading.Semaphore(max_parallel)
        self.conn = None  # 目前連線設定（FTPClient，用來 clone）

    def add(self, t, wait=False):
        self.transfers[t.id] = t
        self.order.append(t.id)
        self.added.emit(t.id)
        if wait:
            self._run(t)
        else:
            threading.Thread(target=self._run, args=(t,), daemon=True).start()
        return t

    def _run(self, t):
        client = None
        with self.sem:
            if t.cancel.is_set():
                t.state, t.status = "cancelled", "已取消"
                self.changed.emit(t.id)
                self.finished.emit(t.id)
                return
            t.state, t.status, t.started = "running", "連線中…", time.time()
            self.changed.emit(t.id)
            last = [0.0]
            try:
                client = t.conn.clone()
                client.connect()

                def prog(done, total, name):
                    t.done, t.total, t.current = done, total, name
                    now = time.time()
                    t.speed = done / max(now - t.started, 0.001)
                    if now - last[0] > 0.15:
                        last[0] = now
                        t.status = "下載中"
                        self.changed.emit(t.id)
                t.status = "讀取清單…" if t.is_dir else "下載中"
                self.changed.emit(t.id)
                ok, skipped = run_transfer(client, t.remote_path, t.is_dir, t.local_path, t.size,
                                           resume=True, cancel_flag=t.cancel, on_progress=prog)
                t.state = "done"
                t.status = "完成" + (f"（略過 {skipped} 個已存在的檔案）" if skipped else "")
            except Cancelled:
                t.state, t.status = "cancelled", "已取消（再次下載會續傳）"
            except Exception as e:  # noqa: BLE001
                t.state, t.status = "failed", f"失敗：{e}"
            finally:
                if client:
                    client.close()
        self.changed.emit(t.id)
        self.finished.emit(t.id)
        if t.state == "failed":
            raise RuntimeError(t.status)

    def safe_run(self, t):
        try:
            self._run(t)
        except Exception:
            pass

    def retry(self, tid):
        old = self.transfers[tid]
        t = Transfer(old.name, old.remote_path, old.is_dir, old.local_path, old.size)
        t.conn = old.conn
        self.transfers[t.id] = t
        self.order.append(t.id)
        self.added.emit(t.id)
        threading.Thread(target=self.safe_run, args=(t,), daemon=True).start()


class TransfersWindow(QWidget):
    def __init__(self, manager):
        super().__init__(None, Qt.Window)
        self.m = manager
        self.setWindowTitle("傳輸")
        self.resize(680, 360)
        lay = QVBoxLayout(self)
        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["項目", "進度", "狀態"])
        self.table.verticalHeader().hide()
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        h = self.table.horizontalHeader()
        h.setSectionResizeMode(0, QHeaderView.Stretch)
        h.setSectionResizeMode(1, QHeaderView.Fixed)
        h.setSectionResizeMode(2, QHeaderView.Stretch)
        self.table.setColumnWidth(1, 160)
        self.table.doubleClicked.connect(self.reveal)
        lay.addWidget(self.table)
        bar = QHBoxLayout()
        for text, fn in (("停止", self.stop), ("重新開始", self.restart),
                         ("在 Finder 中顯示", self.reveal), ("清除已完成", self.clean)):
            b = QPushButton(text)
            b.clicked.connect(fn)
            bar.addWidget(b)
        bar.addStretch()
        self.summary = QLabel("")
        bar.addWidget(self.summary)
        lay.addLayout(bar)
        self.rows = {}
        manager.added.connect(self._add)
        manager.changed.connect(self._update)

    def _add(self, tid):
        r = self.table.rowCount()
        self.table.insertRow(r)
        self.rows[tid] = r
        t = self.m.transfers[tid]
        from PySide6.QtWidgets import QTableWidgetItem
        it = QTableWidgetItem(("📁 " if t.is_dir else "📄 ") + t.name)
        it.setData(Qt.UserRole, tid)
        it.setToolTip(f"{t.remote_path}\n→ {t.local_path}")
        self.table.setItem(r, 0, it)
        pb = QProgressBar()
        pb.setRange(0, 1000)
        pb.setTextVisible(True)
        self.table.setCellWidget(r, 1, pb)
        self.table.setItem(r, 2, QTableWidgetItem(t.status))
        self._update(tid)
        self.show()
        self.raise_()

    def _update(self, tid):
        if tid not in self.rows:
            return
        t = self.m.transfers[tid]
        r = self.rows[tid]
        pb = self.table.cellWidget(r, 1)
        pct = (t.done / t.total) if t.total else (1.0 if t.state == "done" else 0.0)
        pb.setValue(int(pct * 1000))
        pb.setFormat(f"{pct * 100:.0f}%")
        detail = t.status
        if t.state == "running":
            detail = f"{human_size(t.done)} / {human_size(t.total)}　{human_size(t.speed)}/s"
            if t.is_dir and t.current:
                detail += f"　{t.current}"
        self.table.item(r, 2).setText(detail)
        running = sum(1 for x in self.m.transfers.values() if x.state in ("queued", "running"))
        self.summary.setText(f"進行中 {running} 個" if running else "全部完成")

    def _selected(self):
        ids = []
        for idx in self.table.selectionModel().selectedRows():
            ids.append(self.table.item(idx.row(), 0).data(Qt.UserRole))
        return ids

    def stop(self):
        for tid in self._selected():
            self.m.transfers[tid].cancel.set()

    def restart(self):
        for tid in self._selected():
            if self.m.transfers[tid].state in ("cancelled", "failed", "done"):
                self.m.retry(tid)

    def reveal(self, *_):
        for tid in self._selected()[:1]:
            p = self.m.transfers[tid].local_path
            if IS_MAC and os.path.exists(p):
                subprocess.run(["open", "-R", p])
            else:
                QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(p)))

    def clean(self):
        for r in range(self.table.rowCount() - 1, -1, -1):
            tid = self.table.item(r, 0).data(Qt.UserRole)
            if self.m.transfers[tid].state == "done":
                self.table.removeRow(r)
        self.rows = {self.table.item(r, 0).data(Qt.UserRole): r for r in range(self.table.rowCount())}


# ---------------------------------------------------------------- 連線對話框
class ConnectDialog(QDialog):
    def __init__(self, parent, bm=None, title="開啟連線"):
        super().__init__(parent)
        self.setWindowTitle(title)
        bm = bm or {}
        f = QFormLayout(self)
        self.proto = QComboBox()
        self.proto.addItems(["FTP（檔案傳輸協定）", "FTP-SSL（Explicit TLS 加密）"])
        self.proto.setCurrentIndex(1 if bm.get("tls") else 0)
        self.proto.currentIndexChanged.connect(lambda _: None)
        f.addRow("協定", self.proto)
        self.nick = QLineEdit(bm.get("nickname", ""))
        self.nick.setPlaceholderText("（選填，顯示在書籤上的名稱）")
        self.host = QLineEdit(bm.get("host", ""))
        self.host.setPlaceholderText("ftp.example.com")
        self.port = QSpinBox()
        self.port.setRange(1, 65535)
        self.port.setValue(int(bm.get("port", 21)))
        hp = QHBoxLayout()
        hp.addWidget(self.host, 1)
        hp.addWidget(QLabel("埠"))
        hp.addWidget(self.port)
        f.addRow("伺服器", hp)
        self.user = QLineEdit(bm.get("user", ""))
        self.anon = QCheckBox("匿名登入")
        self.anon.setChecked(bool(bm) and not bm.get("user"))
        self.anon.toggled.connect(self._anon)
        self.pw = QLineEdit(bm.get("password", ""))
        self.pw.setEchoMode(QLineEdit.Password)
        f.addRow("使用者名稱", self.user)
        f.addRow("密碼", self.pw)
        f.addRow("", self.anon)
        self.remember = QCheckBox("記住帳號和密碼")
        self.remember.setChecked(bm.get("remember", True))
        f.addRow("", self.remember)
        hint = QLabel("勾選後會存成書籤，下次在書籤上雙擊就能直接連線。"
                      + ("密碼存在 Mac 的「鑰匙圈」。" if IS_MAC else ""))
        hint.setStyleSheet("color: gray; font-size: 11px;")
        hint.setWordWrap(True)
        f.addRow("", hint)
        self.passive = QCheckBox("被動模式（建議）")
        self.passive.setChecked(bm.get("passive", True))
        f.addRow("連線模式", self.passive)
        self.enc = QComboBox()
        self.enc.addItems(ENCODINGS)
        self.enc.setEditable(True)
        self.enc.setCurrentText(bm.get("encoding", "utf-8"))
        f.addRow("檔名編碼", self.enc)
        self.path = QLineEdit(bm.get("path", ""))
        self.path.setPlaceholderText("（選填，例如 /pub）")
        f.addRow("起始路徑", self.path)
        f.addRow("名稱", self.nick)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Ok).setText("連線")
        bb.button(QDialogButtonBox.Cancel).setText("取消")
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        f.addRow(bb)
        self._anon(self.anon.isChecked())
        self.bm_id = bm.get("id")

    def _anon(self, on):
        self.user.setEnabled(not on)
        self.pw.setEnabled(not on)
        self.remember.setText("記住這個伺服器" if on else "記住帳號和密碼")
        if on:
            self.user.setText("")
            self.pw.setText("")

    def accept(self):
        if not self.host.text().strip():
            QMessageBox.warning(self, APP_NAME, "請輸入伺服器位址")
            return
        super().accept()

    def bookmark(self):
        host = self.host.text().strip()
        for pre in ("ftp://", "ftps://", "ftpes://"):
            if host.lower().startswith(pre):
                host = host[len(pre):]
        host = host.split("/")[0]
        return {
            "id": self.bm_id or uuid.uuid4().hex,
            "nickname": self.nick.text().strip(),
            "host": host,
            "port": self.port.value(),
            "user": self.user.text().strip(),
            "tls": self.proto.currentIndex() == 1,
            "passive": self.passive.isChecked(),
            "encoding": self.enc.currentText() or "utf-8",
            "path": self.path.text().strip(),
            "remember": self.remember.isChecked(),
        }


# ---------------------------------------------------------------- 檔案瀏覽
class FileProxy(QSortFilterProxyModel):
    def lessThan(self, left, right):
        src = self.sourceModel()
        l0, r0 = src.index(left.row(), 0, left.parent()), src.index(right.row(), 0, right.parent())
        ld, rd = bool(l0.data(ROLE_ISDIR)), bool(r0.data(ROLE_ISDIR))
        asc = self.sortOrder() == Qt.AscendingOrder
        if ld != rd:
            return ld if asc else rd  # 資料夾永遠在前
        lv, rv = left.data(ROLE_SORT), right.data(ROLE_SORT)
        if lv is None or rv is None:
            return str(left.data()).lower() < str(right.data()).lower()
        return lv < rv


class BrowserView(QTreeView):
    drag_requested = Signal(list)

    def startDrag(self, actions):
        idxs = [i for i in self.selectionModel().selectedRows(0)]
        if idxs:
            self.drag_requested.emit(idxs)


class Lister(QObject):
    done = Signal(int, str, object, object)  # request id, path, entries, error


# ---------------------------------------------------------------- 主視窗
class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.resize(980, 640)
        self.cfg = load_config()
        self.cfg.setdefault("bookmarks", [])
        self.client = None
        self.bm = None
        self.lock = threading.Lock()
        self.req = 0
        self.pending = {}
        self.history, self.future = [], []
        self.cwd = "/"
        self.tm = TransferManager()
        self.transfers_win = TransfersWindow(self.tm)
        self.lister = Lister()
        self.lister.done.connect(self._listed)
        self._build()
        self._show_bookmarks()
        self._update_actions()

    # ---------- 介面 ----------
    def _build(self):
        st = self.style()
        tb = QToolBar("工具列")
        tb.setMovable(False)
        tb.setIconSize(QSize(28, 28))
        tb.setToolButtonStyle(Qt.ToolButtonTextUnderIcon)
        self.addToolBar(tb)
        self.setUnifiedTitleAndToolBarOnMac(True)

        def act(text, icon, fn, shortcut=None, tip=None):
            a = QAction(st.standardIcon(icon), text, self)
            a.triggered.connect(fn)
            if shortcut:
                a.setShortcut(QKeySequence(shortcut))
            a.setToolTip(tip or text)
            tb.addAction(a)
            return a
        self.a_open = act("開啟連線", QStyle.SP_DriveNetIcon, self.open_connection, "Ctrl+O")
        self.a_bm = act("書籤", QStyle.SP_DirHomeIcon, self.toggle_bookmarks, "Ctrl+B", "顯示／隱藏書籤")
        tb.addSeparator()
        self.a_refresh = act("重新整理", QStyle.SP_BrowserReload, self.refresh, "Ctrl+R")
        self.a_download = act("下載", QStyle.SP_ArrowDown, self.download_selected, "Ctrl+D",
                              "下載到預設資料夾（也可以直接拖到桌面或 Finder）")
        self.a_download_to = act("下載到…", QStyle.SP_DialogSaveButton, self.download_to)
        self.a_info = act("資訊", QStyle.SP_FileDialogInfoView, self.show_info, "Ctrl+I")
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        tb.addWidget(spacer)
        self.a_transfers = act("傳輸", QStyle.SP_FileDialogDetailedView, self.show_transfers, "Ctrl+T")
        self.a_disconnect = act("中斷連線", QStyle.SP_DialogCloseButton, self.disconnect)

        central = QWidget()
        v = QVBoxLayout(central)
        v.setContentsMargins(0, 4, 0, 0)
        v.setSpacing(4)
        nav = QHBoxLayout()
        nav.setContentsMargins(8, 0, 8, 0)
        self.b_back = self._navbtn(st.standardIcon(QStyle.SP_ArrowBack), "上一頁", self.go_back)
        self.b_fwd = self._navbtn(st.standardIcon(QStyle.SP_ArrowForward), "下一頁", self.go_forward)
        self.b_up = self._navbtn(st.standardIcon(QStyle.SP_FileDialogToParent), "上一層", self.go_up)
        for b in (self.b_back, self.b_fwd, self.b_up):
            nav.addWidget(b)
        self.path_box = QComboBox()
        self.path_box.setEditable(True)
        self.path_box.setInsertPolicy(QComboBox.NoInsert)
        self.path_box.activated.connect(lambda i: self.change_dir(self.path_box.itemText(i)))
        self.path_box.lineEdit().returnPressed.connect(lambda: self.change_dir(self.path_box.currentText()))
        nav.addWidget(self.path_box, 1)
        self.search = QLineEdit()
        self.search.setPlaceholderText("🔍 搜尋")
        self.search.setClearButtonEnabled(True)
        self.search.setFixedWidth(200)
        self.search.textChanged.connect(self._filter)
        nav.addWidget(self.search)
        v.addLayout(nav)

        self.stack = QStackedWidget()
        # 書籤頁
        self.bm_list = QListWidget()
        self.bm_list.setIconSize(QSize(40, 40))
        self.bm_list.setSpacing(2)
        self.bm_list.itemDoubleClicked.connect(lambda it: self.connect_bookmark(it.data(Qt.UserRole)))
        self.bm_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.bm_list.customContextMenuRequested.connect(self._bm_menu)
        bm_page = QWidget()
        bl = QVBoxLayout(bm_page)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.addWidget(self.bm_list)
        bb = QHBoxLayout()
        bb.setContentsMargins(8, 0, 8, 4)
        for text, fn in (("＋", self.new_bookmark), ("－", self.delete_bookmark), ("編輯", self.edit_bookmark)):
            b = QPushButton(text)
            b.setFixedWidth(60 if len(text) > 1 else 32)
            b.clicked.connect(fn)
            bb.addWidget(b)
        bb.addStretch()
        bl.addLayout(bb)
        self.stack.addWidget(bm_page)
        # 檔案頁
        self.model = QStandardItemModel(0, 3)
        self.model.setHorizontalHeaderLabels(["檔名", "大小", "修改日期"])
        self.proxy = FileProxy()
        self.proxy.setSourceModel(self.model)
        self.proxy.setFilterCaseSensitivity(Qt.CaseInsensitive)
        self.proxy.setRecursiveFilteringEnabled(True)
        self.tree = BrowserView()
        self.tree.setModel(self.proxy)
        self.tree.setSortingEnabled(True)
        self.tree.sortByColumn(0, Qt.AscendingOrder)
        self.tree.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.tree.setAlternatingRowColors(True)
        self.tree.setUniformRowHeights(True)
        self.tree.setDragEnabled(True)
        self.tree.setDragDropMode(QAbstractItemView.DragOnly)
        self.tree.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tree.setColumnWidth(0, 520)
        self.tree.setColumnWidth(1, 110)
        self.tree.header().setStretchLastSection(True)
        self.tree.expanded.connect(self._expand)
        self.tree.doubleClicked.connect(self._double)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._file_menu)
        self.tree.drag_requested.connect(self._drag)
        self.tree.selectionModel().selectionChanged.connect(lambda *_: self._update_status())
        self.stack.addWidget(self.tree)
        v.addWidget(self.stack, 1)
        self.setCentralWidget(central)
        self.status = self.statusBar()
        self.lock_label = QLabel("")
        self.status.addPermanentWidget(self.lock_label)

    def _navbtn(self, icon, tip, fn):
        b = QToolButton()
        b.setIcon(icon)
        b.setToolTip(tip)
        b.setAutoRaise(True)
        b.clicked.connect(fn)
        return b

    def _update_actions(self):
        on = self.client is not None
        for a in (self.a_refresh, self.a_download, self.a_download_to, self.a_info, self.a_disconnect):
            a.setEnabled(on)
        self.b_up.setEnabled(on and self.cwd != "/")
        self.b_back.setEnabled(on and bool(self.history))
        self.b_fwd.setEnabled(on and bool(self.future))
        self.path_box.setEnabled(on)
        self.search.setEnabled(on)

    # ---------- 書籤 ----------
    def _show_bookmarks(self):
        self.bm_list.clear()
        icon = self.style().standardIcon(QStyle.SP_DriveNetIcon)
        for bm in self.cfg["bookmarks"]:
            title = bm.get("nickname") or bm["host"]
            proto = "FTP-SSL" if bm.get("tls") else "FTP"
            sub = f"{proto}://{bm.get('user') or '匿名'}@{bm['host']}:{bm.get('port', 21)}{bm.get('path', '')}"
            if bm.get("user"):
                sub += "　🔑 已儲存密碼" if bm.get("has_pw") else "　（未儲存密碼）"
            it = QListWidgetItem(icon, f"{title}\n{sub}")
            it.setData(Qt.UserRole, bm["id"])
            it.setSizeHint(QSize(0, 52))
            self.bm_list.addItem(it)
        if not self.cfg["bookmarks"]:
            it = QListWidgetItem("還沒有書籤。按左上角「開啟連線」或下方「＋」新增。")
            it.setFlags(Qt.NoItemFlags)
            self.bm_list.addItem(it)
        self.stack.setCurrentIndex(0)
        self.status.showMessage(f"{len(self.cfg['bookmarks'])} 個書籤")

    def toggle_bookmarks(self):
        if self.stack.currentIndex() == 0 and self.client:
            self.stack.setCurrentIndex(1)
            self._update_status()
        else:
            self._show_bookmarks()

    def _find_bm(self, bid):
        return next((b for b in self.cfg["bookmarks"] if b["id"] == bid), None)

    def _bm_menu(self, pos):
        it = self.bm_list.itemAt(pos)
        if not it or not it.data(Qt.UserRole):
            return
        bm = self._find_bm(it.data(Qt.UserRole))
        m = QMenu(self)
        m.addAction("連線", lambda: self.connect_bookmark(bm["id"]))
        m.addAction("編輯書籤…", self.edit_bookmark)
        if bm.get("has_pw"):
            m.addAction("忘記密碼", lambda: self._forget(bm))
        m.addAction("刪除書籤", self.delete_bookmark)
        m.exec(self.bm_list.viewport().mapToGlobal(pos))

    def _forget(self, bm):
        forget_password(bm)
        save_config(self.cfg)
        self._show_bookmarks()

    def _same_server(self, a, b):
        return (a["host"].lower(), int(a.get("port", 21)), a.get("user", "")) == \
               (b["host"].lower(), int(b.get("port", 21)), b.get("user", ""))

    def remember_login(self, bm, password):
        """登入成功後呼叫：新增或更新書籤並儲存密碼。"""
        existing = self._find_bm(bm.get("id")) or next(
            (b for b in self.cfg["bookmarks"] if self._same_server(b, bm)), None)
        if existing is None:
            existing = dict(bm)
            self.cfg["bookmarks"].append(existing)
        else:
            nick = existing.get("nickname")
            if existing.get("user") != bm.get("user") or existing.get("host") != bm.get("host"):
                forget_password(existing)
            existing.update({k: v for k, v in bm.items() if k != "id"})
            if not existing.get("nickname"):
                existing["nickname"] = nick or ""
        where = set_password(existing, password)
        save_config(self.cfg)
        self.bm = existing
        if where:
            self.status.showMessage(f"已記住 {existing.get('user')}@{existing['host']} 的帳號密碼（存在{where}）", 6000)
        return existing

    def _save_from_dialog(self, d, bm=None):
        new = d.bookmark()
        target = bm if bm is not None else dict(new)
        if bm is not None:
            if (bm.get("user"), bm.get("host"), bm.get("port")) != (new["user"], new["host"], new["port"]):
                forget_password(bm)
            bm.update({k: v for k, v in new.items() if k != "id"})
        else:
            self.cfg["bookmarks"].append(target)
        if new["remember"] and d.pw.text():
            set_password(target, d.pw.text())
        elif not new["remember"]:
            forget_password(target)
        save_config(self.cfg)
        self._show_bookmarks()

    def new_bookmark(self):
        d = ConnectDialog(self, title="新增書籤")
        d.remember.setChecked(True)
        d.findChild(QDialogButtonBox).button(QDialogButtonBox.Ok).setText("儲存")
        if d.exec():
            self._save_from_dialog(d)

    def edit_bookmark(self):
        it = self.bm_list.currentItem()
        bm = it and self._find_bm(it.data(Qt.UserRole))
        if not bm:
            return
        d = ConnectDialog(self, dict(bm, password=get_password(bm), remember=bm.get("has_pw", True)),
                          title="編輯書籤")
        d.findChild(QDialogButtonBox).button(QDialogButtonBox.Ok).setText("儲存")
        if d.exec():
            self._save_from_dialog(d, bm)

    def delete_bookmark(self):
        it = self.bm_list.currentItem()
        bm = it and self._find_bm(it.data(Qt.UserRole))
        if bm and QMessageBox.question(self, APP_NAME, f"刪除書籤「{bm.get('nickname') or bm['host']}」？\n（儲存的密碼也會一起刪除）") == QMessageBox.Yes:
            forget_password(bm)
            self.cfg["bookmarks"].remove(bm)
            save_config(self.cfg)
            self._show_bookmarks()

    def _ask_password(self, bm, message=None):
        d = ConnectDialog(self, dict(bm, remember=True), title="輸入密碼")
        if message:
            d.setWindowTitle(message)
        d.pw.setFocus()
        if not d.exec():
            return None
        new = d.bookmark()
        new["id"] = bm["id"]
        return new, d.pw.text(), new["remember"]

    def connect_bookmark(self, bid):
        bm = self._find_bm(bid)
        if not bm:
            return
        pw = get_password(bm) if bm.get("user") else ""
        if bm.get("user") and not pw:
            r = self._ask_password(bm)
            if not r:
                return
            new, pw, remember = r
            self._connect(new, pw, remember=remember)
            return
        self._connect(bm, pw, remember=False, saved=True)

    # ---------- 連線 ----------
    def open_connection(self):
        d = ConnectDialog(self)
        if not d.exec():
            return
        bm = d.bookmark()
        self._connect(bm, d.pw.text(), remember=bm["remember"])

    def _connect(self, bm, password, remember=False, saved=False):
        self.disconnect(quiet=True)
        c = FTPClient(bm["host"], bm.get("port", 21), bm.get("user", ""), password,
                      bm.get("tls", False), bm.get("encoding", "utf-8"), bm.get("passive", True))
        self.status.showMessage(f"正在連線到 {bm['host']}…")
        self.setWindowTitle(f"{bm.get('nickname') or bm['host']} — {APP_NAME}")
        start = bm.get("path") or None

        def work():
            with self.lock:
                c.connect()
                if start:
                    c.cwd(start)
                p = c.pwd()
                return p, c.listdir(p)

        def ok(res):
            self.client, self.bm = c, bm
            self.tm.conn = c
            self.lock_label.setText("🔒 已加密 (TLS)" if bm.get("tls") else "未加密")
            self.history, self.future = [], []
            self.stack.setCurrentIndex(1)
            self._populate(res[0], res[1])
            if remember:
                self.remember_login(bm, password)

        def err(e):
            self.setWindowTitle(APP_NAME)
            self.status.showMessage("連線失敗")
            auth = str(e).startswith("530") or "login" in str(e).lower()
            if auth and bm.get("user"):
                hint = "（儲存的密碼可能已經變更）" if saved else ""
                QMessageBox.warning(self, "登入失敗", f"帳號或密碼不正確{hint}，請重新輸入。\n\n伺服器回應：{e}")
                base = self._find_bm(bm.get("id")) or bm
                r = self._ask_password(base)
                if r:
                    new, pw, rem = r
                    self._connect(new, pw, remember=rem)
                return
            QMessageBox.critical(self, "無法連線", f"無法連線到 {bm['host']}：\n{e}")
        self._bg(work, ok, err)

    def disconnect(self, quiet=False):
        if self.client:
            c = self.client
            threading.Thread(target=lambda: self._close(c), daemon=True).start()
        self.client = None
        self.model.removeRows(0, self.model.rowCount())
        self.lock_label.setText("")
        self.setWindowTitle(APP_NAME)
        self._update_actions()
        if not quiet:
            self._show_bookmarks()

    def _close(self, c):
        with self.lock:
            c.close()

    # ---------- 背景工作 ----------
    def _bg(self, fn, ok, err=None):
        self.req += 1
        rid = self.req
        self.pending[rid] = (ok, err)

        def run():
            try:
                self.lister.done.emit(rid, "", fn(), None)
            except Exception as e:  # noqa: BLE001
                self.lister.done.emit(rid, "", None, e)
        threading.Thread(target=run, daemon=True).start()

    def _listed(self, rid, _path, res, error):
        ok, err = self.pending.pop(rid, (None, None))
        if error is not None:
            if err:
                err(error)
            else:
                self.status.showMessage(f"錯誤：{error}")
                QMessageBox.warning(self, APP_NAME, str(error))
        elif ok:
            ok(res)

    # ---------- 瀏覽 ----------
    def _make_row(self, parent_path, e):
        path = posixpath.join(parent_path, e.name)
        icon = self.style().standardIcon(QStyle.SP_DirIcon if e.is_dir else QStyle.SP_FileIcon)
        name = QStandardItem(icon, e.name)
        name.setData(path, ROLE_PATH)
        name.setData(e.is_dir, ROLE_ISDIR)
        name.setData(e.size, ROLE_SIZE)
        name.setData(e.name.lower(), ROLE_SORT)
        size = QStandardItem("--" if e.is_dir else human_size(e.size))
        size.setData(-1 if e.is_dir else e.size, ROLE_SORT)
        size.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
        mod = QStandardItem(e.modified)
        mod.setData(e.modified, ROLE_SORT)
        if e.is_dir:
            name.setData(False, ROLE_LOADED)
            name.appendRow([QStandardItem("載入中…"), QStandardItem(""), QStandardItem("")])
        return [name, size, mod]

    def _populate(self, path, entries):
        self.cwd = path
        self.model.removeRows(0, self.model.rowCount())
        for e in entries:
            self.model.appendRow(self._make_row(path, e))
        self.path_box.blockSignals(True)
        self.path_box.clear()
        parts = [p for p in path.split("/") if p]
        crumbs = ["/" + "/".join(parts[:i]) for i in range(len(parts), -1, -1)]
        self.path_box.addItems(crumbs)
        self.path_box.setCurrentIndex(0)
        self.path_box.blockSignals(False)
        self.search.clear()
        self._update_actions()
        self._update_status()

    def _update_status(self):
        if self.stack.currentIndex() != 1:
            return
        n = self.model.rowCount()
        sel = self.tree.selectionModel().selectedRows(0)
        msg = f"{n} 個項目"
        if sel:
            total = sum((i.data(ROLE_SIZE) or 0) for i in sel if not i.data(ROLE_ISDIR))
            msg += f"　已選取 {len(sel)} 個（{human_size(total)}）"
        if mac_drag.AVAILABLE:
            msg += "　·　拖到桌面或 Finder 資料夾即可下載"
        self.status.showMessage(msg)

    def change_dir(self, path, record=True):
        if not self.client or not path:
            return
        c = self.client
        prev = self.cwd

        def work():
            with self.lock:
                p = c.cwd(path)
                return p, c.listdir(p)

        def ok(res):
            if record and res[0] != prev:
                self.history.append(prev)
                self.future.clear()
            self._populate(*res)
        self.status.showMessage(f"讀取 {path}…")
        self._bg(work, ok)

    def refresh(self):
        self.change_dir(self.cwd, record=False)

    def go_up(self):
        if self.cwd != "/":
            self.change_dir(posixpath.dirname(self.cwd.rstrip("/")) or "/")

    def go_back(self):
        if self.history:
            self.future.append(self.cwd)
            self.change_dir(self.history.pop(), record=False)

    def go_forward(self):
        if self.future:
            self.history.append(self.cwd)
            self.change_dir(self.future.pop(), record=False)

    def _src(self, proxy_index):
        return self.model.itemFromIndex(self.proxy.mapToSource(proxy_index.siblingAtColumn(0)))

    def _expand(self, pidx):
        item = self._src(pidx)
        if item is None or item.data(ROLE_LOADED) is not False:
            return
        item.setData(True, ROLE_LOADED)
        path = item.data(ROLE_PATH)
        c = self.client

        def work():
            with self.lock:
                return c.listdir(path)

        def ok(entries):
            try:
                item.rowCount()
            except RuntimeError:  # 項目已被移除（例如換了資料夾）
                return
            item.removeRows(0, item.rowCount())
            for e in entries:
                item.appendRow(self._make_row(path, e))
            if not entries:
                ph = QStandardItem("（空資料夾）")
                ph.setEnabled(False)
                item.appendRow([ph, QStandardItem(""), QStandardItem("")])

        def err(e):
            item.setData(False, ROLE_LOADED)
            self.status.showMessage(f"無法開啟 {path}：{e}")
        self._bg(work, ok, err)

    def _double(self, pidx):
        item = self._src(pidx)
        if item is None or item.data(ROLE_PATH) is None:
            return
        if item.data(ROLE_ISDIR):
            self.change_dir(item.data(ROLE_PATH))
        else:
            self.download_selected()

    def _filter(self, text):
        self.proxy.setFilterFixedString(text)

    # ---------- 下載 ----------
    def _selected_items(self):
        items = []
        for pidx in self.tree.selectionModel().selectedRows(0):
            it = self._src(pidx)
            if it is not None and it.data(ROLE_PATH):
                items.append(it)
        # 已選了資料夾時，不重複下載它底下被選取的項目
        dirs = [i.data(ROLE_PATH) + "/" for i in items if i.data(ROLE_ISDIR)]
        return [i for i in items if not any(i.data(ROLE_PATH).startswith(d) for d in dirs)]

    def _default_dest(self):
        return self.cfg.get("dest") or os.path.expanduser("~/Downloads")

    def _queue(self, items, dest_dir):
        os.makedirs(dest_dir, exist_ok=True)
        for it in items:
            name = it.text()
            t = Transfer(name, it.data(ROLE_PATH), bool(it.data(ROLE_ISDIR)),
                         os.path.join(dest_dir, name), it.data(ROLE_SIZE) or 0)
            t.conn = self.client
            self.tm.transfers[t.id] = t
            self.tm.order.append(t.id)
            self.tm.added.emit(t.id)
            threading.Thread(target=self.tm.safe_run, args=(t,), daemon=True).start()

    def download_selected(self):
        items = self._selected_items()
        if not items:
            self.status.showMessage("請先選取要下載的檔案或資料夾")
            return
        self._queue(items, self._default_dest())

    def download_to(self):
        items = self._selected_items()
        if not items:
            self.status.showMessage("請先選取要下載的檔案或資料夾")
            return
        d = QFileDialog.getExistingDirectory(self, "下載到…", self._default_dest())
        if d:
            self.cfg["dest"] = d
            save_config(self.cfg)
            self._queue(items, d)

    def _drag(self, _idxs):
        items = self._selected_items()
        if not items or not self.client:
            return
        if not mac_drag.AVAILABLE:
            self.status.showMessage("拖曳下載只支援 macOS，請用「下載」或「下載到…」")
            return
        entries = [{"name": it.text(), "is_dir": bool(it.data(ROLE_ISDIR)),
                    "remote_path": it.data(ROLE_PATH), "size": it.data(ROLE_SIZE) or 0} for it in items]
        conn = self.client

        def download(entry, local_path):
            # 由 Finder 在背景執行緒呼叫；下載完成才回報給 Finder
            t = Transfer(entry["name"], entry["remote_path"], entry["is_dir"], local_path, entry["size"])
            t.conn = conn
            self.tm.add(t, wait=True)
        try:
            ok = mac_drag.start_drag(int(self.winId()), entries, download)
        except Exception as e:  # noqa: BLE001
            ok = False
            self.status.showMessage(f"無法開始拖曳：{e}")
        if not ok:
            self.status.showMessage("無法開始拖曳，請改用「下載」按鈕")

    def show_transfers(self):
        self.transfers_win.show()
        self.transfers_win.raise_()
        self.transfers_win.activateWindow()

    def show_info(self):
        items = self._selected_items()
        if not items:
            return
        it = items[0]
        url = f"{'ftps' if self.bm.get('tls') else 'ftp'}://{self.bm['host']}:{self.bm.get('port', 21)}{it.data(ROLE_PATH)}"
        idx = it.index()
        mod = self.model.itemFromIndex(idx.siblingAtColumn(2)).text()
        QMessageBox.information(self, "資訊",
                                f"名稱：{it.text()}\n種類：{'資料夾' if it.data(ROLE_ISDIR) else '檔案'}\n"
                                f"大小：{'--' if it.data(ROLE_ISDIR) else human_size(it.data(ROLE_SIZE))}"
                                f"（{it.data(ROLE_SIZE) or 0:,} 位元組）\n修改日期：{mod}\n網址：{url}")

    def _file_menu(self, pos):
        if not self.client:
            return
        m = QMenu(self)
        items = self._selected_items()
        if items:
            m.addAction("下載", self.download_selected)
            m.addAction("下載到…", self.download_to)
            if len(items) == 1 and items[0].data(ROLE_ISDIR):
                m.addAction("進入資料夾", lambda: self.change_dir(items[0].data(ROLE_PATH)))
            m.addAction("複製網址", self._copy_url)
            m.addAction("資訊", self.show_info)
            m.addSeparator()
        m.addAction("重新整理", self.refresh)
        m.exec(self.tree.viewport().mapToGlobal(pos))

    def _copy_url(self):
        base = f"{'ftps' if self.bm.get('tls') else 'ftp'}://{self.bm['host']}:{self.bm.get('port', 21)}"
        QApplication.clipboard().setText("\n".join(base + i.data(ROLE_PATH) for i in self._selected_items()))

    def closeEvent(self, ev):
        running = [t for t in self.tm.transfers.values() if t.state in ("queued", "running")]
        if running and QMessageBox.question(self, APP_NAME, f"還有 {len(running)} 個下載進行中，確定要結束嗎？") != QMessageBox.Yes:
            ev.ignore()
            return
        for t in running:
            t.cancel.set()
        self.transfers_win.close()
        ev.accept()


def _selftest():
    """CI 用：確認打包後的 App 能載入 Qt 與 macOS 拖曳元件。"""
    app = QApplication(sys.argv)
    w = MainWindow()
    w.show()
    print("Qt OK")
    if IS_MAC:
        assert mac_drag.AVAILABLE, mac_drag._ERROR
        out = mac_drag.selftest(lambda entry, path: open(path, "w").write("ok"))
        assert open(out).read() == "ok"
        print("mac_drag OK")
    QTimer.singleShot(500, app.quit)
    app.exec()
    print("SELFTEST PASSED")


def main():
    if os.environ.get("FTPDL_SELFTEST"):
        _selftest()
        return
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    w = MainWindow()
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
