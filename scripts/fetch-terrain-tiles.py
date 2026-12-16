#!/usr/bin/env python3
import argparse
import gzip
import json
import math
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

WDQS_ENDPOINT = "https://query.wikidata.org/sparql"
TILE_SOURCE = "https://s3.amazonaws.com/elevation-tiles-prod/skadi/{row}/{name}.hgt.gz"
GDAL_IMAGE = "ghcr.io/osgeo/gdal:ubuntu-small-3.13.4"
USER_AGENT = "PeakerIngestion/1.0 (https://github.com/peaker-app) terrain-tiles"
SUFFIX_DIGITS = 2
MAX_SUFFIX_DIGITS = 4
QUERY_ATTEMPTS = 3
PAUSE_SECONDS = 2
CONVERSION_BATCH = 50

COORDINATES_QUERY = """
SELECT ?coord WHERE {{
  ?item wdt:P31/wdt:P279* wd:Q8502 ;
        wdt:P625 ?coord .
  FILTER NOT EXISTS {{ ?item wdt:P2044 [] }}
  FILTER(STRENDS(STR(?item), "{suffix}"))
}}
"""

TILE_PIXELS = 1201

CONVERT_SCRIPT = (
    'for source in /work/*.hgt; do '
    f'gdalwarp -q -ts {TILE_PIXELS} {TILE_PIXELS} -r max -co COMPRESS=DEFLATE -co PREDICTOR=2 "$source" '
    '"/tiles/$(basename "$source" .hgt).tif" && rm "$source"; '
    'done'
)


def parse_arguments():
    parser = argparse.ArgumentParser(
        description=(
            "Descarga solo las cuadriculas de 1 grado del modelo de terreno de Mapzen (30 m) donde "
            "Wikidata tiene alguna montana sin altitud y las guarda remuestreadas a 90 m quedandose "
            "con el maximo de cada celda, que es lo que mejor aproxima una cumbre. Es reanudable: "
            "salta las cuadriculas ya convertidas y reutiliza la lista guardada si existe."
        )
    )
    parser.add_argument("--terrain-dir", default="terrain", help="carpeta con config.yaml (por defecto: terrain)")
    parser.add_argument("--refresh", action="store_true", help="vuelve a pedir la lista de cuadriculas a Wikidata")
    return parser.parse_args()


def run_query(suffix):
    body = urllib.parse.urlencode({"query": COORDINATES_QUERY.format(suffix=suffix)}).encode()
    request = urllib.request.Request(
        WDQS_ENDPOINT,
        data=body,
        headers={"Accept": "application/sparql-results+json", "User-Agent": USER_AGENT},
    )
    with urllib.request.urlopen(request, timeout=90) as response:
        return [row["coord"]["value"] for row in json.load(response)["results"]["bindings"]]


def query_with_retries(suffix):
    for attempt in range(1, QUERY_ATTEMPTS + 1):
        try:
            return run_query(suffix)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, ConnectionError) as error:
            print(f"  sufijo {suffix}: intento {attempt} fallido ({error})", file=sys.stderr)
            time.sleep(PAUSE_SECONDS * attempt * 5)
    return None


def tile_of(point):
    if not point.startswith("Point("):
        return None
    longitude, latitude = map(float, point[len("Point("):-1].split())
    row = math.floor(latitude)
    column = math.floor(longitude)
    return f"{'N' if row >= 0 else 'S'}{abs(row):02d}{'E' if column >= 0 else 'W'}{abs(column):03d}"


def collect_tiles(suffix, tiles):
    points = query_with_retries(suffix)
    if points is None:
        if len(suffix) >= MAX_SUFFIX_DIGITS:
            raise SystemExit(f"Wikidata no responde para el sufijo {suffix}; vuelve a lanzar el script mas tarde.")
        for child in [f"{digit}{suffix}" for digit in range(10)] + [f"Q{suffix}"]:
            collect_tiles(child, tiles)
        return
    tiles.update(tile for tile in map(tile_of, points) if tile is not None)
    print(f"  sufijo {suffix}: {len(points)} montanas, {len(tiles)} cuadriculas acumuladas", flush=True)
    time.sleep(PAUSE_SECONDS)


def load_tile_list(tile_list, refresh):
    if tile_list.exists() and not refresh:
        return tile_list.read_text(encoding="utf-8").split()
    print("Pidiendo a Wikidata las coordenadas de las montanas sin altitud...")
    tiles = set()
    for number in range(10 ** SUFFIX_DIGITS):
        collect_tiles(f"{number:0{SUFFIX_DIGITS}d}", tiles)
    ordered = sorted(tiles)
    tile_list.write_text("\n".join(ordered) + "\n", encoding="utf-8")
    return ordered


def download(name, work_dir):
    url = TILE_SOURCE.format(row=name[:3], name=name)
    try:
        with urllib.request.urlopen(url, timeout=120) as response, gzip.open(response) as unzipped:
            with open(work_dir / f"{name}.hgt", "wb") as target:
                shutil.copyfileobj(unzipped, target)
        return True
    except urllib.error.HTTPError as error:
        if error.code in (403, 404):
            return False
        raise


def current_user():
    return ["--user", f"{os.getuid()}:{os.getgid()}"] if hasattr(os, "getuid") else []


def convert(work_dir, tiles_dir):
    subprocess.run(
        [
            "docker", "run", "--rm", *current_user(),
            "-v", f"{work_dir.resolve()}:/work",
            "-v", f"{tiles_dir.resolve()}:/tiles",
            GDAL_IMAGE, "sh", "-c", CONVERT_SCRIPT,
        ],
        check=True,
    )


def fetch_pending(pending, work_dir, tiles_dir):
    missing = []
    for start in range(0, len(pending), CONVERSION_BATCH):
        batch = pending[start:start + CONVERSION_BATCH]
        missing += [name for name in batch if not download(name, work_dir)]
        convert(work_dir, tiles_dir)
        print(f"  {min(start + CONVERSION_BATCH, len(pending))}/{len(pending)} cuadriculas procesadas", flush=True)
    return missing


def report(tiles, missing, tiles_dir):
    converted = list(tiles_dir.glob("*.tif"))
    size_gb = sum(path.stat().st_size for path in converted) / 1024 ** 3
    print(f"Cuadriculas necesarias: {len(tiles)}")
    print(f"Convertidas en {tiles_dir}: {len(converted)} ({size_gb:.1f} GB)")
    if missing:
        print(f"Sin dato en Mapzen (mar abierto o fuera de cobertura): {len(missing)}")


def main():
    arguments = parse_arguments()
    terrain_dir = Path(arguments.terrain_dir)
    tiles_dir = terrain_dir / "mapzen90m"
    work_dir = terrain_dir / "work"
    tiles_dir.mkdir(parents=True, exist_ok=True)
    shutil.rmtree(work_dir, ignore_errors=True)
    work_dir.mkdir(parents=True)

    tiles = load_tile_list(terrain_dir / "tiles.txt", arguments.refresh)
    pending = [name for name in tiles if not (tiles_dir / f"{name}.tif").exists()]
    print(f"{len(tiles)} cuadriculas necesarias, {len(pending)} por descargar.")

    missing = fetch_pending(pending, work_dir, tiles_dir)
    shutil.rmtree(work_dir, ignore_errors=True)
    report(tiles, missing, tiles_dir)


if __name__ == "__main__":
    main()
