"""The shared temperature file behind the cold-weather Winter crates (player 2026-12-22; record
docs/design/winter-chance-1221/HANDOFF.md, reader lib/services/cold_weather.dart).

Every phone downloads the SAME file and looks its own spot up on the phone, so no position is sent.
One file per UTC hour, `YYYYMMDDHH.bin.gz`, from NOAA's GFS forecast (0.25 degrees, public domain;
never imply NOAA endorses it or that the file is NOAA's original).

  weather_file.py <out dir> [--hours 12]     needs `pip install numpy eccodes`

FORMAT (gzip of): 16-byte header, big endian: b'WKT1', uint32 valid hour (hours since 1970 UTC),
uint16 rows, uint16 cols, uint16 cells per degree, uint16 zero; then rows x cols int8. Row 0 is 90 N,
column 0 is 0 E, both step 1/cells degree (south, east). A row holds DIFFERENCES from the cell to its
west (the first cell from 0), in HALF degrees C, clamped to -40..12 C; open sea reads 12 (warm).
Change the format only with a new magic: released phones read this one."""
import argparse, datetime as dt, gzip, os, struct, sys, tempfile
from concurrent.futures import ThreadPoolExecutor

import numpy as np

MAGIC = b'WKT1'
LO, HI = -40, 12          # deg C kept; the rule only asks "40 F or colder"
SOUTH = 60                # the file stops at 60 S
BASE = 'https://noaa-gfs-bdp-pds.s3.amazonaws.com'


def pack(celsius, land, valid_hour, per_degree):
    """The file for one hour. [celsius] and [land]: 2-D, row 0 = 90 N, col 0 = 0 E."""
    near = np.asarray(land, bool)
    for _ in range(2):    # land and two cells of coast
        grown = near | np.roll(near, 1, 1) | np.roll(near, -1, 1)
        grown[1:] |= near[:-1]
        grown[:-1] |= near[1:]
        near = grown
    q = np.clip(np.round(np.asarray(celsius) * 2), LO * 2, HI * 2).astype(np.int16)
    q = np.where(near, q, HI * 2)
    d = np.diff(q, axis=1, prepend=0).astype(np.int8)
    head = struct.pack('>4sIHHHH', MAGIC, valid_hour, q.shape[0], q.shape[1], per_degree, 0)
    return gzip.compress(head + d.tobytes(), 9, mtime=0)


def unpack(blob):
    raw = gzip.decompress(blob)
    magic, hour, rows, cols, per, _ = struct.unpack('>4sIHHHH', raw[:16])
    assert magic == MAGIC and len(raw) == 16 + rows * cols
    return hour, per, np.cumsum(np.frombuffer(raw, np.int8, offset=16).reshape(rows, cols), axis=1) / 2


def byte_range(idx, field):
    """(first, last) bytes of [field] in a GRIB index, last None at the end of the file."""
    lines = idx.strip().splitlines()
    for i, line in enumerate(lines):
        if field in line:
            return int(line.split(':')[1]), int(lines[i + 1].split(':')[1]) - 1 if i + 1 < len(lines) else None
    raise ValueError(f'no {field}')


def _get(url, rng=None):
    import urllib.request
    r = urllib.request.Request(url, headers={'Range': f'bytes={rng[0]}-{"" if rng[1] is None else rng[1]}'} if rng else {})
    with urllib.request.urlopen(r, timeout=30) as f:
        return f.read()


def _url(run, step):
    return f'{BASE}/gfs.{run:%Y%m%d}/{run:%H}/atmos/gfs.t{run:%H}z.pgrb2.0p25.f{step:03d}'


def _field(run, step, name):
    import eccodes
    u = _url(run, step)
    g = eccodes.codes_new_from_message(_get(u, byte_range(_get(u + '.idx').decode(), name)))
    try:
        k = lambda n: eccodes.codes_get(g, n)
        first = (k('Nj'), k('Ni'), k('latitudeOfFirstGridPointInDegrees'), k('longitudeOfFirstGridPointInDegrees'), k('jScansPositively'))
        valid = dt.datetime.strptime(f"{k('validityDate')}{k('validityTime'):04d}", '%Y%m%d%H%M')
        if first != (721, 1440, 90.0, 0.0, 0) or valid != (run + dt.timedelta(hours=step)).replace(tzinfo=None):
            raise ValueError(f'unexpected grid {first} {valid}')
        return eccodes.codes_get_values(g).reshape(721, 1440)
    finally:
        eccodes.codes_release(g)


def main():
    import urllib.error
    ap = argparse.ArgumentParser()
    ap.add_argument('out')
    ap.add_argument('--hours', type=int, default=12)
    a = ap.parse_args()
    now = dt.datetime.now(dt.timezone.utc).replace(minute=0, second=0, microsecond=0)
    hours = [now + dt.timedelta(hours=i) for i in range(-1, a.hours + 1)]
    run = now.replace(hour=now.hour // 6 * 6)
    for _ in range(5):    # the newest run whose LAST hour is up
        try:
            _get(_url(run, int((hours[-1] - run).total_seconds() // 3600)) + '.idx')
            break
        except urllib.error.HTTPError:
            run -= dt.timedelta(hours=6)
    else:
        sys.exit('no usable forecast run')
    hours = [h for h in hours if h >= run]
    land = _field(run, 0, ':LAND:surface:') > .01

    def one(h):
        t = _field(run, int((h - run).total_seconds() // 3600), ':TMP:2 m above ground:') - 273.15
        if not (-95 < t.min() < 0 and 20 < t.max() < 65):
            raise ValueError(f'temperatures out of range {t.min()} {t.max()}')
        return h, pack(t[:(90 + SOUTH) * 4 + 1], land[:(90 + SOUTH) * 4 + 1], int(h.timestamp() // 3600), 4)

    with ThreadPoolExecutor(4) as x:
        files = list(x.map(one, hours))   # all or nothing: a failed hour fails the job, the old files stay
    os.makedirs(a.out, exist_ok=True)
    for h, b in files:
        with open(os.path.join(a.out, f'{h:%Y%m%d%H}.bin.gz'), 'wb') as f:
            f.write(b)
    print(f'run {run:%Y-%m-%d %HZ}: {len(files)} hours, {sum(len(b) for _, b in files) // len(files)} bytes each')


if __name__ == '__main__':
    main()
