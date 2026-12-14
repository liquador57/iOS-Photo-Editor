# iOS Photo Editor

A photo editor for Windows that works like the edit screen in iPhone Photos: round dials, a ruler you drag, filters and a crop frame. It opens camera RAW files and runs entirely on your own PC.

![Adjusting warmth](docs/adjust.jpg)
![Straightening and cropping](docs/crop.jpg)

## What it does

- **Adjust:** Auto, Exposure, Brilliance, Highlights, Shadows, Contrast, Brightness, Black Point, Saturation, Vibrance, Warmth, Tint, Sharpness, Definition, Noise Reduction and Vignette
- **Filters:** Vivid, Dramatic, Mono, Silvertone and Noir, including the warm and cool versions, each with a strength slider
- **Crop:** straighten, vertical and horizontal tilt, rotate, flip and fixed shapes such as square or 16:9
- **Batch edits:** copy the edits from one photo and save them onto many. Each photo keeps its own crop.
- **Originals are never changed.** Edits are saved as full-size JPGs, and reopening a photo puts every slider back where you left it.

## Run it

You need Windows, [Python](https://www.python.org/downloads/) (added to PATH) and Microsoft Edge or another modern browser.

1. Download this repository.
2. Run `pip install -r requirements.txt` in its folder.
3. Double-click `Photo Editor.bat`.

Plug in a camera's SD card and press **Refresh**, or drag photos into the window. Finished photos go to the `Edited` folder.

It opens JPG, PNG, TIFF and these RAW types: CR2, CR3, DNG, NEF, ARW, RAF, ORF and RW2. HEIC isn't supported. RAW support comes from LibRaw and has only been tested here with a generated DNG file.

## Controls

| Action | How |
| --- | --- |
| Change a setting | Drag the ruler, scroll over it, or press ← and → |
| Pick another tool | Click a dial, or press ↑ and ↓ |
| Reset a setting | Double-click the ruler |
| Turn an adjustment off or on | Click its dial again |
| See the original | Press and hold the photo |
| Zoom | Scroll over the photo |
| Undo / redo | Ctrl+Z / Ctrl+Y |

## How it works

- `server.py` is a small local web server. It decodes the photo to 16-bit floating point with rawpy and NumPy, and keeps RAW highlight detail above white so the Highlights slider can recover it.
- `index.html` is the whole interface. One WebGL2 shader does all the editing maths for both the live preview and the full-size export.
- Shadows, Highlights, Brilliance and Definition use a guided filter, which lets bright and dark areas move separately without halos around edges.
- Crop, straighten and tilt are combined into one 3×3 matrix, so the photo is only resampled once.
- The server only listens on `127.0.0.1` and rejects requests from other websites.

## Not affiliated with Apple

This is an independent project. It contains no Apple code or artwork. The sliders and filters are my own approximations, so results won't match an iPhone exactly. iPhone and iOS are trademarks of their respective owners.
