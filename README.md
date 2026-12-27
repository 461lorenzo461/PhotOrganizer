# PhotOrganizer

A small Python tool that organizes the photos in a folder by date and/or geographical location, using their EXIF metadata. Videos can optionally be organized along with them.

It works in two passes: it first scans **all** photos to learn the time range and the locations involved, then creates the folder structure up front and finally copies (or moves) the photos into it.

## Installation

Requires Python 3.9+.

```
pip install -r requirements.txt
```

## Usage

1. Edit [config/config.json](config/config.json) (at minimum `in_path` and `out_path`).
2. Run:

```
python run.py
```

You can also point to a different config file:

```
python run.py --config path/to/config.json
```

Progress bars show the scanning and copying/moving phases.

## Configuration

```json
{
    "in_path": "C:/photos/incoming",
    "out_path": "C:/photos/organized",
    "log_path": "",
    "log_level": "info",
    "file_types": [".jpg", ".jpeg", ".png", ".gif"],
    "organization_strategy": "date",
    "mode": "copy",
    "videos": {
        "enabled": false,
        "file_types": [".mp4", ".mov", ".m4v", ".3gp", ".avi", ".mkv", ".wmv"]
    },
    "summary": {
        "enabled": true,
        "file_name": "summary.txt"
    }
}
```

| Key | Values | Description |
|---|---|---|
| `in_path` | path | Folder containing the photos to organize (scanned recursively). |
| `out_path` | path | Destination folder, created if missing. |
| `log_path` | path | Where the log file is written. Empty = use `out_path`. |
| `log_level` | `none`, `info`, `extended` | See [Logging](#logging). |
| `file_types` | list of extensions | Which files are treated as photos. |
| `organization_strategy` | `date`, `geo`, `mix` | See [Strategies](#strategies). |
| `mode` | `copy`, `move` | `copy` leaves the originals in place, `move` relocates them. |
| `videos` | `enabled`, `file_types` | Also organize videos. Optional, off by default. See [Videos](#videos). |
| `summary` | `enabled`, `file_name` | Write a summary file in every folder that receives photos. |

## Strategies

- **`date`** — organized by year, then month:

  ```
  out/2023/07_July/photo.jpg
  ```

- **`geo`** — organized by location (offline reverse geocoding of the GPS coordinates):

  ```
  out/Rome (IT)/photo.jpg
  ```

- **`mix`** — by month, with a location subfolder inside each month:

  ```
  out/2023/07_July/Rome (IT)/photo.jpg
  ```

Photos missing the required metadata go to `out/unorganized`. In `mix` mode, a photo with a date but no GPS data stays directly in its month folder.

## Videos

Set `videos.enabled` to `true` to organize videos together with the photos: same folders, same strategy, same `mode`. `videos.file_types` lists the extensions treated as videos; if omitted, the list shown above is used.

- **Date** — read from the metadata of MP4/QuickTime files (`.mp4`, `.mov`, `.m4v`, `.3gp`). For any other format, or when that metadata is missing, the file's modification time is used instead, so a video always has a date.
- **Location** — read from the GPS position that phones store in MP4/QuickTime files. A video without it is treated like a photo without GPS data.

## Logging

- `none` — console output only, no log file.
- `info` — logs photos that could not be organized due to missing metadata.
- `extended` — also logs every scanned photo, every transfer, and partial cases (e.g. organized by date but missing location).

## Summary

When enabled, each folder that receives photos gets a summary file with the number of photos (and of videos, if any), the date of the first and last photo, and the locations present.

## Running again on the same destination

The destination can already contain the folders of a previous run: new photos are added to them.

- A photo that is already there is skipped instead of being copied again. It counts as already there when its destination folder holds a file with the same name and either the same size and modification time, or the same content.
- In `move` mode, a skipped photo is left in the input folder.
- Summaries are rewritten to cover everything in the folder, old and new.

## Notes

- Name collisions between different photos are resolved automatically (`photo.jpg` → `photo_1.jpg`).
- The first run with `geo`/`mix` takes a few extra seconds while `reverse_geocoder` loads its offline dataset.
- If a file collision or interruption occurs in `copy` mode, the originals are always untouched.
