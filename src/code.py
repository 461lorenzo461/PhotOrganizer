import argparse
import json
import logging
import shutil
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional, Tuple

from PIL import Image
import reverse_geocoder as rg
from tqdm import tqdm

CONFIG_FILE = Path(__file__).parent.parent / 'config' / 'config.json'

# EXIF tag constants
EXIF_IFD_POINTER = 0x8769
GPS_IFD_POINTER = 0x8825
TAG_DATETIME_ORIGINAL = 36867
TAG_DATETIME_DIGITIZED = 36868
TAG_DATETIME = 306
GPS_LATITUDE_REF = 1
GPS_LATITUDE = 2
GPS_LONGITUDE_REF = 3
GPS_LONGITUDE = 4

MONTH_NAMES = [
    'January', 'February', 'March', 'April', 'May', 'June',
    'July', 'August', 'September', 'October', 'November', 'December',
]

UNORGANIZED_DIR = 'unorganized'
LOG_LEVELS = {'none': 0, 'info': 1, 'extended': 2}
VALID_STRATEGIES = ('date', 'geo', 'mix')
VALID_MODES = ('copy', 'move')

INVALID_FOLDER_CHARS = '<>:"/\\|?*'

logger = logging.getLogger('photorganizer')


@dataclass
class Photo:
    path: Path
    taken_at: Optional[datetime] = None
    gps: Optional[Tuple[float, float]] = None
    location: Optional[str] = None
    dest_dir: Path = field(default=None)


class TqdmLoggingHandler(logging.Handler):
    """Console handler that prints through tqdm so log lines don't break the progress bar."""

    def emit(self, record):
        try:
            tqdm.write(self.format(record))
        except Exception:
            self.handleError(record)


def load_config(config_file=CONFIG_FILE):
    with open(config_file, 'r', encoding='utf-8-sig') as f:
        config = json.load(f)
    return config


def setup_logging(log_path: Path, log_level: str):
    """Log to console always; to a file inside log_path unless level is 'none'."""
    level_num = LOG_LEVELS[log_level]
    logger.setLevel(logging.DEBUG)

    console = TqdmLoggingHandler()
    console.setLevel(logging.INFO)
    console.setFormatter(logging.Formatter('%(message)s'))
    logger.addHandler(console)

    if level_num > 0:
        log_path.mkdir(parents=True, exist_ok=True)
        log_file = log_path / f"photorganizer_{datetime.now():%Y%m%d_%H%M%S}.log"
        # 'extended' also captures DEBUG records (partial metadata, per-file detail)
        file_handler = logging.FileHandler(log_file, encoding='utf-8')
        file_handler.setLevel(logging.DEBUG if level_num >= 2 else logging.INFO)
        file_handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
        logger.addHandler(file_handler)


def _parse_exif_datetime(value) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.strptime(str(value).strip().strip('\x00'), '%Y:%m:%d %H:%M:%S')
    except ValueError:
        return None


def _gps_to_decimal(values, ref) -> Optional[float]:
    try:
        degrees, minutes, seconds = (float(v) for v in values)
        decimal = degrees + minutes / 60 + seconds / 3600
        if ref in ('S', 'W'):
            decimal = -decimal
        return decimal
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def extract_metadata(path: Path) -> Tuple[Optional[datetime], Optional[Tuple[float, float]]]:
    """Return (taken_at, (lat, lon)) from EXIF; either can be None."""
    try:
        with Image.open(path) as img:
            exif = img.getexif()
    except Exception as exc:
        logger.debug("Could not read %s: %s", path, exc)
        return None, None

    if not exif:
        return None, None

    exif_ifd = exif.get_ifd(EXIF_IFD_POINTER)
    raw_date = (
        exif_ifd.get(TAG_DATETIME_ORIGINAL)
        or exif_ifd.get(TAG_DATETIME_DIGITIZED)
        or exif.get(TAG_DATETIME)
    )
    taken_at = _parse_exif_datetime(raw_date)

    gps = None
    gps_ifd = exif.get_ifd(GPS_IFD_POINTER)
    if gps_ifd:
        lat = _gps_to_decimal(gps_ifd.get(GPS_LATITUDE), gps_ifd.get(GPS_LATITUDE_REF))
        lon = _gps_to_decimal(gps_ifd.get(GPS_LONGITUDE), gps_ifd.get(GPS_LONGITUDE_REF))
        if lat is not None and lon is not None:
            gps = (lat, lon)

    return taken_at, gps


def sanitize_folder_name(name: str) -> str:
    for char in INVALID_FOLDER_CHARS:
        name = name.replace(char, '_')
    return name.strip().strip('.') or 'unknown'


def resolve_locations(photos):
    """Reverse-geocode all photos with GPS data in a single batch."""
    with_gps = [p for p in photos if p.gps]
    if not with_gps:
        return
    results = rg.search([p.gps for p in with_gps], mode=1)
    for photo, result in zip(with_gps, results):
        photo.location = sanitize_folder_name(f"{result['name']} ({result['cc']})")


def scan_photos(in_path: Path, out_path: Path, file_types) -> list:
    """First pass: find every photo and collect its metadata before touching anything."""
    extensions = {ext.lower() for ext in file_types}
    candidates = [
        entry for entry in sorted(in_path.rglob('*'))
        if entry.is_file() and entry.suffix.lower() in extensions
        and out_path not in entry.parents and entry.parent != out_path
    ]
    photos = []
    for entry in tqdm(candidates, desc='Scanning photos', unit='photo'):
        taken_at, gps = extract_metadata(entry)
        photos.append(Photo(path=entry, taken_at=taken_at, gps=gps))
        logger.debug("Scanned %s: date=%s gps=%s", entry.name, taken_at, gps)
    return photos


def month_folder(dt: datetime) -> str:
    return f"{dt.month:02d}_{MONTH_NAMES[dt.month - 1]}"


def assign_destination(photo: Photo, out_path: Path, strategy: str):
    """Decide the destination folder for a photo; log photos we cannot fully organize."""
    if strategy == 'date':
        if photo.taken_at is None:
            logger.info("Could not organize %s: no date metadata.", photo.path.name)
            photo.dest_dir = out_path / UNORGANIZED_DIR
        else:
            photo.dest_dir = out_path / str(photo.taken_at.year) / month_folder(photo.taken_at)

    elif strategy == 'geo':
        if photo.location is None:
            logger.info("Could not organize %s: no GPS metadata.", photo.path.name)
            photo.dest_dir = out_path / UNORGANIZED_DIR
        else:
            photo.dest_dir = out_path / photo.location

    elif strategy == 'mix':
        if photo.taken_at is None:
            logger.info("Could not organize %s: no date metadata.", photo.path.name)
            photo.dest_dir = out_path / UNORGANIZED_DIR
        else:
            base = out_path / str(photo.taken_at.year) / month_folder(photo.taken_at)
            if photo.location is None:
                logger.debug("%s organized by date but has no location.", photo.path.name)
                photo.dest_dir = base
            else:
                photo.dest_dir = base / photo.location


def unique_destination(dest_dir: Path, name: str) -> Path:
    """Avoid overwriting: photo.jpg -> photo_1.jpg -> photo_2.jpg ..."""
    candidate = dest_dir / name
    stem, suffix = candidate.stem, candidate.suffix
    counter = 1
    while candidate.exists():
        candidate = dest_dir / f"{stem}_{counter}{suffix}"
        counter += 1
    return candidate


def transfer_photos(photos, mode: str):
    """Second pass: folders already exist, now copy or move every photo."""
    label = 'Copying photos' if mode == 'copy' else 'Moving photos'
    for photo in tqdm(photos, desc=label, unit='photo'):
        destination = unique_destination(photo.dest_dir, photo.path.name)
        if mode == 'copy':
            shutil.copy2(photo.path, destination)
        else:
            shutil.move(str(photo.path), str(destination))
        logger.debug("%s -> %s", photo.path, destination)


def write_summaries(photos, file_name: str):
    """Write a summary file in every folder that received photos."""
    by_folder = {}
    for photo in photos:
        by_folder.setdefault(photo.dest_dir, []).append(photo)

    for folder, group in by_folder.items():
        dated = sorted((p for p in group if p.taken_at), key=lambda p: p.taken_at)
        locations = sorted({p.location for p in group if p.location})
        lines = [f"Summary for {folder.name}", f"Photos: {len(group)}"]
        if dated:
            lines.append(f"First photo: {dated[0].taken_at:%Y-%m-%d %H:%M:%S} ({dated[0].path.name})")
            lines.append(f"Last photo: {dated[-1].taken_at:%Y-%m-%d %H:%M:%S} ({dated[-1].path.name})")
        if locations:
            lines.append(f"Locations: {', '.join(locations)}")
        (folder / file_name).write_text('\n'.join(lines) + '\n', encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description='Organize photos by date and/or location using EXIF metadata.')
    parser.add_argument('--config', type=Path, default=CONFIG_FILE, help='Path to the config file.')
    args = parser.parse_args()

    config = load_config(args.config)
    in_path = Path(config['in_path'])
    out_path = Path(config['out_path'])
    log_path = Path(config['log_path']) if config.get('log_path') else out_path
    log_level = config.get('log_level', 'info')
    file_types = config['file_types']
    strategy = config['organization_strategy']
    mode = config['mode']
    summary_enabled = config['summary']['enabled']
    summary_file_name = config['summary']['file_name']

    if strategy not in VALID_STRATEGIES:
        print(f"Invalid organization_strategy '{strategy}'. Allowed values: {', '.join(VALID_STRATEGIES)}.")
        sys.exit(1)
    if mode not in VALID_MODES:
        print(f"Invalid mode '{mode}'. Allowed values: {', '.join(VALID_MODES)}.")
        sys.exit(1)
    if log_level not in LOG_LEVELS:
        print(f"Invalid log_level '{log_level}'. Allowed values: {', '.join(LOG_LEVELS)}.")
        sys.exit(1)
    if not in_path.exists():
        print(f"Input path {in_path} does not exist.")
        sys.exit(1)

    out_path.mkdir(parents=True, exist_ok=True)
    setup_logging(log_path, log_level)

    # Pass 1: scan everything first, so the full time range / set of locations
    # is known before any folder is created.
    photos = scan_photos(in_path, out_path, file_types)
    if not photos:
        logger.info("No photos found in %s.", in_path)
        return

    if strategy in ('geo', 'mix') or summary_enabled:
        resolve_locations(photos)

    for photo in photos:
        assign_destination(photo, out_path, strategy)

    # Create all folders up front, then transfer.
    for folder in sorted({p.dest_dir for p in photos}):
        folder.mkdir(parents=True, exist_ok=True)

    transfer_photos(photos, mode)

    if summary_enabled:
        write_summaries(photos, summary_file_name)

    organized = sum(1 for p in photos if p.dest_dir.name != UNORGANIZED_DIR)
    logger.info(
        "Done: %d photos processed (%d organized, %d unorganized) with strategy '%s' in '%s' mode.",
        len(photos), organized, len(photos) - organized, strategy, mode,
    )


if __name__ == '__main__':
    main()
