"""Dated calibration parameters, read from calibration/calibration_parameters.toml.

Calibrations (imaging magnification, pixel size, OD corrections, ...) change
over the experiment's lifetime because the apparatus changes, so old data must
keep being analysed with the values that applied when it was taken.  Every
lookup therefore names a time::

    from lics_labscript_devices.calibration import get_calibration

    cal = get_calibration('pco_panda', at='2026-12-11')
    cal.magnification          # 1.4972
    cal.provenance('magnification')

There is deliberately no "latest" default.  Analysis that runs on a shot as it
is taken (BLACS live_image_analysis, the lyse routines) passes the shot's own
time, ``shot_time(h5_file)``; a notebook re-analysing raw data passes the date
it means, so rerunning that notebook next year gives the same numbers.

See the header of the TOML file for how to add a calibration.  The file is
re-read whenever it changes on disk, so a long-running BLACS worker picks up a
new entry on its next shot without a restart.

This lives in lics_labscript_devices rather than analysislib for the same
reason as PCOCamera/absorption_analysis.py: the BLACS worker needs it too.
"""

import datetime as _dt
import os
import tomllib
from collections.abc import Mapping

CALIBRATION_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                'calibration', 'calibration_parameters.toml')

# Keys of a [[device]] block that describe the block rather than set a parameter.
_META_KEYS = ('valid_from', 'source')

_cache = {}   # path -> (mtime_ns, parsed file)


def parse_time(at):
    """Turn an `at=` argument into a naive local datetime.

    Accepts a datetime, a date, or a string: an ISO date ('2026-12-11'), an ISO
    datetime ('2026-12-11T14:30'), or a lyse 'run time' ('20261211T143000').
    A bare date means the END of that day, i.e. "the values in force for that
    day's data", so a calibration added partway through the day applies.
    """
    if isinstance(at, bytes):
        at = at.decode()
    if isinstance(at, str):
        s = at.strip()
        for fmt in ('%Y%m%dT%H%M%S.%f', '%Y%m%dT%H%M%S'):   # lyse 'run time'
            try:
                at = _dt.datetime.strptime(s, fmt)
                break
            except ValueError:
                pass
        else:
            try:
                at = _dt.date.fromisoformat(s) if len(s) == 10 else _dt.datetime.fromisoformat(s)
            except ValueError:
                raise ValueError(f'Cannot read {at!r} as a time; use e.g. '
                                 f"'2026-12-11' or '2026-12-11T14:30'") from None
    if isinstance(at, _dt.datetime):
        if at.tzinfo is not None:
            at = at.astimezone().replace(tzinfo=None)
        return at
    if isinstance(at, _dt.date):
        return _dt.datetime.combine(at, _dt.time.max)
    raise TypeError(f'at= must be a date, datetime or string, not {type(at).__name__}'
                    + (' (every calibration lookup must say which date it means)'
                       if at is None else ''))


def _valid_from(value, device, path):
    if isinstance(value, _dt.datetime):
        return value.astimezone().replace(tzinfo=None) if value.tzinfo else value
    if isinstance(value, _dt.date):
        return _dt.datetime.combine(value, _dt.time.min)
    raise ValueError(f'{path}: a [[{device}]] block has valid_from = {value!r}; '
                     f'it must be a TOML date or datetime (unquoted, e.g. 2026-09-28)')


def _load(path):
    """Parse and check the file, re-reading only when it has changed."""
    mtime = os.stat(path).st_mtime_ns
    cached = _cache.get(path)
    if cached is not None and cached[0] == mtime:
        return cached[1]
    with open(path, 'rb') as f:
        raw = tomllib.load(f)
    devices = {}
    for device, blocks in raw.items():
        if not isinstance(blocks, list):
            raise ValueError(f'{path}: {device!r} must be written as [[{device}]] blocks')
        entries = []
        for block in blocks:
            if 'valid_from' not in block or 'source' not in block:
                raise ValueError(f'{path}: every [[{device}]] block needs valid_from and '
                                 f'source; this one has {sorted(block)}')
            params = {k: v for k, v in block.items() if k not in _META_KEYS}
            entries.append((_valid_from(block['valid_from'], device, path),
                            block['source'], params))
        entries.sort(key=lambda e: e[0])
        for a, b in zip(entries, entries[1:]):
            if a[0] == b[0]:
                raise ValueError(f'{path}: two [[{device}]] blocks share '
                                 f'valid_from = {a[0]}; merge them')
        devices[device] = entries
    _cache[path] = (mtime, devices)
    return devices


class Calibration(Mapping):
    """The calibration values in force for one device at one time.

    A read-only mapping, with attribute access for convenience
    (``cal.magnification`` is ``cal['magnification']``).
    """

    def __init__(self, device, at, values, provenance):
        self.device = device
        self.at = at
        self._values = values
        self._provenance = provenance

    def __getitem__(self, name):
        try:
            return self._values[name]
        except KeyError:
            raise KeyError(f'{self.device} has no calibration {name!r} at {self.at}; '
                           f'it has {sorted(self._values)}') from None

    def __getattr__(self, name):
        if name.startswith('_'):
            raise AttributeError(name)
        try:
            return self[name]
        except KeyError as e:
            raise AttributeError(e.args[0]) from None

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    def provenance(self, name):
        """(valid_from, source) of the block that set `name`."""
        self[name]
        return self._provenance[name]

    def as_results(self, *names):
        """{'cal_<name>': value} for saving alongside a routine's results.

        Name only the values the routine actually used, so the shot file
        records how it was analysed.
        """
        return {f'cal_{n}': self[n] for n in (names or self._values)}

    def __repr__(self):
        lines = [f'<Calibration {self.device} at {self.at:%Y-%m-%d %H:%M}>']
        for name, value in self._values.items():
            valid_from, _ = self._provenance[name]
            lines.append(f'  {name} = {value!r}  (since {valid_from:%Y-%m-%d %H:%M})')
        return '\n'.join(lines)


def get_calibration(device, *, at, path=CALIBRATION_FILE):
    """The calibration values for `device` in force at time `at`.

    `at` is required: see parse_time for what it accepts, and use
    shot_time(h5_file) for "when this shot was taken".
    """
    when = parse_time(at)
    devices = _load(path)
    if device not in devices:
        raise KeyError(f'No calibrations for {device!r} in {path}; '
                       f'devices present: {sorted(devices)}')
    values, provenance = {}, {}
    for valid_from, source, params in devices[device]:
        if valid_from > when:
            break
        for name, value in params.items():
            values[name] = tuple(value) if isinstance(value, list) else value
            provenance[name] = (valid_from, source)
    if not values:
        first = devices[device][0][0]
        raise ValueError(f'No {device} calibration is valid at {when}; '
                         f'the earliest block starts {first}')
    return Calibration(device, when, values, provenance)


def shot_time(h5_file):
    """When a shot ran: its 'run time' attribute as a naive local datetime.

    `h5_file` is an open h5py File or a path to one.
    """
    if isinstance(h5_file, (str, os.PathLike)):
        import h5py
        with h5py.File(h5_file, 'r') as f:
            return shot_time(f)
    run_time = h5_file.attrs.get('run time')
    if run_time is None:
        raise KeyError(f"{h5_file.filename} has no 'run time' attribute (shot not run yet?)")
    return parse_time(run_time)
