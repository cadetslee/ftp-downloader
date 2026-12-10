"""FTP 下載核心功能（不含介面），可單獨測試。"""
import ftplib
import os
import posixpath
from dataclasses import dataclass


@dataclass
class RemoteEntry:
    name: str
    is_dir: bool
    size: int = 0
    modified: str = ""


class Cancelled(Exception):
    pass


class FTPClient:
    def __init__(self, host, port=21, user="", password="", use_tls=False,
                 encoding="utf-8", passive=True, timeout=30):
        self.host = host
        self.port = int(port or 21)
        self.user = user or "anonymous"
        self.password = password if user else (password or "anonymous@")
        self.use_tls = use_tls
        self.encoding = encoding
        self.passive = passive
        self.timeout = timeout
        self.ftp = None
        self.last_dir = "/"

    def clone(self):
        return FTPClient(self.host, self.port, self.user, self.password,
                         self.use_tls, self.encoding, self.passive, self.timeout)

    # ---------- 連線 ----------
    def connect(self):
        ftp = ftplib.FTP_TLS(timeout=self.timeout) if self.use_tls else ftplib.FTP(timeout=self.timeout)
        ftp.encoding = self.encoding
        ftp.connect(self.host, self.port)
        ftp.login(self.user, self.password)
        if self.use_tls:
            ftp.prot_p()
        ftp.set_pasv(self.passive)
        self.ftp = ftp
        return ftp.getwelcome()

    def close(self):
        if self.ftp:
            try:
                self.ftp.quit()
            except Exception:
                try:
                    self.ftp.close()
                except Exception:
                    pass
            self.ftp = None

    def pwd(self):
        return self.ftp.pwd()

    def cwd(self, path):
        self.ftp.cwd(path)
        self.last_dir = self.ftp.pwd()
        return self.last_dir

    # ---------- 列出目錄 ----------
    def listdir(self, path=None):
        path = path or self.ftp.pwd()
        try:
            entries = []
            for name, facts in self.ftp.mlsd(path, facts=["type", "size", "modify"]):
                t = facts.get("type", "")
                if t in ("cdir", "pdir") or name in (".", ".."):
                    continue
                entries.append(RemoteEntry(
                    name=name,
                    is_dir=(t == "dir"),
                    size=int(facts.get("size", 0) or 0),
                    modified=_fmt_modify(facts.get("modify", "")),
                ))
        except ftplib.error_perm:
            entries = self._list_fallback(path)
        entries.sort(key=lambda e: (not e.is_dir, e.name.lower()))
        return entries

    def _list_fallback(self, path):
        lines = []
        self.ftp.retrlines("LIST " + path if path else "LIST", lines.append)
        entries = []
        for line in lines:
            e = _parse_list_line(line)
            if e and e.name not in (".", ".."):
                entries.append(e)
        return entries

    # ---------- 下載 ----------
    def download_file(self, remote_path, local_path, size=None, resume=True,
                      progress=None, cancel_flag=None):
        """下載單一檔案。progress(已下載位元組數)；可續傳。"""
        os.makedirs(os.path.dirname(local_path) or ".", exist_ok=True)
        if size is None:
            try:
                self.ftp.voidcmd("TYPE I")
                size = self.ftp.size(remote_path) or 0
            except Exception:
                size = 0
        offset = 0
        if resume and os.path.exists(local_path):
            offset = os.path.getsize(local_path)
            if size and offset >= size:
                if progress:
                    progress(size)
                return "skipped"
        mode = "ab" if offset else "wb"
        done = [offset]
        with open(local_path, mode) as f:
            def cb(chunk):
                if cancel_flag and cancel_flag.is_set():
                    raise Cancelled()
                f.write(chunk)
                done[0] += len(chunk)
                if progress:
                    progress(done[0])
            try:
                self.ftp.retrbinary("RETR " + remote_path, cb, blocksize=64 * 1024,
                                    rest=offset or None)
            except Cancelled:
                # 取消後控制連線狀態不可靠，直接重新連線
                self._reconnect()
                raise
        return "resumed" if offset else "ok"

    def _reconnect(self):
        cur = self.last_dir
        try:
            if self.ftp:
                self.ftp.close()
        except Exception:
            pass
        self.ftp = None
        self.connect()
        try:
            self.ftp.cwd(cur)
        except Exception:
            pass

    def walk_files(self, remote_dir):
        """遞迴列出資料夾內所有檔案 -> [(遠端路徑, 相對路徑, 大小)]"""
        result = []
        stack = [(remote_dir, "")]
        while stack:
            rdir, rel = stack.pop()
            for e in self.listdir(rdir):
                rp = posixpath.join(rdir, e.name)
                rr = posixpath.join(rel, e.name) if rel else e.name
                if e.is_dir:
                    stack.append((rp, rr))
                else:
                    result.append((rp, rr, e.size))
        return result


def _fmt_modify(m):
    if len(m) >= 12:
        return f"{m[0:4]}-{m[4:6]}-{m[6:8]} {m[8:10]}:{m[10:12]}"
    return m


def _parse_list_line(line):
    """解析 Unix 或 Windows(IIS) 格式的 LIST 輸出。"""
    parts = line.split(None, 8)
    if len(parts) >= 9 and parts[0][:1] in "-dl":
        is_dir = parts[0].startswith("d")
        name = parts[8]
        if parts[0].startswith("l") and " -> " in name:
            name = name.split(" -> ")[0]
            is_dir = True  # 先當資料夾處理，進入失敗會顯示錯誤
        try:
            size = int(parts[4])
        except ValueError:
            size = 0
        return RemoteEntry(name, is_dir, 0 if is_dir else size, " ".join(parts[5:8]))
    parts = line.split(None, 3)
    if len(parts) == 4 and parts[0][:1].isdigit():  # Windows: 12-01-24  10:00AM <DIR> name
        is_dir = parts[2].upper() == "<DIR>"
        size = 0 if is_dir else int(parts[2]) if parts[2].isdigit() else 0
        return RemoteEntry(parts[3], is_dir, size, parts[0] + " " + parts[1])
    return None


def human_size(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def run_transfer(client, remote_path, is_dir, local_path, size=0, resume=True,
                 cancel_flag=None, on_progress=None):
    """下載一個檔案或整個資料夾到 local_path（檔案時為完整檔案路徑，資料夾時為要建立的資料夾路徑）。
    on_progress(已下載位元組, 總位元組, 目前檔名)。回傳 (成功數, 略過數)。
    client 必須已連線，且只給這個傳輸使用。"""
    if is_dir:
        os.makedirs(local_path, exist_ok=True)
        jobs = [(rp, os.path.join(local_path, *rel.split("/")), sz)
                for rp, rel, sz in client.walk_files(remote_path)]
    else:
        jobs = [(remote_path, local_path, size)]
    total = sum(j[2] for j in jobs)
    base = 0
    ok = skipped = 0
    for rp, lp, sz in jobs:
        if cancel_flag is not None and cancel_flag.is_set():
            raise Cancelled()
        name = posixpath.basename(rp)

        def prog(n, base=base, name=name):
            if on_progress:
                on_progress(base + n, total, name)
        r = client.download_file(rp, lp, size=sz or None, resume=resume,
                                 progress=prog, cancel_flag=cancel_flag)
        if r == "skipped":
            skipped += 1
        else:
            ok += 1
        base += sz
        if on_progress:
            on_progress(base, total, name)
    return ok, skipped
