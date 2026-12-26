# GameSync

GUI tool to move/copy game folders between a fast SSD and the shared NTFS HDD
(`SharedData` / `/mnt/hdd/Games/Installed`), with verified copies and
cross-OS-safe file handling.

## Files

- `GameSync-linux` — launcher for CachyOS (Python 3 + Tkinter).
- `gamesync.py` — shared source (both builds come from this file).
- `repack_tab.py` — secondary tab module loaded by `gamesync.py`.

## Linux usage

Run `./GameSync-linux` (or the desktop icon).

- SSD games: `~/Games/`
- Shared HDD: `/mnt/hdd/Games/Installed/`
- Select a game, then Move/Copy between sides. "Verify SHA-256 after copy"
  is on by default; a move deletes the source only after verification.
- If the HDD is not mounted at `/mnt/hdd`, the app refuses to create/write there.

## Windows usage

Run `python gamesync.py` on Windows (a standalone `.exe` can be built from
the same source with PyInstaller).

- First time: click **Choose…** on the SSD row and pick your Windows games
  folder (e.g. `C:\Games`).
- Shared HDD is auto-detected as the drive labelled `SharedData`
  (`<drive>:\Games\Installed`); use **Choose…** if not found.
- Same Move/Copy buttons. A folder copied from CachyOS appears here and can be
  run directly from the HDD or copied to the Windows SSD.

## What it handles automatically

- Copies only after checking free space; writes into a hidden staging folder,
  verifies every file (optional SHA-256), then swaps into place.
- Move never deletes the source until the destination copy verified.
- Overwrite: asks first, keeps the old destination as a hidden backup until
  the new copy succeeds.
- NTFS name safety: when a POSIX game contains names Windows rejects
  (`: ? * < > | " / \`, trailing dots/spaces, `CON`/`PRN`/etc.), names are
  sanitised on the HDD and recorded in `.gamesync.json`; they are restored
  when the game is moved back to the Linux SSD.
- Linux permissions and symlinks (e.g. Wine prefix `dosdevices`) are recorded
  in `.gamesync.json` and restored on the way back to the Linux SSD.
- The Windows game folder structure is untouched, so `.exe` games remain
  directly runnable from the HDD on Windows.
- For pure Windows→NTFS moves an existing `.gamesync.json` is carried along.

## Notes / limits

- Saves live outside the game folder on both systems (Documents/AppData on
  Windows, Wine prefix / home dirs on Linux). GameSync does not move or sync
  save data; folder moves leave saves untouched.
- Symlinks cannot exist on NTFS, so a Linux Wine prefix archived on the HDD
  is not runnable there; move it back to the Linux SSD first.
- Self-test: `python3 gamesync.py --selftest` (or `GameSync.exe --selftest`).

## License

MIT — see [LICENSE](LICENSE).
