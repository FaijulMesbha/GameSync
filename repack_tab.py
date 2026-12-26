import os
import re
import glob
import time
import queue
import signal
import struct
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import zlib
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

from gamesync import human

SOURCE_DEFAULT = "/mnt/hdd/Games"
HOME = os.path.expanduser("~")
PREFIX_ROOT = HOME + "/.local/share/gamesync/prefixes"
DXVK_ROOT = HOME + "/.local/share/lutris/runtime/dxvk"
DXVK_OVERRIDES = "mscoree,mshtml=;d3d8,d3d9,d3d10core,d3d11,dxgi=n"
DXVK_LAUNCHER_OVERRIDES = "mscoree,mshtml=;d3d8,d3d9,d3d10core,d3d11,dxgi=n"
LAUNCHER_DIR = HOME + "/.local/share/gamesync/launchers"
LOG_DIR = HOME + "/.local/share/gamesync/logs"
LUTRIS_WINE_DIR = HOME + "/.local/share/lutris/runners/wine"
PREFERRED_WINE = LUTRIS_WINE_DIR + "/wine-ge-8-26-x86_64/bin/wine"
LUTRIS_DB = HOME + "/.local/share/lutris/pga.db"
LUTRIS_GAMES_DIR = HOME + "/.local/share/lutris/games"
APPLICATIONS_DIR = HOME + "/.local/share/applications"
STEAM_VDF_GLOB = os.path.expanduser("~/.local/share/Steam/userdata/*/config/shortcuts.vdf")
STEAM_UID = 432342134

EXE_EXCLUDE = ("unins", "setup", "vc_redist", "dxwebsetup", "quicksfv",
               "easyanticheat", "crashreport", "redist")


def find_main_exe(target):
    exe = None
    best_size = -1
    for root, _dirs, files in os.walk(target):
        for f in files:
            if not f.lower().endswith(".exe"):
                continue
            low = f.lower()
            if low.startswith(EXE_EXCLUDE) or "crash" in low:
                continue
            full = os.path.join(root, f)
            try:
                sz = os.path.getsize(full)
            except OSError:
                continue
            if sz > best_size:
                best_size = sz
                exe = full
    return exe


def _vdf_read_string(data, pos):
    end = data.index(b"\x00", pos)
    return data[pos:end].decode("utf-8", "replace"), end + 1


def _vdf_parse(data, pos):
    result = {}
    while pos < len(data):
        t = data[pos]
        pos += 1
        if t == 0x00:  # nested dict (recursion consumes its own 0x08 terminator)
            key, pos = _vdf_read_string(data, pos)
            value, pos = _vdf_parse(data, pos)
            result[key] = value
        elif t == 0x01:  # string
            key, pos = _vdf_read_string(data, pos)
            val, pos = _vdf_read_string(data, pos)
            result[key] = val
        elif t == 0x02:  # int32
            key, pos = _vdf_read_string(data, pos)
            result[key] = struct.unpack_from("<i", data, pos)[0]
            pos += 4
        elif t == 0x03:  # float32
            key, pos = _vdf_read_string(data, pos)
            result[key] = struct.unpack_from("<f", data, pos)[0]
            pos += 4
        elif t == 0x04:  # pointer (int16)
            key, pos = _vdf_read_string(data, pos)
            result[key] = _VInt(struct.unpack_from("<h", data, pos)[0], t)
            pos += 2
        elif t == 0x07:  # uint64
            key, pos = _vdf_read_string(data, pos)
            result[key] = _VInt(struct.unpack_from("<Q", data, pos)[0], t)
            pos += 8
        elif t == 0x0A:  # int64
            key, pos = _vdf_read_string(data, pos)
            result[key] = _VInt(struct.unpack_from("<q", data, pos)[0], t)
            pos += 8
        elif t == 0x08:  # end of enclosing dict
            break
        else:
            raise ValueError(f"unknown VDF type 0x{t:02x} at offset {pos - 1}")
    return result, pos


def vdf_read(path):
    with open(path, "rb") as f:
        data = f.read()
    result, _ = _vdf_parse(data, 0)
    return result


def _vdf_write_string(out, s):
    out.append(s.encode("utf-8"))
    out.append(b"\x00")


class _VInt(int):
    """int that remembers its original VDF type byte (0x02/0x04/0x07/0x0A)."""

    def __new__(cls, value, vtype):
        obj = super().__new__(cls, value)
        obj.vtype = vtype
        return obj


def _vdf_write_field(out, key, value):
    if isinstance(value, dict):
        out.append(b"\x00")
        _vdf_write_string(out, key)
        for k, v in value.items():
            _vdf_write_field(out, k, v)
        out.append(b"\x08")
    elif isinstance(value, bool):
        raise ValueError("bool not supported in VDF write")
    elif isinstance(value, int):
        vtype = getattr(value, "vtype", 0x02)
        fmt = {0x02: "<i", 0x04: "<h", 0x07: "<Q", 0x0A: "<q"}[vtype]
        out.append(bytes([vtype]))
        _vdf_write_string(out, key)
        out.append(struct.pack(fmt, value))
    elif isinstance(value, str):
        out.append(b"\x01")
        _vdf_write_string(out, key)
        _vdf_write_string(out, value)
    elif isinstance(value, float):
        out.append(b"\x03")
        _vdf_write_string(out, key)
        out.append(struct.pack("<f", value))
    else:
        raise ValueError(f"unsupported VDF value type {type(value)}")


def vdf_write(path, data):
    out = []
    for k, v in data.items():
        _vdf_write_field(out, k, v)
    out.append(b"\x08")
    blob = b"".join(out)
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".shortcuts-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(blob)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def steam_running():
    try:
        rc = subprocess.run(["pgrep", "-u", str(os.getuid()), "-x", "steam"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
        return rc == 0
    except Exception:
        return False


def _steam_vdf_path():
    matches = glob.glob(STEAM_VDF_GLOB)
    if matches:
        return matches[0]
    return None


def add_to_steam(name, exe_path, start_dir, vdf_path=None):
    if vdf_path is None:
        vdf_path = _steam_vdf_path()
    if not vdf_path or not os.path.isfile(vdf_path):
        return (False, "Steam shortcuts.vdf not found")
    if steam_running():
        return (False, "Steam is running")
    try:
        data = vdf_read(vdf_path)
    except Exception as e:
        return (False, f"Could not read Steam shortcuts.vdf: {e}")
    shortcuts = data.get("shortcuts")
    if not isinstance(shortcuts, dict):
        shortcuts = {}
        data["shortcuts"] = shortcuts

    # replace existing entry with same AppName, else append at next numeric key
    target_key = None
    for k, v in shortcuts.items():
        if isinstance(v, dict) and v.get("AppName") == name:
            target_key = k
            break
    if target_key is None:
        max_int = -1
        for k in shortcuts:
            try:
                max_int = max(max_int, int(k))
            except ValueError:
                pass
        target_key = str(max_int + 1)

    appid = zlib.crc32((exe_path + name).encode()) | 0x80000000
    if appid >= 0x80000000:
        appid = appid - 0x100000000
    entry = {
        "appid": appid,
        "AppName": name,
        "Exe": f'"{exe_path}"',
        "StartDir": f'"{start_dir}"',
        "icon": "",
        "ShortcutPath": "",
        "LaunchOptions": "",
        "IsHidden": 0,
        "AllowDesktopConfig": 1,
        "AllowOverlay": 1,
        "OpenVR": 0,
        "Devkit": 0,
        "DevkitGameID": "",
        "DevkitOverrideAppID": 0,
        "LastPlayTime": 0,
        "FlatpakAppID": "",
        "sortas": "",
        "tags": {},
    }
    shortcuts[target_key] = entry

    backup = f"{vdf_path}.bak.{int(time.time())}"
    try:
        shutil.copy2(vdf_path, backup)
    except OSError as e:
        return (False, f"Could not back up shortcuts.vdf: {e}")
    try:
        vdf_write(vdf_path, data)
    except Exception as e:
        return (False, f"Could not write shortcuts.vdf: {e}")
    return (True, f"Added '{name}' to Steam non-Steam shortcuts.")


def _rewrite_dir_ref(value, old_dir, new_dir):
    if not isinstance(value, str):
        return value
    quoted = len(value) >= 2 and value[0] == '"' and value[-1] == '"'
    raw = value[1:-1] if quoted else value
    old_cmp = old_dir.rstrip("/")
    trail = "/" if raw.endswith("/") and len(raw) > 1 else ""
    raw_cmp = raw.rstrip("/") if trail else raw
    if raw_cmp == old_cmp:
        new_raw = new_dir.rstrip("/") + trail
    elif raw_cmp.startswith(old_cmp + "/"):
        new_raw = new_dir.rstrip("/") + raw_cmp[len(old_cmp):] + trail
    else:
        return value
    return f'"{new_raw}"' if quoted else new_raw


def update_steam_paths(old_dir, new_dir, vdf_path=None):
    if vdf_path is None:
        vdf_path = _steam_vdf_path()
    if not vdf_path or not os.path.isfile(vdf_path):
        return "not_found"
    if steam_running():
        return "steam_running"
    try:
        data = vdf_read(vdf_path)
        shortcuts = data.get("shortcuts")
        changed = False
        if isinstance(shortcuts, dict):
            for v in shortcuts.values():
                if not isinstance(v, dict):
                    continue
                for field in ("Exe", "StartDir"):
                    oldval = v.get(field)
                    newval = _rewrite_dir_ref(oldval, old_dir, new_dir)
                    if newval != oldval:
                        v[field] = newval
                        changed = True
        if not changed:
            return "no_change"
        backup = f"{vdf_path}.bak.{int(time.time())}"
        shutil.copy2(vdf_path, backup)
        vdf_write(vdf_path, data)
        return "updated"
    except Exception as e:
        return f"error: {e}"


def _rewrite_text_files(pattern, old_dir, new_dir):
    count = 0
    for p in glob.glob(pattern):
        try:
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                txt = f.read()
            if old_dir not in txt:
                continue
            st = os.stat(p)
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(p), prefix=".gamesync-", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(txt.replace(old_dir, new_dir))
                os.chmod(tmp, st.st_mode & 0o7777)
                os.replace(tmp, p)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            count += 1
        except OSError:
            pass
    return count


def _update_lutris_db(old_dir, new_dir):
    if not os.path.isfile(LUTRIS_DB):
        return 0
    try:
        con = sqlite3.connect(LUTRIS_DB)
        updates = []
        for gid, d, e in con.execute("SELECT id, directory, executable FROM games").fetchall():
            nd = _rewrite_dir_ref(d, old_dir, new_dir) if d else d
            ne = _rewrite_dir_ref(e, old_dir, new_dir) if e else e
            if nd != d or ne != e:
                updates.append((nd, ne, gid))
        for nd, ne, gid in updates:
            con.execute("UPDATE games SET directory=?, executable=? WHERE id=?", (nd, ne, gid))
        if updates:
            con.commit()
        con.close()
        return len(updates)
    except sqlite3.Error:
        return 0


def update_game_paths(old_dir, new_dir):
    old_dir = old_dir.rstrip("/")
    new_dir = new_dir.rstrip("/")
    return {
        "steam": update_steam_paths(old_dir, new_dir),
        "launchers": _rewrite_text_files(os.path.join(LAUNCHER_DIR, "*.sh"), old_dir, new_dir),
        "lutris_yml": _rewrite_text_files(os.path.join(LUTRIS_GAMES_DIR, "*.yml"), old_dir, new_dir),
        "lutris_db": _update_lutris_db(old_dir, new_dir),
    }



def _kill_prefix_processes(prefix, wine, proc=None):
    """Stop every Wine process belonging to prefix plus the installer group."""
    def scan():
        found = set()
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            pid = int(entry)
            if pid == os.getpid():
                continue
            try:
                with open(f"/proc/{pid}/environ", "rb") as fh:
                    env = fh.read().split(b"\0")
            except OSError:
                continue
            if ("WINEPREFIX=" + prefix).encode() in env:
                found.add(pid)
        return found

    if proc is not None:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except OSError:
            pass
    for pid in scan():
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    time.sleep(0.5)
    wineserver = os.path.join(os.path.dirname(wine), "wineserver")
    env = os.environ.copy()
    env["WINEPREFIX"] = prefix
    env["WINEDEBUG"] = "-all"
    if os.path.isfile(wineserver):
        try:
            subprocess.run([wineserver, "-k"], env=env, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=10)
        except Exception:
            pass
    for _ in range(10):
        left = scan()
        if not left:
            break
        for pid in left:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        time.sleep(0.2)


def _remove_tree(path):
    for _ in range(15):
        if not os.path.exists(path):
            return True
        shutil.rmtree(path, ignore_errors=True)
        if not os.path.exists(path):
            return True
        time.sleep(0.2)
    return not os.path.exists(path)


def detect_wine():
    if os.path.isfile(PREFERRED_WINE):
        return PREFERRED_WINE, os.path.basename(os.path.dirname(os.path.dirname(PREFERRED_WINE)))
    candidates = glob.glob(LUTRIS_WINE_DIR + "/*/bin/wine")
    if candidates:
        latest = max(candidates, key=os.path.getmtime)
        return latest, os.path.basename(os.path.dirname(os.path.dirname(latest)))
    w = shutil.which("wine")
    if w:
        return w, "system"
    return None, None


def clean_name(folder):
    name = folder
    while True:
        new = re.sub(r"\s*\[[^\]]*\]\s*$", "", name)
        new = re.sub(r"\s*REPACK\s*$", "", new, flags=re.IGNORECASE)
        new = new.strip()
        if new == name:
            return new
        name = new


def slugify(name):
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug or "game"


def unique_slug(slug):
    try:
        conn = sqlite3.connect(LUTRIS_DB)
        rows = conn.execute("SELECT slug FROM games").fetchall()
        conn.close()
        existing = {r[0] for r in rows if r[0]}
    except Exception:
        existing = set()
    candidate = slug
    n = 2
    while candidate in existing:
        candidate = f"{slug}-{n}"
        n += 1
    return candidate


def install_dxvk(prefix):
    """Copy Lutris's DXVK DLLs into the prefix so DX11/DXGI games use Vulkan instead of wined3d."""
    try:
        versions = sorted(glob.glob(os.path.join(DXVK_ROOT, "v*")))
        if not versions:
            return False
        d = versions[-1]
        copied = 0
        for sub, dest in (("x64", "system32"), ("x32", "syswow64")):
            src = os.path.join(d, sub)
            dst = os.path.join(prefix, "drive_c", "windows", dest)
            if os.path.isdir(src) and os.path.isdir(dst):
                for f in glob.glob(os.path.join(src, "*.dll")):
                    shutil.copy2(f, os.path.join(dst, os.path.basename(f)))
                    copied += 1
        return copied > 0
    except Exception:
        return False


class RepackWindow(tk.Toplevel):
    def __init__(self, master, ssd_var, hdd_var, on_refresh=None):
        super().__init__(master)
        self.title("Install FitGirl Repack (Wine)")
        sw = self.winfo_screenwidth()
        sh = self.winfo_screenheight()
        self.geometry(f"{min(900, sw - 80)}x{min(660, sh - 140)}")
        self.minsize(700, 480)
        self.ssd_var = ssd_var
        self.hdd_var = hdd_var
        self.on_refresh = on_refresh
        self.msg_q = queue.Queue()
        self.proc = None
        self.cancelled = False
        self.running = False
        self.selected_dir = None
        self._last_install = None
        self.wine, self.runner_name = detect_wine()

        self._build()
        self._scan()
        self._update_dest_label()
        self._update_runner_label()

    def _build(self):
        pad = {"padx": 8, "pady": 4}

        # Bottom-pinned area: action row + progress/status, packed first so it
        # can never be pushed off-screen by the expandable source list.
        prog_frame = tk.LabelFrame(self, text="Install", padx=8, pady=8)
        prog_frame.pack(side="bottom", fill="x", **pad)
        self.progress = ttk.Progressbar(prog_frame, mode="indeterminate")
        self.progress.pack(fill="x")
        self.status_label = tk.Label(prog_frame, text="Ready", anchor="w")
        self.status_label.pack(fill="x")
        self.log_label = tk.Label(prog_frame, text="", anchor="w")
        self.log_label.pack(fill="x")
        btn_row = tk.Frame(prog_frame)
        btn_row.pack(anchor="e", pady=(6, 0))
        self.install_btn = tk.Button(btn_row, text="Install", command=self._install)
        self.install_btn.pack(side="left", padx=4)
        self.cancel_btn = tk.Button(btn_row, text="Cancel", command=self._cancel, state="disabled")
        self.cancel_btn.pack(side="left", padx=4)
        self.steam_btn = tk.Button(btn_row, text="Add to Steam", command=self._add_to_steam_clicked,
                                   state="disabled")
        self.steam_btn.pack(side="left", padx=4)
        self.close_btn = tk.Button(btn_row, text="Close", command=self._close)
        self.close_btn.pack(side="left", padx=4)

        self.runner_label = tk.Label(self, text="", anchor="w")
        self.runner_label.pack(side="bottom", fill="x", padx=10)
        self.silent_var = tk.BooleanVar(value=True)
        tk.Checkbutton(self, text="Silent install (unattended, no installer window)",
                       variable=self.silent_var).pack(side="bottom", anchor="w", padx=10)

        # 3. Folder name
        name_frame = tk.LabelFrame(self, text="Game folder name", padx=8, pady=8)
        name_frame.pack(side="bottom", fill="x", **pad)
        self.name_entry = tk.Entry(name_frame)
        self.name_entry.pack(fill="x")

        # 2. Destination
        dest_frame = tk.LabelFrame(self, text="Destination", padx=8, pady=8)
        dest_frame.pack(side="bottom", fill="x", **pad)
        self.dest_choice = tk.StringVar(value="ssd")
        r1 = tk.Radiobutton(dest_frame, text="SSD games folder", variable=self.dest_choice,
                            value="ssd", command=self._update_dest_label)
        r1.pack(anchor="w")
        r2 = tk.Radiobutton(dest_frame, text="HDD Installed", variable=self.dest_choice,
                            value="hdd", command=self._update_dest_label)
        r2.pack(anchor="w")
        r3 = tk.Radiobutton(dest_frame, text="Custom", variable=self.dest_choice,
                            value="custom", command=self._update_dest_label)
        r3.pack(anchor="w")
        crow = tk.Frame(dest_frame)
        crow.pack(fill="x")
        self.custom_entry = tk.Entry(crow)
        self.custom_entry.insert(0, os.path.expanduser("~/Games"))
        self.custom_entry.pack(side="left", fill="x", expand=True)
        tk.Button(crow, text="Browse", command=self._browse_custom).pack(side="left", padx=4)
        self.dest_label = tk.Label(dest_frame, text="", anchor="w", justify="left")
        self.dest_label.pack(fill="x", pady=(6, 0))

        # 1. Source (expands to fill remaining space)
        src_frame = tk.LabelFrame(self, text="Source", padx=8, pady=8)
        src_frame.pack(fill="both", expand=True, **pad)
        row = tk.Frame(src_frame)
        row.pack(fill="x")
        self.source_entry = tk.Entry(row)
        self.source_entry.insert(0, SOURCE_DEFAULT)
        self.source_entry.pack(side="left", fill="x", expand=True)
        tk.Button(row, text="Browse…", command=self._browse_source).pack(side="left", padx=4)
        tk.Button(row, text="Scan", command=self._scan).pack(side="left")
        self.tree = ttk.Treeview(src_frame, columns=("size",), height=6)
        self.tree.heading("#0", text="Repack folder")
        self.tree.heading("size", text="Size")
        self.tree.column("#0", width=600)
        self.tree.pack(fill="both", expand=True, pady=(6, 0))
        self.tree.bind("<<TreeviewSelect>>", self._on_select)

    def _browse_source(self):
        d = filedialog.askdirectory(initialdir=self.source_entry.get() or SOURCE_DEFAULT,
                                    parent=self)
        if d:
            self.source_entry.delete(0, "end")
            self.source_entry.insert(0, d)
            self._scan()

    def _browse_custom(self):
        d = filedialog.askdirectory(initialdir=self.custom_entry.get(), parent=self)
        if d:
            self.custom_entry.delete(0, "end")
            self.custom_entry.insert(0, d)
            self._update_dest_label()

    def _scan(self):
        root = self.source_entry.get().strip()
        self.tree.delete(*self.tree.get_children())
        self.selected_dir = None
        if not os.path.isdir(root):
            self.status_label.config(text=f"Source not found: {root}")
            return
        count = 0
        for name in sorted(os.listdir(root)):
            d = os.path.join(root, name)
            if not os.path.isdir(d):
                continue
            if not os.path.isfile(os.path.join(d, "setup.exe")):
                continue
            bins = glob.glob(glob.escape(os.path.join(d, "")) + "fg-*.bin")
            if not bins:
                continue
            total = 0
            for b in bins:
                try:
                    total += os.path.getsize(b)
                except OSError:
                    pass
            self.tree.insert("", "end", iid=d, text=name, values=(human(total),))
            count += 1
        self.status_label.config(text=f"Found {count} repack(s) in {root}")

    def _on_select(self, _event):
        sel = self.tree.selection()
        if not sel:
            return
        self.selected_dir = sel[0]
        name = clean_name(self.tree.item(sel[0], "text"))
        self.name_entry.delete(0, "end")
        self.name_entry.insert(0, name)
        self._update_dest_label()

    def _dest_root(self):
        choice = self.dest_choice.get()
        if choice == "ssd":
            return self.ssd_var.get().strip()
        if choice == "hdd":
            return self.hdd_var.get().strip()
        return self.custom_entry.get().strip()

    def _update_dest_label(self):
        root = self._dest_root()
        folder = self.name_entry.get().strip() or "<folder_name>"
        win = "Z:\\" + (root + "/" + folder).lstrip("/").replace("/", "\\")
        self.dest_label.config(text=f"Installs to: {root}/{folder}  (Wine: {win})")

    def _update_runner_label(self):
        if self.wine:
            self.runner_label.config(text=f"Wine runner: {self.wine} ({self.runner_name})")
        else:
            self.runner_label.config(text="Wine runner: not found")

    def _install(self):
        if not self.selected_dir:
            messagebox.showerror("Install", "Select a repack folder first.", parent=self)
            return
        if not self.wine:
            messagebox.showerror("Install", "No Wine runner found.", parent=self)
            return
        repack_dir = self.selected_dir
        if not os.path.isfile(os.path.join(repack_dir, "setup.exe")):
            messagebox.showerror("Install", "setup.exe missing in selected repack folder.", parent=self)
            return
        folder_name = self.name_entry.get().strip()
        if not folder_name or "/" in folder_name or "\\" in folder_name:
            messagebox.showerror("Install", "Folder name must be non-empty and contain no / or \\", parent=self)
            return
        choice = self.dest_choice.get()
        if choice == "hdd" and not os.path.ismount("/mnt/hdd"):
            messagebox.showerror("Install", "/mnt/hdd is not mounted.", parent=self)
            return
        dest_root = self._dest_root()
        if not dest_root:
            messagebox.showerror("Install", "Destination root is empty.", parent=self)
            return
        try:
            os.makedirs(dest_root, exist_ok=True)
        except OSError as e:
            messagebox.showerror("Install", f"Cannot create destination root: {e}", parent=self)
            return
        target = os.path.join(dest_root, folder_name)
        if os.path.exists(target):
            messagebox.showerror("Install", "Target folder already exists", parent=self)
            return
        slug = unique_slug(slugify(folder_name))
        prefix = os.path.join(PREFIX_ROOT, slug)
        self.running = True
        self.cancelled = False
        self.progress.start(15)
        self.install_btn.config(state="disabled")
        self.cancel_btn.config(state="normal")
        self.close_btn.config(state="disabled")
        self.status_label.config(text=f"Installing {folder_name}…")
        t = threading.Thread(target=self._worker, args=(repack_dir, prefix, slug, folder_name, target,
                                                        self.silent_var.get()), daemon=True)
        t.start()
        self.after(200, self._poll)

    def _worker(self, repack_dir, prefix, slug, folder_name, target, silent):
        q = self.msg_q
        try:
            os.makedirs(prefix, exist_ok=True)
            env = os.environ.copy()
            env["WINEPREFIX"] = prefix
            env["WINEDEBUG"] = "-all"
            env["WINEDLLOVERRIDES"] = "mscoree,mshtml="
            env["MANGOHUD"] = "0"
            # FitGirl setup plays music.mp3 through Wine's audio driver. Point
            # ALSA at a null device for the installer so it stays silent.
            silent_alsa = os.path.join(os.path.dirname(LOG_DIR), "silent-alsa.conf")
            try:
                with open(silent_alsa, "w") as fh:
                    fh.write("</usr/share/alsa/alsa.conf>\n"
                             "pcm.!default {\n    type null\n}\n")
                env["ALSA_CONFIG_PATH"] = silent_alsa
                env["PULSE_SERVER"] = "unix:/dev/null"
            except OSError:
                pass

            os.makedirs(LOG_DIR, exist_ok=True)
            logpath = os.path.join(LOG_DIR, f"{slug}-{int(time.time())}.log")
            win_log = "Z:" + logpath.replace("/", "\\")
            win_target = "Z:\\" + target.lstrip("/").replace("/", "\\")

            if not os.path.isfile(os.path.join(prefix, "system.reg")):
                q.put(("status", "Initializing Wine prefix (wineboot)…"))
                wineboot = os.path.join(os.path.dirname(self.wine), "wineboot")
                with open(logpath, "ab") as lf:
                    subprocess.run([wineboot, "-u"], env=env, stdout=lf,
                                   stderr=subprocess.STDOUT, timeout=240)
            dosdevices = os.path.join(prefix, "dosdevices")
            os.makedirs(dosdevices, exist_ok=True)
            zlink = os.path.join(dosdevices, "z:")
            if not os.path.lexists(zlink):
                os.symlink("/", zlink)

            q.put(("status", "Running installer…"))
            cmd = [self.wine, "setup.exe", "/DIR=" + win_target, "/LOG=" + win_log]
            if silent:
                cmd += ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/SP-"]
            with open(logpath, "ab") as lf:
                self.proc = subprocess.Popen(cmd, cwd=repack_dir, env=env, stdout=lf,
                                             stderr=subprocess.STDOUT, start_new_session=True)
            start = time.time()
            last_tick = 0.0
            while True:
                time.sleep(0.5)
                if self.cancelled:
                    q.put(("status", "Cancelling…"))
                    _kill_prefix_processes(prefix, self.wine, self.proc)
                    self.proc = None
                    removed = _remove_tree(target)
                    q.put(("cancel_done", {"removed": removed}))
                    return
                rc = self.proc.poll()
                if rc is not None:
                    break
                now = time.time()
                if now - last_tick >= 2:
                    last_tick = now
                    q.put(("tick", f"Installing… {int(now - start)}s (log: {logpath})"))
            rc = self.proc.poll()
            self.proc = None
            if rc != 0:
                q.put(("error", f"Installer exited with code {rc}. Log: {logpath}"))
                return
            if not os.path.isdir(target):
                q.put(("error", f"Target folder was not created. Log: {logpath}"))
                return
            has_file = False
            for _root, _dirs, files in os.walk(target):
                if files:
                    has_file = True
                    break
            if not has_file:
                q.put(("error", f"No files were installed into {target}. Log: {logpath}"))
                return

            # detect main exe
            exe = find_main_exe(target)
            dxvk_ok = install_dxvk(prefix)

            launcher_ok = False
            lpath = None
            if exe:
                os.makedirs(LAUNCHER_DIR, exist_ok=True)
                lpath = os.path.join(LAUNCHER_DIR, f"{slug}.sh")
                with open(lpath, "w") as fh:
                    fh.write('#!/bin/sh\n'
                             f'export WINEPREFIX="{prefix}"\n'
                             f'export WINEDLLOVERRIDES="{DXVK_OVERRIDES}"\n'
                             'export WINEDEBUG=-all\n'
                             f'exec "{self.wine}" "{exe}" "$@"\n')
                os.chmod(lpath, 0o755)
                launcher_ok = True

            lutris_added = False
            lutris_note = ""
            if self.runner_name != "system" and exe:
                try:
                    epoch = int(time.time())
                    configpath = f"{slug}-{epoch}"
                    os.makedirs(LUTRIS_GAMES_DIR, exist_ok=True)
                    yml = os.path.join(LUTRIS_GAMES_DIR, f"{configpath}.yml")
                    with open(yml, "w") as fh:
                        fh.write("game:\n"
                                 f"  exe: {exe}\n"
                                 "wine:\n"
                                 "  dxvk: true\n"
                                 f"  prefix: {prefix}\n"
                                 f"  version: {self.runner_name}\n")
                    conn = sqlite3.connect(LUTRIS_DB)
                    conn.execute(
                        "INSERT INTO games (name,sortname,slug,runner,executable,directory,"
                        "installed,installed_at,configpath,platform) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (folder_name, folder_name.lower(), slug, "wine", exe, target,
                         1, epoch, configpath, "Windows"))
                    conn.commit()
                    conn.close()
                    os.makedirs(APPLICATIONS_DIR, exist_ok=True)
                    dpath = os.path.join(APPLICATIONS_DIR, f"{slug}-game.desktop")
                    with open(dpath, "w") as fh:
                        fh.write("[Desktop Entry]\n"
                                 "Type=Application\n"
                                 f"Name={folder_name}\n"
                                 f"Exec=lutris lutris:rungame/{slug}\n"
                                 "Icon=applications-games\n"
                                 "Terminal=false\n"
                                 "Categories=Game;\n")
                    os.chmod(dpath, 0o755)
                    lutris_added = True
                except Exception:
                    lutris_note = "Lutris entry skipped"

            summary = (f"Installed {folder_name}\n"
                       f"Target: {target}\n"
                       f"Exe: {exe if exe else 'not found'}\n"
                       f"Prefix: {prefix}\n"
                       f"Lutris entry: {'added' if lutris_added else 'not added'}\n"
                       f"DXVK: {'installed' if dxvk_ok else 'not found'}")
            if lutris_note:
                summary += f"\n{lutris_note}"
            if launcher_ok:
                summary += f"\nLauncher: {os.path.join(LAUNCHER_DIR, slug + '.sh')}"
            self._last_install = {"name": folder_name,
                                  "launcher": lpath if launcher_ok else None,
                                  "exe": exe, "target": target}
            q.put(("done", summary))
        except subprocess.TimeoutExpired:
            q.put(("error", "wineboot timed out after 240s."))
        except Exception as e:
            q.put(("error", f"Install failed: {e}"))

    def _poll(self):
        if not self.running:
            return
        try:
            while True:
                kind, payload = self.msg_q.get_nowait()
                if kind == "status":
                    self.status_label.config(text=payload)
                elif kind == "tick":
                    self.status_label.config(text=payload)
                    self.log_label.config(text=f"Log: {LOG_DIR}")
                elif kind == "cancel_done":
                    self._set_idle()
                    self.status_label.config(text="Cancelled")
                    removed = payload.get("removed", True) if isinstance(payload, dict) else True
                    if removed:
                        messagebox.showinfo("Install", "Cancelled. Partial install removed.", parent=self)
                    else:
                        messagebox.showwarning(
                            "Install",
                            "Cancelled, but the partial install folder could not be fully removed.\n"
                            "Close any leftover Wine processes, then delete it manually.",
                            parent=self)
                elif kind == "error":
                    self._set_idle()
                    self.status_label.config(text="Error")
                    messagebox.showerror("Install", payload, parent=self)
                elif kind == "done":
                    self._set_idle()
                    self.status_label.config(text="Done")
                    if self.on_refresh:
                        self.on_refresh()
                    info = self._last_install
                    note = ""
                    if info:
                        self.steam_btn.config(state="normal")
                        if not steam_running():
                            exe_path = info.get("exe") or info.get("launcher")
                            if exe_path:
                                ok, msg = add_to_steam(info["name"], exe_path, info["target"])
                                note = "\nSteam: " + msg
                        else:
                            note = "\nSteam is running — close Steam then click Add to Steam"
                    messagebox.showinfo("Install", payload + note, parent=self)
        except queue.Empty:
            pass
        if self.running:
            self.after(200, self._poll)

    def _set_idle(self):
        self.running = False
        self.proc = None
        self.progress.stop()
        self.install_btn.config(state="normal")
        self.cancel_btn.config(state="disabled")
        self.close_btn.config(state="normal")

    def _cancel(self):
        self.cancelled = True
        self.status_label.config(text="Cancelling…")

    def _add_to_steam_clicked(self):
        info = self._last_install
        if not info:
            messagebox.showinfo("Add to Steam", "No install recorded yet.", parent=self)
            return
        if steam_running():
            while True:
                if not messagebox.askokcancel(
                        "Steam is running",
                        "Steam is running. Close Steam completely, then click OK.", parent=self):
                    return
                deadline = time.time() + 120
                while steam_running() and time.time() < deadline:
                    time.sleep(1)
                if not steam_running():
                    break
            if steam_running():
                messagebox.showerror("Add to Steam", "Steam is still running.", parent=self)
                return
        exe_path = info.get("exe")
        if not exe_path or not os.path.isfile(exe_path):
            exe_path = info.get("launcher")
        if not exe_path:
            messagebox.showerror("Add to Steam", "No executable found for this install.", parent=self)
            return
        ok, msg = add_to_steam(info["name"], exe_path, info["target"])
        if ok:
            messagebox.showinfo("Add to Steam", msg, parent=self)
            if messagebox.askyesno("Start Steam?", "Start Steam now?", parent=self):
                try:
                    subprocess.Popen(["steam"], stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, start_new_session=True)
                except OSError as e:
                    messagebox.showerror("Add to Steam", f"Could not start Steam: {e}", parent=self)
        else:
            messagebox.showerror("Add to Steam", msg, parent=self)

    def _close(self):
        if self.running:
            return
        self.destroy()
