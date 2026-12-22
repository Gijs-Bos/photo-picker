# Photo Picker

Go through thousands of photos in folders on your Mac, select the good ones with the space bar, and move them to an `uploads` folder.

![Grid with selected photos](docs/grid.png)

I wanted to fill a digital photo frame from 10,000+ photos on an external drive. In Finder, previewing a few pictures loses the selection you already made, and the view resets when you change folders. Photo Picker keeps your selection until you do something with it.

## What it does

- Shows your folders on the left and a thumbnail grid on the right.
- Keeps your selection while you preview, change folders, or restart the tool.
- Shows up to 12 photos side by side, so you can pick the best of a series.
- Lets you mark folders as done and jump to the next one.
- Shows how much you have processed: photos in finished folders, plus photos already in `uploads`.
- Moves the selected photos from all folders at once. Each photo goes into an `uploads` folder inside its own folder.
- Shows those `uploads` folders in the list, so you can check what is in them.
- Can undo moves, also after a restart.
- Opens any folder in Finder: right-click it in the list.

![Comparing four photos](docs/compare.png)

## Start

You need a Mac with Python 3.9 or newer. If `python3 --version` does not work in Terminal, run `xcode-select --install` first. There are no other dependencies.

```
git clone https://github.com/Gijs-Bos/photo-picker.git ~/photo-picker
python3 ~/photo-picker/photo_picker.py
```

It opens in your browser. Click **Choose folder** and pick the folder with your photos. If macOS asks whether Terminal may access the drive, click Allow. Keep the Terminal window open while you work.

After that you can also double-click `Photo Picker.command`. If you downloaded the ZIP instead of using `git clone`, macOS may block that file; use the `python3` command.

## Keys

| Grid | |
|---|---|
| Space | Select on or off |
| Arrows | Move around |
| Shift + arrows, Shift-click, Cmd-click | Highlight several photos |
| Enter | Preview what is highlighted |
| D | Mark the folder as done, go to the next one |
| M | Move the selected photos to `uploads` (asks first) |

| Preview | |
|---|---|
| Space, or click a photo | Select on or off |
| Left / right | Next photo, then the next set of the same size |
| Shift + left / right | Skip a whole set |
| + / - | Show more or fewer photos at once |
| Enter | Zoom in on one photo and back |
| M | Move the selected photos to `uploads` (asks first) |
| Esc | Back to the grid |

## Your photos

- **Nothing is uploaded.** The tool runs on your Mac and is only reachable from your Mac. The `uploads` folder is just a folder.
- **Photos are never deleted or overwritten.** They are moved. If a name already exists in `uploads`, the new file gets a number.
- This is a young tool that moves original files. Have a backup, and try it on one folder first.

It stores its data in two places:

- `~/Library/Application Support/PhotoPicker`: selection, finished folders and undo history
- `~/Library/Caches/PhotoPicker`: thumbnails, trimmed to 1 GB at each start and safe to delete

## Limits

- macOS only. It uses the built-in `sips` for thumbnails.
- Photos only: JPEG, PNG, GIF, WebP, HEIC, TIFF, BMP, AVIF and common RAW formats. What can be previewed depends on what your macOS version can read.
- Live Photos: the picture moves, the video clip stays.
- RAW + JPEG pairs count as two photos.
- It works on normal folders, not inside an Apple Photos library.

## How it was made

The code was written by Claude (Anthropic's AI), directed by me. I am not a developer. Bug reports and code reviews are very welcome.

## Licence

[Apache 2.0](LICENSE)
