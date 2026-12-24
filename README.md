# Viking Library Studio

A visual, browser-based home for your LightBurn material settings. Everything is stored in Library Studio's own database, and the LightBurn material library (`.clb`) is exported from it, automatically after every change if you like.

![Library view](docs/screenshot_grid.png)

## Mac app (no Terminal needed)
1. Go to the [latest Mac build](https://github.com/VikingCreations/Library-Studio/releases/tag/mac-latest) and download the zip for your Mac: **arm64** for Apple Silicon (M1–M4), **x86_64** for Intel. (Apple menu → About This Mac shows which you have.)
2. Double-click the zip, then drag **Library Studio** into your **Applications** folder.
3. First launch only: the app isn't signed with a paid Apple Developer ID, so macOS will say it can't check it. Click **Done**, open **System Settings → Privacy & Security**, scroll down to the message about Library Studio and click **Open Anyway**, then confirm. After that it opens like any other app, and you can keep it in the Dock.

The app opens in its own window. Your database is kept in `~/Library/Application Support/Library Studio/library_studio.db` (use **LightBurn file… → Show in Finder** to see it). In the app, **Choose…** next to the export path opens a normal Mac save dialog.

A new build is made by GitHub automatically every time the code changes (see `.github/workflows/build-mac.yml`). To build it yourself on a Mac: `./packaging/build_mac.sh`.

## Run it from source

```
pip install -r requirements.txt
python library_studio.py          # opens in your browser at the address below
# or: pip install pywebview && python desktop.py   (own window)
```
Open http://127.0.0.1:5057 (only reachable from this computer).

The database is `library_studio.db`, created next to the script on first run. Use `--db path\to\file.db` to keep it somewhere else, for example a synced folder, and `--port` to change the port.

## First-time setup
1. Click **LightBurn file…**.
2. **Export file:** enter the path of the `.clb` you want LightBurn to load, then click **Save path**. Leave **Auto-export after every change** ticked.
3. **Import:** choose your existing `.clb` and click **Import file**. You only need to do this once. After that, the database is the master copy.

## Everyday use
- Materials are listed on the left. Each material's settings show as cards grouped by thickness and colour-coded by mode (Line, Fill, Offset Fill, Image).
- Click a card to edit description, thickness, material, mode, power, speed, passes, interval, DPI, dither and more. **All other LightBurn values** holds everything else LightBurn stores.
- **Notes** on each setting are kept in the database only and are never exported. Use them for test results, wood batches and air assist settings.
- Add, duplicate, move and delete settings and materials. **Undo** (Ctrl/Cmd+Z) steps back through the last 100 changes.
- **Download .clb** gives you a copy at any time, for example to share.

## How the LightBurn file is kept up to date
- With auto-export on, every change rewrites the export `.clb` straight away, replacing it in one step so LightBurn never reads a half-written file.
- Before the old file is overwritten, a copy goes in `<name>_backups` next to it, at most every 5 minutes and always before a manual export. The last 30 are kept.
- If the `.clb` is changed outside Library Studio, for example saved from LightBurn's own library window, auto-export pauses and a banner offers two choices: **Import those changes** (merge into the database) or **Overwrite with database**.
- LightBurn keeps the library in memory, so after changes here, load the file again in LightBurn's Library window to see them.

![LightBurn file panel](docs/screenshot_file.png)

## Import rules
- **Merge** adds new materials and settings. A setting with the same material, thickness and description has its LightBurn values replaced, and its notes are kept. Nothing is deleted.
- **Replace** clears the database and loads the file. Undo can reverse it.
- Any XML in the file that Library Studio doesn't recognise is stored and written back unchanged.

## Backing up the database
**LightBurn file… → Download database backup (.sql)** saves a full dump. You can also simply copy `library_studio.db` while the app is stopped.

## Database layout (SQLite)
| table | holds |
|---|---|
| `materials` | name, notes |
| `entries` | one LightBurn setting: material, description, thickness (NULL = none), notes, last changed |
| `cut_settings` | mode (`Cut`, `Scan`, `Offset`, `Image`) and its values, in LightBurn's order |
| `settings` | export path, auto-export, last export |
| `history` | snapshots for undo |
