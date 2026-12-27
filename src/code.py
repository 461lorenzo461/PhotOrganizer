import argparse
import filecmp
import json
import logging
import re
import shutil
import struct
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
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

# Video constants. Metadata is only read from containers made of QuickTime/MP4 atoms.
DEFAULT_VIDEO_TYPES = ['.mp4', '.mov', '.m4v', '.3gp', '.avi', '.mkv', '.wmv']
QUICKTIME_TYPES = {'.mp4', '.mov', '.m4v', '.3gp', '.3g2'}
QUICKTIME_EPOCH = datetime(1904, 1, 1, tzinfo=timezone.utc)
QUICKTIME_KEY_DATE = 'com.apple.quicktime.creationdate'
QUICKTIME_KEY_LOCATION = 'com.apple.quicktime.location.ISO6709'
QUICKTIME_TEXT_LIMIT = 256
ISO6709_PATTERN = re.compile(r'([+-]\d+(?:\.\d+)?)([+-]\d+(?:\.\d+)?)')

MONTH_NAMES = [
    'January', 'February', 'March', 'April', 'May', 'June',
    'July', 'August', 'September', 'October', 'November', 'December',
]

UNORGANIZED_DIR = 'unorganized'
MTIME_TOLERANCE = 2  # seconds: FAT file systems only store even seconds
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
    is_video: bool = False
    destination: Path = field(default=None)
    already_there: bool = False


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


def _iter_atoms(f, start: int, end: int):
    """Yield (type, payload_start, payload_end) for each QuickTime/MP4 atom in a byte range."""
    pos = start
    while pos + 8 <= end:
        f.seek(pos)
        size, kind = struct.unpack('>I4s', f.read(8))
        header = 8
        if size == 1:  # 64-bit size stored after the type
            size = struct.unpack('>Q', f.read(8))[0]
            header = 16
        elif size == 0:  # atom runs to the end of its container
            size = end - pos
        if size < header:
            return
        yield kind, pos + header, min(pos + size, end)
        pos += size


def _find_atom(f, start: int, end: int, wanted: bytes) -> Optional[Tuple[int, int]]:
    for kind, payload_start, payload_end in _iter_atoms(f, start, end):
        if kind == wanted:
            return payload_start, payload_end
    return None


def _read_atom_text(f, start: int, end: int) -> str:
    f.seek(start)
    length = max(0, min(end - start, QUICKTIME_TEXT_LIMIT))
    return f.read(length).decode('utf-8', 'replace').strip('\x00 ')


def _read_quicktime_keys(f, start: int, end: int) -> dict:
    """Return the Apple metadata (key name -> text) stored in a 'meta' atom."""
    # MP4 prefixes the content of 'meta' with 4 bytes of version/flags, QuickTime does not.
    f.seek(start + 4)
    if f.read(4) != b'hdlr':
        start += 4
    keys = _find_atom(f, start, end, b'keys')
    values = _find_atom(f, start, end, b'ilst')
    if keys is None or values is None:
        return {}

    # After version/flags and the entry count, each key is laid out like an atom.
    names = [_read_atom_text(f, a, b) for _, a, b in list(_iter_atoms(f, keys[0] + 8, keys[1]))]

    # Each value is named after the 1-based index of its key and wraps a 'data' atom,
    # whose text follows 8 bytes of type and locale.
    tags = {}
    for kind, value_start, value_end in list(_iter_atoms(f, *values)):
        index = int.from_bytes(kind, 'big')
        data = _find_atom(f, value_start, value_end, b'data')
        if data is not None and 1 <= index <= len(names):
            tags[names[index - 1]] = _read_atom_text(f, data[0] + 8, data[1])
    return tags


def _parse_quicktime_date(value) -> Optional[datetime]:
    """Parse '2016-08-18T19:02:26+0200', keeping the local time of the shot as EXIF does."""
    try:
        return datetime.strptime(value, '%Y-%m-%dT%H:%M:%S%z').replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


def _read_mvhd_date(f, start: int) -> Optional[datetime]:
    """Read the creation time of the movie header: UTC seconds since 1904, 0 if never set."""
    f.seek(start)
    version = f.read(1)
    f.seek(start + 4)
    if version == b'\x01':
        seconds = struct.unpack('>Q', f.read(8))[0]
    else:
        seconds = struct.unpack('>I', f.read(4))[0]
    if not seconds:
        return None
    return (QUICKTIME_EPOCH + timedelta(seconds=seconds)).astimezone().replace(tzinfo=None)


def _parse_iso6709(value) -> Optional[Tuple[float, float]]:
    """Parse a '+41.0626+014.3345+035.000/' location into (lat, lon)."""
    match = ISO6709_PATTERN.match(value or '')
    if not match:
        return None
    lat, lon = float(match.group(1)), float(match.group(2))
    if abs(lat) > 90 or abs(lon) > 180:
        return None
    return lat, lon


def _read_quicktime_metadata(path: Path) -> Tuple[Optional[datetime], Optional[Tuple[float, float]]]:
    """Return (taken_at, (lat, lon)) from the 'moov' atom of an MP4/MOV file; either can be None."""
    with open(path, 'rb') as f:
        moov = _find_atom(f, 0, f.seek(0, 2), b'moov')
        if moov is None:
            return None, None
        meta = _find_atom(f, *moov, b'meta')
        udta = _find_atom(f, *moov, b'udta')
        mvhd = _find_atom(f, *moov, b'mvhd')
        tags = _read_quicktime_keys(f, *meta) if meta else {}

        def user_data(kind: bytes) -> Optional[str]:
            # User data text follows 2 bytes of length and 2 of language code.
            atom = _find_atom(f, *udta, kind) if udta else None
            return _read_atom_text(f, atom[0] + 4, atom[1]) if atom else None

        taken_at = (
            _parse_quicktime_date(tags.get(QUICKTIME_KEY_DATE))
            or _parse_quicktime_date(user_data(b'\xa9day'))
            or (_read_mvhd_date(f, mvhd[0]) if mvhd else None)
        )
        gps = _parse_iso6709(tags.get(QUICKTIME_KEY_LOCATION) or user_data(b'\xa9xyz'))
    return taken_at, gps


def extract_video_metadata(path: Path) -> Tuple[Optional[datetime], Optional[Tuple[float, float]]]:
    """Return (taken_at, (lat, lon)) for a video; the date falls back to the file's modification time."""
    taken_at, gps = None, None
    if path.suffix.lower() in QUICKTIME_TYPES:
        try:
            taken_at, gps = _read_quicktime_metadata(path)
        except Exception as exc:
            logger.debug("Could not read %s: %s", path, exc)

    if taken_at is None:
        try:
            taken_at = datetime.fromtimestamp(path.stat().st_mtime)
            logger.debug("%s has no date metadata, using its modification time.", path.name)
        except (OSError, OverflowError, ValueError):
            pass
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


def read_photo(path: Path, is_video: bool) -> Photo:
    taken_at, gps = extract_video_metadata(path) if is_video else extract_metadata(path)
    return Photo(path=path, taken_at=taken_at, gps=gps, is_video=is_video)


def scan_photos(in_path: Path, out_path: Path, file_types, video_types=()) -> list:
    """First pass: find every photo (and video) and collect its metadata before touching anything."""
    video_extensions = {ext.lower() for ext in video_types}
    extensions = {ext.lower() for ext in file_types} | video_extensions
    candidates = [
        entry for entry in sorted(in_path.rglob('*'))
        if entry.is_file() and entry.suffix.lower() in extensions
        and out_path not in entry.parents and entry.parent != out_path
    ]
    photos = []
    for entry in tqdm(candidates, desc='Scanning files', unit='file'):
        photo = read_photo(entry, entry.suffix.lower() in video_extensions)
        photos.append(photo)
        logger.debug("Scanned %s: date=%s gps=%s", entry.name, photo.taken_at, photo.gps)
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


def same_file(source: Path, candidate: Path) -> bool:
    """True if candidate is already a copy of source: same size and modification time, or same content."""
    source_stat, candidate_stat = source.stat(), candidate.stat()
    if source_stat.st_size != candidate_stat.st_size:
        return False
    if abs(source_stat.st_mtime - candidate_stat.st_mtime) <= MTIME_TOLERANCE:
        return True
    return filecmp.cmp(source, candidate, shallow=False)


def find_destination(dest_dir: Path, source: Path) -> Tuple[Path, bool]:
    """Return (destination, already_there) for a photo.

    Avoid overwriting: photo.jpg -> photo_1.jpg -> photo_2.jpg ... unless one of
    those is already a copy of the photo, left there by a previous run.
    """
    candidate = dest_dir / source.name
    stem, suffix = candidate.stem, candidate.suffix
    counter = 1
    while candidate.exists():
        if same_file(source, candidate):
            return candidate, True
        candidate = dest_dir / f"{stem}_{counter}{suffix}"
        counter += 1
    return candidate, False


def transfer_photos(photos, mode: str):
    """Second pass: folders already exist, now copy or move every photo that is not already there."""
    label = 'Copying files' if mode == 'copy' else 'Moving files'
    for photo in tqdm(photos, desc=label, unit='file'):
        photo.destination, photo.already_there = find_destination(photo.dest_dir, photo.path)
        if photo.already_there:
            logger.debug("%s is already in the destination as %s, skipped.", photo.path, photo.destination)
            continue
        if mode == 'copy':
            shutil.copy2(photo.path, photo.destination)
        else:
            shutil.move(str(photo.path), str(photo.destination))
        logger.debug("%s -> %s", photo.path, photo.destination)


def scan_existing(photos, file_types, video_types) -> list:
    """Collect what the destination folders already held before this run, so that summaries cover it too."""
    video_extensions = {ext.lower() for ext in video_types}
    extensions = {ext.lower() for ext in file_types} | video_extensions
    handled = {(p.dest_dir, p.destination.name.lower()) for p in photos}
    candidates = [
        entry for folder in sorted({p.dest_dir for p in photos}) for entry in sorted(folder.iterdir())
        if entry.is_file() and entry.suffix.lower() in extensions
        and (folder, entry.name.lower()) not in handled
    ]
    existing = []
    for entry in tqdm(candidates, desc='Scanning existing files', unit='file', disable=not candidates):
        photo = read_photo(entry, entry.suffix.lower() in video_extensions)
        photo.dest_dir, photo.destination = entry.parent, entry
        existing.append(photo)
    resolve_locations(existing)
    return existing


def write_summaries(photos, file_name: str):
    """Write a summary file in every folder that received photos."""
    # One entry per file in the folder: identical photos share the same destination.
    by_folder = {}
    for photo in photos:
        by_folder.setdefault(photo.dest_dir, {}).setdefault(photo.destination.name.lower(), photo)

    for folder, files in by_folder.items():
        group = list(files.values())
        pictures = [p for p in group if not p.is_video]
        dated = sorted((p for p in pictures if p.taken_at), key=lambda p: p.taken_at)
        locations = sorted({p.location for p in group if p.location})
        lines = [f"Summary for {folder.name}", f"Photos: {len(pictures)}"]
        if len(pictures) < len(group):
            lines.append(f"Videos: {len(group) - len(pictures)}")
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
    videos = config.get('videos', {})
    video_types = videos.get('file_types', DEFAULT_VIDEO_TYPES) if videos.get('enabled') else []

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
    photos = scan_photos(in_path, out_path, file_types, video_types)
    if not photos:
        logger.info("No %s found in %s.", 'photos or videos' if video_types else 'photos', in_path)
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
        existing = scan_existing(photos, file_types, video_types)
        write_summaries(photos + existing, summary_file_name)

    transferred = [p for p in photos if not p.already_there]
    organized = sum(1 for p in transferred if p.dest_dir.name != UNORGANIZED_DIR)
    video_count = sum(1 for p in photos if p.is_video)
    processed = f"{len(photos) - video_count} photos"
    if video_types:
        processed += f" and {video_count} videos"
    logger.info(
        "Done: %s processed (%d organized, %d unorganized, %d already there) with strategy '%s' in '%s' mode.",
        processed, organized, len(transferred) - organized, len(photos) - len(transferred), strategy, mode,
    )


if __name__ == '__main__':
    main()
