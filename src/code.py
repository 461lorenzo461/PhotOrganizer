import argparse
import shutil
import sys
from datetime import datetime
from pathlib import Path
 
from PIL import Image
from PIL.ExifTags import TAGS, GPSTAGS
import json
import reverse_geocoder as rg

CONFIG_FILE = Path(__file__).parent.parent / 'config' / 'config.json'

def load_config(config_file=CONFIG_FILE):
    with open(config_file, 'r') as f:
        config = json.load(f)
    return config

def main():
    config = load_config()
    in_path = Path(config['in_path'])
    out_path = Path(config['out_path'])
    log_path = Path(config['log_path'])
    file_types = config['file_types']
    organization_strategy = config['organization_strategy']
    mode = config['mode']

    if not in_path.exists():
        print(f"Input path {in_path} does not exist.")
        sys.exit(1)

    if not out_path.exists():
        out_path.mkdir(parents=True)

