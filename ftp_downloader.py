#!/usr/bin/env python3
"""FTP 下載器（Mac 桌面版）— Python 3 + tkinter，免安裝其他套件。"""
import json
import os
import posixpath
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox, filedialog

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ftp_core import FTPClient, Cancelled, human_size  # noqa: E402

CONFIG_PATH = os.path.expanduser("~/.ftp_downloader.json")
ENCODINGS = ["utf-8", "big5", "cp950", "gbk", "latin-1"]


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


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("FTP 下載器")
        self.geometry("900x620")
        self.minsize(720, 480)
        self.cfg = load_config()
        self.client = None
        self.entries = []
        self.ui_queue = queue.Queue()
        self.cancel_flag = threading.Event()
        self.downloading = False
        self._build()
        self.after(100, self._drain_queue)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---------------- 介面 ----------------
    def _build(self):
        pad = {"padx": 4, "pady": 3}
        conn = ttk.LabelFrame(self, text="連線設定")
        conn.pack(fill="x", padx=8, pady=6)

        self.v_host = tk.StringVar(value=self.cfg.get("host", ""))
        self.v_port = tk.StringVar(value=str(self.cfg.get("port", 21)))
        self.v_user = tk.StringVar(value=self.cfg.get("user", ""))
        self.v_pass = tk.StringVar()
        self.v_tls = tk.BooleanVar(value=self.cfg.get("tls", False))
        self.v_passive = tk.BooleanVar(value=self.cfg.get("passive", True))
        self.v_enc = tk.StringVar(value=self.cfg.get("encoding", "utf-8"))

        ttk.Label(conn, text="主機").grid(row=0, column=0, **pad, sticky="e")
        ttk.Entry(conn, textvariable=self.v_host, width=26).grid(row=0, column=1, **pad)
        ttk.Label(conn, text="埠").grid(row=0, column=2, **pad, sticky="e")
        ttk.Entry(conn, textvariable=self.v_port, width=6).grid(row=0, column=3, **pad)
        ttk.Label(conn, text="帳號").grid(row=0, column=4, **pad, sticky="e")
        ttk.Entry(conn, textvariable=self.v_user, width=14).grid(row=0, column=5, **pad)
        ttk.Label(conn, text="密碼").grid(row=0, column=6, **pad, sticky="e")
        pw = ttk.Entry(conn, textvariable=self.v_pass, width=14, show="•")
        pw.grid(row=0, column=7, **pad)
        pw.bind("<Return>", lambda e: self.connect())

        ttk.Checkbutton(conn, text="FTPS 加密 (TLS)", variable=self.v_tls).grid(row=1, column=1, **pad, sticky="w")
        ttk.Checkbutton(conn, text="被動模式", variable=self.v_passive).grid(row=1, column=2, columnspan=2, **pad, sticky="w")
        ttk.Label(conn, text="檔名編碼").grid(row=1, column=4, **pad, sticky="e")
        ttk.Combobox(conn, textvariable=self.v_enc, values=ENCODINGS, width=10).grid(row=1, column=5, **pad, sticky="w")
        self.btn_connect = ttk.Button(conn, text="連線", command=self.connect)
        self.btn_connect.grid(row=1, column=6, **pad)
        self.btn_disconnect = ttk.Button(conn, text="中斷", command=self.disconnect, state="disabled")
        self.btn_disconnect.grid(row=1, column=7, **pad)
        ttk.Label(conn, text="（帳號留空 = 匿名登入）", foreground="gray").grid(row=2, column=1, columnspan=4, sticky="w", padx=4)

        # 路徑列
        nav = ttk.Frame(self)
        nav.pack(fill="x", padx=8)
        ttk.Button(nav, text="⬆ 上一層", command=self.go_up).pack(side="left")
        ttk.Button(nav, text="↻ 重新整理", command=self.refresh).pack(side="left", padx=4)
        ttk.Label(nav, text="遠端路徑：").pack(side="left", padx=(10, 0))
        self.v_path = tk.StringVar(value="/")
        pe = ttk.Entry(nav, textvariable=self.v_path)
        pe.pack(side="left", fill="x", expand=True)
        pe.bind("<Return>", lambda e: self.change_dir(self.v_path.get()))

        # 檔案列表
        lf = ttk.Frame(self)
        lf.pack(fill="both", expand=True, padx=8, pady=6)
        cols = ("size", "modified")
        self.tree = ttk.Treeview(lf, columns=cols, selectmode="extended")
        self.tree.heading("#0", text="名稱")
        self.tree.heading("size", text="大小")
        self.tree.heading("modified", text="修改時間")
        self.tree.column("#0", width=480)
        self.tree.column("size", width=110, anchor="e")
        self.tree.column("modified", width=160)
        sb = ttk.Scrollbar(lf, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.bind("<Double-1>", self._on_double)
        self.tree.bind("<Return>", self._on_double)

        # 下載區
        dl = ttk.LabelFrame(self, text="下載")
        dl.pack(fill="x", padx=8, pady=(0, 6))
        self.v_dest = tk.StringVar(value=self.cfg.get("dest", os.path.expanduser("~/Downloads")))
        ttk.Label(dl, text="存到").grid(row=0, column=0, **pad)
        ttk.Entry(dl, textvariable=self.v_dest, width=60).grid(row=0, column=1, **pad, sticky="we")
        ttk.Button(dl, text="選擇資料夾…", command=self.pick_dest).grid(row=0, column=2, **pad)
        self.v_resume = tk.BooleanVar(value=True)
        ttk.Checkbutton(dl, text="續傳（已下載一半的檔案接著下載）", variable=self.v_resume).grid(row=1, column=1, sticky="w", **pad)
        self.btn_download = ttk.Button(dl, text="⬇ 下載選取項目", command=self.download_selected, state="disabled")
        self.btn_download.grid(row=1, column=2, **pad)
        self.btn_cancel = ttk.Button(dl, text="取消", command=self.cancel_download, state="disabled")
        self.btn_cancel.grid(row=1, column=3, **pad)
        dl.columnconfigure(1, weight=1)

        self.v_file_label = tk.StringVar(value="")
        ttk.Label(dl, textvariable=self.v_file_label).grid(row=2, column=0, columnspan=4, sticky="w", **pad)
        self.pb_file = ttk.Progressbar(dl, maximum=100)
        self.pb_file.grid(row=3, column=0, columnspan=4, sticky="we", **pad)
        self.v_total_label = tk.StringVar(value="")
        ttk.Label(dl, textvariable=self.v_total_label).grid(row=4, column=0, columnspan=4, sticky="w", **pad)
        self.pb_total = ttk.Progressbar(dl, maximum=100)
        self.pb_total.grid(row=5, column=0, columnspan=4, sticky="we", **pad)

        self.v_status = tk.StringVar(value="尚未連線")
        ttk.Label(self, textvariable=self.v_status, relief="sunken", anchor="w").pack(fill="x", side="bottom")

    # ---------------- 背景工作 ----------------
    def _bg(self, fn, on_ok=None, on_err=None):
        def run():
            try:
                res = fn()
                self.ui_queue.put(lambda: on_ok and on_ok(res))
            except Exception as e:  # noqa: BLE001
                err = e
                self.ui_queue.put(lambda: (on_err or self._show_error)(err))
        threading.Thread(target=run, daemon=True).start()

    def _drain_queue(self):
        try:
            while True:
                self.ui_queue.get_nowait()()
        except queue.Empty:
            pass
        self.after(80, self._drain_queue)

    def _show_error(self, e):
        self.v_status.set(f"錯誤：{e}")
        messagebox.showerror("錯誤", str(e))

    # ---------------- 連線 ----------------
    def connect(self):
        host = self.v_host.get().strip()
        if not host:
            messagebox.showwarning("提示", "請輸入主機位址")
            return
        if host.lower().startswith("ftp://"):
            host = host[6:].strip("/")
            self.v_host.set(host)
        self.disconnect(silent=True)
        self.client = FTPClient(host, self.v_port.get(), self.v_user.get().strip(), self.v_pass.get(),
                                self.v_tls.get(), self.v_enc.get() or "utf-8", self.v_passive.get())
        self.v_status.set(f"連線到 {host} 中…")
        self.btn_connect.config(state="disabled")

        def ok(welcome):
            self.btn_connect.config(state="normal")
            self.btn_disconnect.config(state="normal")
            self.btn_download.config(state="normal")
            self.v_status.set(f"已連線：{host}")
            self.cfg.update(host=host, port=self.v_port.get(), user=self.v_user.get().strip(),
                            tls=self.v_tls.get(), passive=self.v_passive.get(), encoding=self.v_enc.get())
            save_config(self.cfg)
            self.refresh()

        def err(e):
            self.btn_connect.config(state="normal")
            self.client = None
            self._show_error(f"無法連線：{e}")
        self._bg(self.client.connect, ok, err)

    def disconnect(self, silent=False):
        if self.client:
            c = self.client
            self.client = None
            threading.Thread(target=c.close, daemon=True).start()
        self.tree.delete(*self.tree.get_children())
        self.btn_disconnect.config(state="disabled")
        self.btn_download.config(state="disabled")
        if not silent:
            self.v_status.set("已中斷連線")

    # ---------------- 瀏覽 ----------------
    def change_dir(self, path):
        if not self.client:
            return
        c = self.client

        def work():
            p = c.cwd(path)
            return p, c.listdir(p)
        self.v_status.set(f"讀取 {path} …")
        self._bg(work, self._show_listing)

    def refresh(self):
        if not self.client:
            return
        c = self.client

        def work():
            p = c.pwd()
            return p, c.listdir(p)
        self._bg(work, self._show_listing)

    def go_up(self):
        cur = self.v_path.get() or "/"
        self.change_dir(posixpath.dirname(cur.rstrip("/")) or "/")

    def _show_listing(self, res):
        path, entries = res
        self.v_path.set(path)
        self.entries = entries
        self.tree.delete(*self.tree.get_children())
        for i, e in enumerate(entries):
            icon = "📁 " if e.is_dir else "📄 "
            self.tree.insert("", "end", iid=str(i), text=icon + e.name,
                             values=("" if e.is_dir else human_size(e.size), e.modified))
        self.v_status.set(f"{path}　共 {len(entries)} 個項目")

    def _on_double(self, _evt):
        sel = self.tree.selection()
        if not sel:
            return
        e = self.entries[int(sel[0])]
        if e.is_dir:
            self.change_dir(posixpath.join(self.v_path.get(), e.name))
        else:
            self.download_selected()

    # ---------------- 下載 ----------------
    def pick_dest(self):
        d = filedialog.askdirectory(initialdir=self.v_dest.get() or os.path.expanduser("~"))
        if d:
            self.v_dest.set(d)

    def download_selected(self):
        if not self.client or self.downloading:
            return
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("提示", "請先在列表中選取要下載的檔案或資料夾（可按住 ⌘ 多選）")
            return
        dest = self.v_dest.get().strip() or os.path.expanduser("~/Downloads")
        os.makedirs(dest, exist_ok=True)
        self.cfg["dest"] = dest
        save_config(self.cfg)
        cwd = self.v_path.get()
        chosen = [self.entries[int(i)] for i in sel]
        resume = self.v_resume.get()
        worker_client = self.client.clone()
        self.cancel_flag.clear()
        self._set_downloading(True)
        threading.Thread(target=self._download_worker,
                         args=(worker_client, cwd, chosen, dest, resume), daemon=True).start()

    def _download_worker(self, c, cwd, chosen, dest, resume):
        post = self.ui_queue.put
        ok = skipped = failed = 0
        try:
            post(lambda: self.v_status.set("準備下載清單…"))
            c.connect()
            jobs = []  # (remote, local, size)
            for e in chosen:
                rp = posixpath.join(cwd, e.name)
                if e.is_dir:
                    for frp, rel, size in c.walk_files(rp):
                        jobs.append((frp, os.path.join(dest, e.name, *rel.split("/")), size))
                else:
                    jobs.append((rp, os.path.join(dest, e.name), e.size))
            total = sum(j[2] for j in jobs) or 1
            base_done = 0
            t0 = time.time()
            last_ui = [0.0]
            for idx, (rp, lp, size) in enumerate(jobs, 1):
                if self.cancel_flag.is_set():
                    raise Cancelled()
                name = posixpath.basename(rp)

                def prog(n, size=size, name=name, idx=idx, base=base_done):
                    now = time.time()
                    if now - last_ui[0] < 0.1 and n < size:
                        return
                    last_ui[0] = now
                    speed = (base + n) / max(now - t0, 0.001)
                    fpct = n * 100 / size if size else 0
                    tpct = (base + n) * 100 / total
                    post(lambda: self._update_progress(
                        f"[{idx}/{len(jobs)}] {name}　{human_size(n)} / {human_size(size)}", fpct,
                        f"總進度 {tpct:.0f}%　{human_size(base + n)} / {human_size(total)}　速度 {human_size(speed)}/s",
                        tpct))
                try:
                    r = c.download_file(rp, lp, size=size or None, resume=resume,
                                        progress=prog, cancel_flag=self.cancel_flag)
                    if r == "skipped":
                        skipped += 1
                    else:
                        ok += 1
                except Cancelled:
                    raise
                except Exception as ex:  # noqa: BLE001
                    failed += 1
                    msg = f"下載失敗：{name}（{ex}）"
                    post(lambda m=msg: self.v_status.set(m))
                base_done += size
            summary = f"完成！成功 {ok} 個，已存在略過 {skipped} 個，失敗 {failed} 個。存放於：{dest}"
            post(lambda: self._finish(summary, dest, done=True))
        except Cancelled:
            post(lambda: self._finish("已取消下載（再次下載會從中斷處續傳）", dest))
        except Exception as ex:  # noqa: BLE001
            post(lambda e=ex: self._finish(f"下載錯誤：{e}", dest))
        finally:
            c.close()

    def _update_progress(self, flabel, fpct, tlabel, tpct):
        self.v_file_label.set(flabel)
        self.pb_file["value"] = fpct
        self.v_total_label.set(tlabel)
        self.pb_total["value"] = tpct

    def _finish(self, msg, dest, done=False):
        self._set_downloading(False)
        self.v_status.set(msg)
        if done:
            self.pb_total["value"] = 100
            if messagebox.askyesno("下載完成", msg + "\n\n要打開資料夾嗎？"):
                subprocess.run(["open" if sys.platform == "darwin" else "xdg-open", dest])

    def _set_downloading(self, on):
        self.downloading = on
        self.btn_download.config(state="disabled" if on else ("normal" if self.client else "disabled"))
        self.btn_cancel.config(state="normal" if on else "disabled")

    def cancel_download(self):
        self.cancel_flag.set()
        self.v_status.set("取消中…")

    def _on_close(self):
        self.cancel_flag.set()
        if self.client:
            self.client.close()
        self.destroy()


if __name__ == "__main__":
    App().mainloop()
