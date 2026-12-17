# Viking Library Studio

A visual browser view of your LightBurn material library (`.clb`) that writes every change straight back to the file LightBurn reads.

## Run it
```
pip install -r requirements.txt
python library_studio.py "C:\path\to\YourLibrary.clb"
```
Open http://127.0.0.1:5057. Next time you can run `python library_studio.py` with no path and it reopens the last library.

![Library view](docs/screenshot_grid.png)

## What it does
- Materials in a sidebar; each material's settings show as cards grouped by thickness, colour-coded by mode (Line, Fill, Offset Fill, Image) with power and speed bars.
- Click a card to edit it: description, thickness, mode, power, speed, passes, interval, DPI, dither and more. "All other values" shows every other value LightBurn stored, and lets you add one.
- Add, duplicate, move and delete settings and materials. Ctrl/Cmd+Z undoes.
- Search across materials and settings, and filter by mode.

## How the file stays in sync
- Changes save to the `.clb` about half a second after you make them (atomic write, so LightBurn never reads a half-written file).
- Snapshots go to a `<library>_backups` folder next to the file: one when you first save in a session, then at most every 5 minutes, last 30 kept.
- The app checks the file every 2 seconds. If LightBurn saves it, the page reloads that version. If both changed at once, the file on disk wins and your last edit is not written.
- Anything in the file the app doesn't recognise is kept exactly as it was.

## With LightBurn open
LightBurn loads the library into memory, so after editing here, reload it in LightBurn's Library window (Load the same file) to see the changes. Avoid editing the same library in LightBurn and here at the same time.
