#!/usr/bin/env python3
"""GameSync - manage game folders between a fast SSD and a shared NTFS HDD."""
import hashlib
import json
import os
import shutil
import stat
import sys
import threading
import time
import queue
import tempfile
from pathlib import Path

APP_NAME = "GameSync"
MANIFEST = ".gamesync.json"
TMP_SUFFIX = ".gamesync-partial"
OLD_TAG = ".gamesync-old-"
IS_WIN = os.name == "nt"


def _p(*a):
    try:
        print(*a, flush=True)
    except Exception:
        pass


def human(n):
    n = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024 or unit == "TiB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024.0
    return f"{n:.1f} TiB"


def config_path():
    if IS_WIN:
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / APP_NAME / "config.json"
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "gamesync" / "config.json"


def load_config():
    try:
        return json.loads(config_path().read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_config(cfg):
    p = config_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    except Exception:
        pass


def detect_windows_hdd():
    """Find a drive labelled SharedData and return <letter>:\\Games\\Installed."""
    if not IS_WIN:
        return ""
    try:
        kernel32 = __import__("ctypes").windll.kernel32
        for letter in "DEFGHIJKLMNOPQRSTUVWXYZ":
            root = f"{letter}:\\"
            if not os.path.exists(root):
                continue
            buf = __import__("ctypes").create_unicode_buffer(261)
            ok = kernel32.GetVolumeInformationW(root, buf, 261, None, None, None, None, 0)
            if ok and buf.value.strip().lower() == "shareddata":
                return str(Path(root) / "Games" / "Installed")
    except Exception:
        pass
    return ""


def default_roots():
    cfg = load_config()
    if IS_WIN:
        return cfg.get("ssd_root") or "", cfg.get("hdd_root") or detect_windows_hdd() or ""
    return (
        cfg.get("ssd_root") or str(Path.home() / "Games"),
        cfg.get("hdd_root") or "/mnt/hdd/Games/Installed",
    )


# ---------- transfer engine ----------

class TransferError(Exception):
    pass


class Cancelled(TransferError):
    pass


def _lp(path):
    """Windows long-path prefix when a path gets close to MAX_PATH."""
    s = str(path)
    if IS_WIN and len(s) >= 240 and not s.startswith("\\\\?\\"):
        return "\\\\?\\" + os.path.abspath(s)
    return s


def _rel_posix(path, root):
    return Path(path).relative_to(root).as_posix()


def _rmtree(path):
    def onerror(func, p, exc):
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except Exception:
            raise exc
    shutil.rmtree(_lp(path), onerror=onerror)


def load_manifest(game_dir):
    try:
        with open(_lp(os.path.join(game_dir, MANIFEST)), "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def _reserved(comp):
    base = comp.split(".")[0].upper()
    if base in ("CON", "PRN", "AUX", "NUL"):
        return True
    return len(base) == 4 and base[:3] in ("COM", "LPT") and base[3] in "123456789"


def _safe_component(comp, used):
    out = []
    for ch in comp:
        if ch in '<>:"/\\|?*' or ord(ch) < 32:
            out.append("_")
        else:
            out.append(ch)
    s = "".join(out).rstrip(" .")
    if not s:
        s = "_"
    if _reserved(s):
        s = "_" + s
    cand = s
    n = 2
    while cand.lower() in used:
        if "." in s:
            b, e = s.rsplit(".", 1)
            cand = f"{b}_{n}.{e}"
        else:
            cand = f"{s}_{n}"
        n += 1
    used.add(cand.lower())
    return cand


def _pending_refs_path():
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "gamesync" / "pending_path_updates.json"


def _repack_module():
    if IS_WIN:
        return None
    try:
        base_dir = os.path.dirname(os.path.abspath(__file__))
        if base_dir not in sys.path:
            sys.path.insert(0, base_dir)
        import repack_tab
        return repack_tab
    except Exception:
        return None


def update_game_refs(old_dir, new_dir):
    mod = _repack_module()
    if mod is None:
        return {}
    try:
        res = mod.update_game_paths(old_dir, new_dir)
    except Exception as e:
        return {"error": str(e)}
    if res.get("steam") == "steam_running":
        p = _pending_refs_path()
        try:
            pending = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(pending, list):
                pending = []
        except Exception:
            pending = []
        pending.append({"old": old_dir, "new": new_dir})
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(pending), encoding="utf-8")
        except OSError:
            pass
    return res


def apply_pending_refs():
    p = _pending_refs_path()
    if not p.exists():
        return
    mod = _repack_module()
    if mod is None:
        return
    try:
        pending = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        pending = []
    if not isinstance(pending, list) or not pending:
        try:
            p.unlink()
        except OSError:
            pass
        return
    remaining = []
    for item in pending:
        old, new = item.get("old"), item.get("new")
        if not old or not new:
            continue
        try:
            res = mod.update_game_paths(old, new)
        except Exception:
            remaining.append(item)
            continue
        if res.get("steam") == "steam_running":
            remaining.append(item)
    try:
        if remaining:
            p.write_text(json.dumps(remaining), encoding="utf-8")
        else:
            p.unlink()
    except OSError:
        pass


def scan_stats(root):
    """Return (total_bytes, entry_count, looks_like_prefix)."""
    total = 0
    count = 0
    prefix = os.path.isfile(os.path.join(root, "system.reg")) and os.path.isdir(
        os.path.join(root, "drive_c")
    )
    for base, dirs, files in os.walk(_lp(root), followlinks=False):
        for d in list(dirs):
            full = os.path.join(base, d)
            if os.path.islink(full):
                dirs.remove(d)
                count += 1
        for f in files:
            full = os.path.join(base, f)
            try:
                st = os.lstat(full)
                total += st.st_size
                count += 1
            except OSError:
                pass
    return total, count, prefix


def list_games(root):
    """List immediate game directories with sizes."""
    if not root or not os.path.isdir(root):
        return []
    games = []
    try:
        entries = sorted(os.listdir(root))
    except OSError:
        return []
    for name in entries:
        if name.startswith(".") or name.lower() in (
            "system volume information",
            "$recycle.bin",
            "recycler",
        ):
            continue
        full = os.path.join(root, name)
        if not os.path.isdir(full) or os.path.islink(full):
            continue
        try:
            size, count, prefix = scan_stats(full)
        except OSError:
            continue
        games.append({"name": name, "size": size, "files": count, "prefix": prefix})
    return games


def _sha_file(path, cancel_event, cb=None, total_work_holder=None):
    h = hashlib.sha256()
    size = 0
    with open(_lp(path), "rb") as f:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise Cancelled("Cancelled")
            chunk = f.read(4 << 20)
            if not chunk:
                break
            h.update(chunk)
            size += len(chunk)
            if cb:
                cb(len(chunk))
    return size, h.hexdigest()


def transfer(
    src_root,
    dst_root,
    name,
    *,
    move,
    verify=True,
    overwrite=False,
    src_posix=True,
    dst_posix=True,
    progress=None,
    cancel_event=None,
):
    """Copy/move <src_root>/<name> to <dst_root>/<name> safely.

    src_posix/dst_posix describe the filesystem semantics of each side, not the
    host OS (so Linux SSD -> NTFS HDD is True/False, HDD -> Linux SSD False/True,
    Windows NTFS -> NTFS is False/False).
    """
    if not src_root or not dst_root:
        raise TransferError("Both SSD and HDD locations must be set.")
    if os.path.abspath(src_root) == os.path.abspath(dst_root):
        raise TransferError("Source and destination are the same location.")
    src = os.path.join(src_root, name)
    dst = os.path.join(dst_root, name)
    if not os.path.isdir(src) or os.path.islink(src):
        raise TransferError(f"Game folder not found: {src}")
    os.makedirs(dst_root, exist_ok=True)
    if os.path.exists(dst) and not overwrite:
        raise FileExistsError(f"A folder named '{name}' already exists on the destination.")

    total_bytes, entries, _ = scan_stats(src)
    free = shutil.disk_usage(dst_root).free
    if free < total_bytes + (128 << 20):
        raise TransferError(
            f"Not enough free space on destination: need {human(total_bytes)}, free {human(free)}."
        )

    staging = os.path.join(dst_root, f".{name}{TMP_SUFFIX}")
    backup = None
    src_manifest = load_manifest(src)
    renames_in = src_manifest.get("renames") or {}
    unix_in = src_manifest.get("unix") or {}
    modes_in = unix_in.get("modes") or {}
    symlinks_in = unix_in.get("symlinks") or []

    out = {"version": 1, "name": name, "renames": {}, "unix": {"modes": {}, "symlinks": []}}
    hashes = {}
    copied = []  # (staging_rel, is_dir) for POSIX mode application
    copy_total = total_bytes
    root_manifest = os.path.join(src, MANIFEST)
    if os.path.isfile(root_manifest):
        try:
            copy_total -= os.path.getsize(root_manifest)
        except OSError:
            pass
    done = [0]
    last = [0.0]

    def report(label, phase_done=None, phase_total=None, force=False):
        if not progress:
            return
        now = time.time()
        if force or now - last[0] > 0.12:
            last[0] = now
            d = done[0] if phase_done is None else phase_done
            t = copy_total if phase_total is None else phase_total
            progress(min(d, max(t, 1)), max(t, 1), label)

    if os.path.exists(staging):
        shutil.rmtree(_lp(staging), ignore_errors=True)
    os.makedirs(_lp(staging))

    try:
        dirmap = {"": ""}
        for base, dirs, files in os.walk(_lp(src), topdown=True, followlinks=False):
            if cancel_event is not None and cancel_event.is_set():
                raise Cancelled("Cancelled")
            plain_base = base[4:] if (IS_WIN and base.startswith("\\\\?\\")) else base
            base_rel = "" if os.path.abspath(plain_base) == os.path.abspath(src) else _rel_posix(plain_base, src)
            dst_base_rel = dirmap.get(base_rel, "")

            real_dirs = []
            link_dirs = []
            for d in sorted(dirs):
                full = os.path.join(base, d)
                if os.path.islink(full):
                    link_dirs.append(d)
                else:
                    real_dirs.append(d)
            dirs[:] = real_dirs

            used = set()
            child_dst = {}
            for child, is_dir in [(d, True) for d in real_dirs] + [(d, True) for d in link_dirs] + [
                (f, False) for f in sorted(files)
            ]:
                src_child_rel = f"{base_rel}/{child}" if base_rel else child
                if src_posix and dst_posix:
                    dst_comp = child
                elif not src_posix and dst_posix:
                    dst_comp = renames_in.get(src_child_rel, child)
                elif dst_posix is False and not src_posix:
                    dst_comp = child
                else:  # POSIX source to NTFS destination: sanitise names
                    dst_comp = _safe_component(child, used)
                dst_rel = f"{dst_base_rel}/{dst_comp}" if dst_base_rel else dst_comp
                child_dst[child] = (dst_comp, dst_rel)
                if not dst_posix and src_posix and dst_comp != child:
                    out["renames"][dst_rel] = child

            # directories (real)
            for d in real_dirs:
                if cancel_event is not None and cancel_event.is_set():
                    raise Cancelled("Cancelled")
                src_path = os.path.join(base, d)
                dst_comp, dst_rel = child_dst[d]
                dst_path = os.path.join(_lp(staging), *dst_rel.split("/"))
                os.makedirs(_lp(dst_path), exist_ok=True)
                dirmap[f"{base_rel}/{d}" if base_rel else d] = dst_rel
                copied.append((dst_rel, True))
                if src_posix:
                    try:
                        mode = os.lstat(src_path).st_mode & 0o7777
                        if mode != 0o755:
                            out["unix"]["modes"][f"{base_rel}/{d}" if base_rel else d] = mode
                    except OSError:
                        pass
                try:
                    st = os.stat(src_path)
                    os.utime(_lp(dst_path), ns=(st.st_atime_ns, st.st_mtime_ns))
                except OSError:
                    pass

            # symlink entries (dirs and files)
            for d in link_dirs + [f for f in sorted(files) if os.path.islink(os.path.join(base, f))]:
                src_path = os.path.join(base, d)
                src_rel = f"{base_rel}/{d}" if base_rel else d
                if src_posix:
                    try:
                        out["unix"]["symlinks"].append(
                            {"path": src_rel, "target": os.readlink(src_path)}
                        )
                    except OSError:
                        pass
                elif dst_posix:
                    pass  # recreated from the source manifest after the copy
                else:
                    # Windows NTFS -> Windows NTFS: keep the link (or dereference if links are not permitted)
                    dst_comp, dst_rel = child_dst[d]
                    dst_path = os.path.join(_lp(staging), *dst_rel.split("/"))
                    os.makedirs(os.path.dirname(_lp(dst_path)), exist_ok=True)
                    try:
                        os.symlink(os.readlink(src_path), _lp(dst_path),
                                   target_is_directory=os.path.isdir(src_path))
                    except (OSError, NotImplementedError):
                        if os.path.isdir(src_path):
                            shutil.copytree(src_path, _lp(dst_path), symlinks=False)
                        else:
                            shutil.copy2(src_path, _lp(dst_path))

            # regular files
            for f in sorted(files):
                if cancel_event is not None and cancel_event.is_set():
                    raise Cancelled("Cancelled")
                src_path = os.path.join(base, f)
                if os.path.islink(src_path):
                    continue
                if base_rel == "" and f == MANIFEST:
                    continue
                dst_comp, dst_rel = child_dst[f]
                dst_path = os.path.join(_lp(staging), *dst_rel.split("/"))
                os.makedirs(os.path.dirname(_lp(dst_path)), exist_ok=True)
                report(f"Copying {dst_rel}")
                h = hashlib.sha256()
                fsize = 0
                with open(_lp(src_path), "rb") as fi, open(_lp(dst_path), "wb") as fo:
                    while True:
                        if cancel_event is not None and cancel_event.is_set():
                            raise Cancelled("Cancelled")
                        chunk = fi.read(4 << 20)
                        if not chunk:
                            break
                        fo.write(chunk)
                        h.update(chunk)
                        fsize += len(chunk)
                        done[0] += len(chunk)
                        report(f"Copying {dst_rel}")
                hashes[dst_rel] = (fsize, h.hexdigest())
                copied.append((dst_rel, False))
                if src_posix:
                    try:
                        st = os.lstat(src_path)
                        mode = st.st_mode & 0o7777
                        if mode != 0o644:
                            out["unix"]["modes"][f"{base_rel}/{f}" if base_rel else f] = mode
                        os.utime(_lp(dst_path), ns=(st.st_atime_ns, st.st_mtime_ns))
                    except OSError:
                        pass

        report(f"Copied {name}", copy_total, copy_total, force=True)

        # verification
        if verify:
            verify_total = sum(sz for sz, _ in hashes.values())
            ver_done = [0]
            for i, (rel, data) in enumerate(sorted(hashes.items())):
                if cancel_event is not None and cancel_event.is_set():
                    raise Cancelled("Cancelled")
                dst_path = os.path.join(_lp(staging), *rel.split("/"))
                report(f"Verifying {rel}", ver_done[0], verify_total, force=True)
                fsize, digest = _sha_file(
                    dst_path,
                    cancel_event,
                    cb=lambda n: (
                        ver_done.__setitem__(0, ver_done[0] + n),
                        report(f"Verifying {rel}", ver_done[0], verify_total),
                    )[0],
                )
                exp_size, exp_hash = data
                if fsize != exp_size or digest != exp_hash:
                    raise TransferError(f"Verification failed for {rel}")

        # recreate symlinks / modes on POSIX destinations
        if dst_posix and src_manifest:
            for s in symlinks_in:
                rel = s.get("path", "")
                target = s.get("target", "")
                if not rel:
                    continue
                dst_link = os.path.join(_lp(staging), *rel.split("/"))
                try:
                    if not os.path.lexists(_lp(dst_link)):
                        os.makedirs(os.path.dirname(_lp(dst_link)), exist_ok=True)
                        os.symlink(target, _lp(dst_link))
                except OSError:
                    pass
            for rel, mode in modes_in.items():
                dst_path = os.path.join(_lp(staging), *rel.split("/"))
                try:
                    if os.path.exists(_lp(dst_path)):
                        os.chmod(_lp(dst_path), mode)
                except OSError:
                    pass
        if dst_posix and not src_posix and not src_manifest:
            pass
        if src_posix and not dst_posix:
            pass

        # manifest handling
        if not src_posix and not dst_posix:
            # pure Windows copy: carry an existing Linux metadata manifest untouched
            if os.path.isfile(_lp(os.path.join(src, MANIFEST))):
                shutil.copy2(_lp(os.path.join(src, MANIFEST)), _lp(os.path.join(staging, MANIFEST)))
        else:
            if dst_posix:
                out["renames"] = {}
                out["unix"] = {"modes": modes_in if not src_posix else out["unix"]["modes"],
                               "symlinks": symlinks_in if not src_posix else out["unix"]["symlinks"]}
            with open(_lp(os.path.join(staging, MANIFEST)), "w", encoding="utf-8") as mf:
                json.dump(out, mf, indent=2)

        # swap into place
        if os.path.exists(_lp(dst)):
            if not overwrite:
                raise FileExistsError(f"A folder named '{name}' already exists on the destination.")
            backup = os.path.join(dst_root, f".{name}{OLD_TAG}{int(time.time())}")
            os.rename(_lp(dst), _lp(backup))
        try:
            os.rename(_lp(staging), _lp(dst))
        except Exception:
            if backup and os.path.exists(_lp(backup)):
                os.rename(_lp(backup), _lp(dst))
            raise
        if move:
            try:
                _rmtree(src)
            except Exception as e:
                raise TransferError(f"Copied and verified, but deleting source failed: {e}")
        if backup:
            shutil.rmtree(_lp(backup), ignore_errors=True)
        report("Done", force=True)
    except Cancelled:
        shutil.rmtree(_lp(staging), ignore_errors=True)
        if backup and os.path.exists(_lp(backup)) and not os.path.exists(_lp(dst)):
            os.rename(_lp(backup), _lp(dst))
        raise
    except Exception:
        shutil.rmtree(_lp(staging), ignore_errors=True)
        if backup and os.path.exists(_lp(backup)) and not os.path.exists(_lp(dst)):
            os.rename(_lp(backup), _lp(dst))
        raise


# ---------- GUI ----------

def _run_gui():
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox

    class ProgressDialog(tk.Toplevel):
        def __init__(self, master, title, cancel_event):
            super().__init__(master)
            self._base_title = title
            self.title(title)
            self.resizable(False, False)
            self.protocol("WM_DELETE_WINDOW", self._cancel)
            self.cancel_event = cancel_event
            self.grab_set()
            self._start = None
            self._last_t = 0.0
            self._last_d = 0
            self._last_total = None
            self._speed = 0.0
            frm = ttk.Frame(self, padding=14)
            frm.pack(fill="both", expand=True)
            self.lbl = ttk.Label(frm, text="Preparing…", width=80, anchor="w")
            self.lbl.pack(fill="x")
            self.bar = ttk.Progressbar(frm, mode="determinate", maximum=1000, length=560)
            self.bar.pack(fill="x", pady=8)
            self.detail = ttk.Label(frm, text="", width=80, anchor="w")
            self.detail.pack(fill="x")
            self.cancel_btn = ttk.Button(frm, text="Cancel", command=self._cancel)
            self.cancel_btn.pack(pady=(10, 0))

        def set_progress(self, done, total, label):
            now = time.time()
            if self._start is None or self._last_total != total or done < self._last_d:
                self._start = now
                self._last_t = now
                self._last_d = done
                self._last_total = total
                self._speed = 0.0
            dt = now - self._last_t
            if dt >= 0.25 and done >= self._last_d:
                inst = (done - self._last_d) / dt
                self._speed = inst if self._speed <= 0 else 0.7 * self._speed + 0.3 * inst
                self._last_t = now
                self._last_d = done
            frac = 0.0 if total <= 0 else min(1.0, done / total)
            elapsed = max(now - self._start, 0.001)
            speed = self._speed if self._speed > 1 else done / elapsed
            eta_txt = "ETA --"
            if speed > 1 and total > done:
                eta = (total - done) / speed
                eta_txt = f"ETA {int(eta)//60}:{int(eta)%60:02d}"
            elif total > 0 and done >= total:
                eta_txt = "ETA 0:00"
            self.bar["value"] = frac * 1000
            self.title(f"{self._base_title} — {frac*100:.0f}%")
            self.lbl.config(text=label[:90])
            speed_txt = f"{human(speed)}/s" if speed > 1 else "--"
            self.detail.config(
                text=f"{frac*100:.1f}%  •  {human(done)} / {human(total)}  •  {speed_txt}  •  {eta_txt}"
            )

        def _cancel(self):
            if not self.cancel_event.is_set():
                self.cancel_event.set()
                self.lbl.config(text="Cancelling…")
                self.cancel_btn.config(state="disabled")

    class App(tk.Tk):
        def __init__(self):
            super().__init__(className="gamesync")
            self.title(f"{APP_NAME} — SSD ⇄ Shared HDD")
            self.geometry("1180x680")
            self.minsize(980, 560)
            self.cfg = load_config()
            ssd, hdd = default_roots()
            self.ssd_var = tk.StringVar(value=ssd)
            self.hdd_var = tk.StringVar(value=hdd)
            self.verify_var = tk.BooleanVar(value=True)
            self.status_var = tk.StringVar(value="")
            self._transfer_running = False
            self._build()
            self.after(100, self.refresh)

        def _build(self):
            top = ttk.Frame(self, padding=10)
            top.pack(fill="x")
            ttk.Label(top, text="SSD games folder:").grid(row=0, column=0, sticky="w")
            ttk.Entry(top, textvariable=self.ssd_var, width=56).grid(row=0, column=1, padx=6, sticky="we")
            ttk.Button(top, text="Choose…", command=self.choose_ssd).grid(row=0, column=2)
            ttk.Label(top, text="Shared HDD games folder (Installed):").grid(row=1, column=0, sticky="w", pady=(6, 0))
            ttk.Entry(top, textvariable=self.hdd_var, width=56).grid(row=1, column=1, padx=6, pady=(6, 0), sticky="we")
            ttk.Button(top, text="Choose…", command=self.choose_hdd).grid(row=1, column=2, pady=(6, 0))
            top.columnconfigure(1, weight=1)

            info = ttk.Frame(self, padding=(10, 0, 10, 6))
            info.pack(fill="x")
            self.ssd_info = ttk.Label(info, text="SSD: …")
            self.ssd_info.pack(side="left")
            self.hdd_info = ttk.Label(info, text="HDD: …")
            self.hdd_info.pack(side="right")

            mid = ttk.Frame(self, padding=10)
            mid.pack(fill="both", expand=True)
            mid.columnconfigure(0, weight=1)
            mid.columnconfigure(1, weight=0)
            mid.columnconfigure(2, weight=1)
            mid.rowconfigure(0, weight=1)

            self.ssd_tree = self._make_panel(
                mid, 0, "SSD — fast (play from here)",
                "Move to HDD →", self.move_to_hdd, "Copy to HDD →", self.copy_to_hdd,
            )
            self.hdd_tree = self._make_panel(
                mid, 2, "HDD — shared storage",
                "← Move to SSD", self.move_to_ssd, "← Copy to SSD", self.copy_to_ssd,
            )

            bottom = ttk.Frame(self, padding=(10, 0, 10, 10))
            bottom.pack(fill="x")
            ttk.Checkbutton(bottom, text="Verify SHA-256 after copy", variable=self.verify_var).pack(side="left")
            ttk.Button(bottom, text="Refresh", command=self.refresh).pack(side="right")
            ttk.Button(bottom, text="Install Repack…", command=self.open_installer).pack(side="right", padx=(0, 8))
            ttk.Label(bottom, textvariable=self.status_var).pack(side="left", padx=20)

        def _make_panel(self, parent, col, title, move_text, move_cmd, copy_text, copy_cmd):
            frame = ttk.LabelFrame(parent, text=title, padding=6)
            frame.grid(row=0, column=col, sticky="nsew", padx=(0, 6) if col == 0 else (6, 0))
            frame.rowconfigure(0, weight=1)
            frame.columnconfigure(0, weight=1)
            tree = ttk.Treeview(frame, columns=("size", "files"), selectmode="browse", height=18)
            tree.heading("#0", text="Game")
            tree.heading("size", text="Size")
            tree.heading("files", text="Items")
            tree.column("#0", width=300, stretch=True)
            tree.column("size", width=90, anchor="e", stretch=False)
            tree.column("files", width=70, anchor="e", stretch=False)
            vsb = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
            tree.configure(yscrollcommand=vsb.set)
            tree.grid(row=0, column=0, sticky="nsew")
            vsb.grid(row=0, column=1, sticky="ns")
            btns = ttk.Frame(frame)
            btns.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(6, 0))
            ttk.Button(btns, text=move_text, command=move_cmd).pack(side="left", expand=True, fill="x", padx=(0, 3))
            ttk.Button(btns, text=copy_text, command=copy_cmd).pack(side="left", expand=True, fill="x", padx=(3, 0))
            return tree

        # path selection
        def choose_ssd(self):
            init = self.ssd_var.get() or str(Path.home())
            p = filedialog.askdirectory(title="Choose SSD games folder", initialdir=init)
            if p:
                self.ssd_var.set(p)
                self.cfg["ssd_root"] = p
                save_config(self.cfg)
                self.refresh()

        def choose_hdd(self):
            init = self.hdd_var.get() or ("/" if not IS_WIN else "")
            p = filedialog.askdirectory(title="Choose Shared HDD games folder (Installed)", initialdir=init)
            if p:
                self.hdd_var.set(p)
                self.cfg["hdd_root"] = p
                save_config(self.cfg)
                self.refresh()

        def _root_ready(self, path, role):
            if not path:
                return False, "not set"
            p = Path(path)
            if p.exists():
                return True, ""
            if role == "hdd" and not IS_WIN and path.startswith("/mnt/hdd") and not os.path.ismount("/mnt/hdd"):
                return False, "HDD not mounted at /mnt/hdd"
            try:
                p.mkdir(parents=True, exist_ok=True)
                return True, ""
            except OSError as e:
                return False, str(e)

        def _space_text(self, path):
            try:
                u = shutil.disk_usage(path)
                return f"free {human(u.free)} / {human(u.total)}"
            except OSError:
                return "unavailable"

        def refresh(self):
            if not IS_WIN:
                apply_pending_refs()
            self.status_var.set("Scanning SSD and HDD…")
            self.update_idletasks()
            ssd = self.ssd_var.get().strip()
            hdd = self.hdd_var.get().strip()
            ssd_ok, ssd_err = self._root_ready(ssd, "ssd") if ssd else (False, "choose a folder")
            hdd_ok, hdd_err = self._root_ready(hdd, "hdd") if hdd else (False, "not set")
            self.ssd_info.config(text="SSD: " + (self._space_text(ssd) if ssd_ok else f"unavailable ({ssd_err})"))
            self.hdd_info.config(text="HDD: " + (self._space_text(hdd) if hdd_ok else f"unavailable ({hdd_err})"))
            counts = []
            for tree, root, ok, label in (
                (self.ssd_tree, ssd, ssd_ok, "SSD"),
                (self.hdd_tree, hdd, hdd_ok, "HDD"),
            ):
                tree.delete(*tree.get_children())
                games = list_games(root) if ok else []
                counts.append(f"{len(games)} on {label}")
                for g in games:
                    tag = g["name"] + ("  (Wine prefix)" if g["prefix"] else "")
                    tree.insert("", "end", iid=g["name"], text=tag,
                                values=(human(g["size"]) if g["size"] else "—", g["files"]))
            self.status_var.set("Scanned: " + ", ".join(counts))

        def _selected(self, tree, side):
            sel = tree.selection()
            if not sel:
                messagebox.showinfo(APP_NAME, f"Select a game in the {side} list first.")
                return None
            return sel[0]

        def move_to_hdd(self):
            self._start("ssd", "hdd", move=True)

        def copy_to_hdd(self):
            self._start("ssd", "hdd", move=False)

        def move_to_ssd(self):
            self._start("hdd", "ssd", move=True)

        def copy_to_ssd(self):
            self._start("hdd", "ssd", move=False)

        def _start(self, src_side, dst_side, move):
            if self._transfer_running:
                return
            tree = self.ssd_tree if src_side == "ssd" else self.hdd_tree
            name = self._selected(tree, "SSD" if src_side == "ssd" else "HDD")
            if not name:
                return
            src_root = self.ssd_var.get().strip() if src_side == "ssd" else self.hdd_var.get().strip()
            dst_root = self.hdd_var.get().strip() if dst_side == "hdd" else self.ssd_var.get().strip()
            if not src_root or not dst_root:
                messagebox.showerror(APP_NAME, "Choose both SSD and HDD folders first.")
                return
            ok, err = self._root_ready(dst_root, dst_side)
            if not ok:
                messagebox.showerror(APP_NAME, f"Destination unavailable: {err}")
                return
            overwrite = False
            if os.path.exists(os.path.join(dst_root, name)):
                if not messagebox.askyesno(
                    APP_NAME,
                    f"'{name}' already exists on the destination.\nReplace it after the new copy is verified?",
                ):
                    return
                overwrite = True
            verb = "Move" if move else "Copy"
            where = "HDD (shared)" if dst_side == "hdd" else "SSD (fast)"
            if move and not messagebox.askyesno(
                APP_NAME,
                f"{verb} '{name}' to {where}?\n\nThe source folder will be removed only after the copy is verified.",
            ):
                return
            cancel_event = threading.Event()
            dlg = ProgressDialog(self, f"{verb} '{name}' → {where}", cancel_event)
            q = queue.Queue()
            src_posix = (not IS_WIN) and src_side == "ssd"
            dst_posix = (not IS_WIN) and dst_side == "ssd"

            def worker():
                try:
                    transfer(
                        src_root, dst_root, name,
                        move=move, verify=self.verify_var.get(), overwrite=overwrite,
                        src_posix=src_posix, dst_posix=dst_posix,
                        progress=lambda d, t, l: q.put(("progress", d, t, l)),
                        cancel_event=cancel_event,
                    )
                    refs = None
                    if move and not IS_WIN:
                        refs = update_game_refs(
                            os.path.join(src_root, name), os.path.join(dst_root, name)
                        )
                    q.put(("done", refs))
                except Cancelled:
                    q.put(("cancelled", None))
                except Exception as e:
                    q.put(("error", str(e)))

            self._transfer_running = True
            threading.Thread(target=worker, daemon=True).start()

            def poll():
                try:
                    while True:
                        msg = q.get_nowait()
                        kind = msg[0]
                        if kind == "progress":
                            dlg.set_progress(msg[1], msg[2], msg[3])
                        elif kind == "done":
                            dlg.destroy()
                            self._transfer_running = False
                            self.refresh()
                            note = ""
                            refs = msg[1]
                            if isinstance(refs, dict):
                                if refs.get("steam") == "steam_running":
                                    note = "\n\nSteam is running: close Steam, then press Refresh to update its shortcut."
                                elif refs.get("error"):
                                    note = f"\n\nShortcut update warning: {refs['error']}"
                            messagebox.showinfo(APP_NAME, f"{verb} complete: {name}{note}")
                            return
                        elif kind == "cancelled":
                            dlg.destroy()
                            self._transfer_running = False
                            self.refresh()
                            messagebox.showinfo(APP_NAME, "Cancelled. Source was not changed.")
                            return
                        else:
                            dlg.destroy()
                            self._transfer_running = False
                            self.refresh()
                            messagebox.showerror(APP_NAME, f"{verb} failed:\n{msg[1]}")
                            return
                except queue.Empty:
                    pass
                self.after(100, poll)

            self.after(100, poll)

        def open_installer(self):
            if IS_WIN:
                return
            try:
                base_dir = os.path.dirname(os.path.abspath(__file__))
                if base_dir not in sys.path:
                    sys.path.insert(0, base_dir)
                from repack_tab import RepackWindow
            except Exception as e:
                messagebox.showerror(APP_NAME, f"Installer unavailable:\n{e}")
                return
            RepackWindow(self, self.ssd_var, self.hdd_var, on_refresh=self.refresh)

    app = App()
    app.mainloop()


# ---------- self-test ----------

def run_selftest():
    tmp = tempfile.mkdtemp(prefix="gamesync-selftest-")
    try:
        ssd = os.path.join(tmp, "ssd")
        hdd = os.path.join(tmp, "hdd")
        ssd2 = os.path.join(tmp, "ssd2")
        os.makedirs(ssd)
        os.makedirs(hdd)
        os.makedirs(ssd2)
        name = "Test Game Ω"
        g = os.path.join(ssd, name)
        os.makedirs(os.path.join(g, "data"))
        with open(os.path.join(g, "data", "blob.bin"), "wb") as f:
            f.write(os.urandom(3 * 1024 * 1024 + 123))
        with open(os.path.join(g, "start.sh"), "w") as f:
            f.write("#!/bin/sh\necho hi\n")
        os.chmod(os.path.join(g, "start.sh"), 0o755)
        if not IS_WIN:
            open(os.path.join(g, "bad:name?.txt"), "w").write("weird")
            open(os.path.join(g, "CON.txt"), "w").write("reserved")
            open(os.path.join(g, "trail. "), "w").write("trailing")
            os.makedirs(os.path.join(g, "sub:dir"))
            open(os.path.join(g, "sub:dir", "x.txt"), "w").write("nested")
        have_symlink = True
        try:
            os.symlink("data/blob.bin", os.path.join(g, "link.txt"))
        except (OSError, NotImplementedError):
            have_symlink = False
        expected_blob = open(os.path.join(g, "data", "blob.bin"), "rb").read()

        transfer(ssd, hdd, name, move=True, verify=True, src_posix=True, dst_posix=False)
        assert not os.path.exists(g), "source should be removed after verified move"
        hg = os.path.join(hdd, name)
        assert os.path.isdir(hg), "dest missing"
        assert os.path.isfile(os.path.join(hg, MANIFEST)), "manifest missing"
        man = load_manifest(hg)
        if not IS_WIN:
            assert man["renames"], "renames missing"
            if have_symlink:
                assert not os.path.lexists(os.path.join(hg, "link.txt")), "symlink must not exist on NTFS"
            for bad in ("bad:name?.txt", "CON.txt", "trail. ", "sub:dir"):
                assert not os.path.exists(os.path.join(hg, bad)), f"invalid name leaked: {bad}"
            assert os.path.isfile(os.path.join(hg, "_CON.txt")), "reserved rename missing"
        blob = os.path.join(hg, "data", "blob.bin")
        assert os.path.isfile(blob), "blob missing"
        assert open(blob, "rb").read() == expected_blob, "blob corrupted on copy"

        transfer(hdd, ssd2, name, move=True, verify=True, src_posix=False, dst_posix=True)
        rg = os.path.join(ssd2, name)
        if not IS_WIN:
            assert os.path.isfile(os.path.join(rg, "bad:name?.txt")), "original name not restored"
            assert os.path.isfile(os.path.join(rg, "CON.txt")), "reserved original not restored"
            assert os.path.isfile(os.path.join(rg, "trail. ")), "trailing original not restored"
            assert os.path.isfile(os.path.join(rg, "sub:dir", "x.txt")), "dir original not restored"
            if have_symlink:
                assert os.path.isfile(os.path.join(rg, "link.txt")) and os.path.islink(os.path.join(rg, "link.txt")), "symlink not restored"
                assert os.readlink(os.path.join(rg, "link.txt")) == "data/blob.bin", "symlink target wrong"
            assert os.stat(os.path.join(rg, "start.sh")).st_mode & 0o111, "exec bit not restored"
            assert open(os.path.join(rg, "bad:name?.txt")).read() == "weird"
        assert open(os.path.join(rg, "data", "blob.bin"), "rb").read() == expected_blob
        assert open(os.path.join(rg, "start.sh")).read().startswith("#!/bin/sh")
        _p("SELFTEST OK")
        return 0
    except Exception as e:
        import traceback
        _p("SELFTEST FAIL:", repr(e))
        _p(traceback.format_exc())
        return 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(run_selftest())
    _run_gui()
