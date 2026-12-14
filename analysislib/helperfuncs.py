import os
import glob
import time
import numpy as np
import matplotlib.pyplot as plt
from IPython.display import clear_output, display, HTML
from scipy.optimize import curve_fit
from scipy.special import erf
from lyse.dataframe_utilities import get_dataframe_from_shots, get_series_from_shot

# After the lyse import: labscript_utils.h5_lock monkeypatches h5py and refuses
# to load if h5py got there first, and importing lyse pulls it in.  Same
# ordering constraint as analysislib.imaging.process.
import h5py


# ── DataFrame helpers (shared with multishot_scan_plotter) ────────────────────

# Analysis routines searched, in order, when a bare result name is not a global
# and is produced by more than one routine. 'live_image_analysis' is the log
# BLACS writes during the shot; 'absorption_image_analysis' is the lyse routine.
ROUTINE_PRIORITY = ('live_image_analysis', 'absorption_image_analysis')


def _key_parts(col):
    """A column key with lyse's trailing '' padding removed.

    lyse pads every column key to the deepest nesting level in the file, so once
    image attributes like ('pco_panda', 'absorption1', 'atoms', 'CLASS') are
    present, the global TOF_Time becomes ('TOF_Time', '', '', '') and the result
    N becomes ('live_image_analysis', 'N', '', '').  Both are compared here as
    ('TOF_Time',) and ('live_image_analysis', 'N').
    """
    if not isinstance(col, tuple):
        return (col,)
    parts = list(col)
    while len(parts) > 1 and parts[-1] == '':
        parts.pop()
    return tuple(parts)


def resolve_column_key(df, key, routines=ROUTINE_PRIORITY):
    """Return the actual DataFrame column key that `key` refers to.

    Lookup order for a bare string: an exact column, the global (key, ''), then
    the result named `key` in any routine. If several routines produced it, the
    first routine listed in `routines` wins, so 'N_x' resolves without having to
    spell out ('live_image_analysis', 'N_x').
    """
    if key in df.columns:
        return key
    if isinstance(key, str):
        if (key, '') in df.columns:
            return (key, '')
        matches = [c for c in df.columns if _key_parts(c)[-1] == key]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            for routine in routines:
                for c in matches:
                    if isinstance(c, tuple) and c[0] == routine:
                        return c
            raise KeyError(f"Ambiguous key {key!r} — matches {matches}. Use a tuple.")
    raise KeyError(f"Column {key!r} not found in DataFrame.")


def get_column(df, key):
    """Return a Series from df by string name or (routine, result) tuple.

    Globals are stored as (name, '') in the lyse DataFrame; results are stored
    as (routine, name). See resolve_column_key for the lookup order.
    """
    return df[resolve_column_key(df, key)]


def col_label(key):
    return _key_parts(key)[-1]


def _column_with_errors(df, rkey):
    """Return (values, per-shot uncertainties or None) for a result column.

    The uncertainty column follows the lyse convention: result 'sigma_x (um)'
    of routine R is paired with (R, 'u_sigma_x (um)').
    """
    # resolve first so the uncertainty is read from the same routine as the value
    rkey = resolve_column_key(df, rkey)
    y = df[rkey].astype(float)
    parts = _key_parts(rkey)
    u_key = parts[:-1] + ('u_' + parts[-1],) if len(parts) > 1 else 'u_' + parts[0]
    try:
        return y, get_column(df, u_key).astype(float)
    except (KeyError, TypeError):
        return y, None


def _aggregate_repeats(xv, yv, yev=None):
    """Average repeated x points, returning (unique_x, y_mean, y_err).

    y_err is the standard error over repeats if any x value was repeated,
    otherwise the mean of the per-shot uncertainties, otherwise None.
    """
    unique_x, inv = np.unique(xv, return_inverse=True)
    counts = np.bincount(inv)
    y_mean = np.array([yv[inv == i].mean() for i in range(len(unique_x))])
    if (counts > 1).any():
        y_err = np.array([
            yv[inv == i].std(ddof=1) / np.sqrt(counts[i]) if counts[i] > 1 else np.nan
            for i in range(len(unique_x))
        ])
    elif yev is not None:
        y_err = np.array([yev[inv == i].mean() for i in range(len(unique_x))])
    else:
        y_err = None
    return unique_x, y_mean, y_err


def find_scanned_globals(df):
    """Return column keys for numeric globals that vary across shots."""
    meta = {'filepath', 'sequence_index', 'run number', 'run repeat', 'sequence', 'run'}
    scanned = []
    for col in df.columns:
        if not (isinstance(col, tuple) and len(_key_parts(col)) == 1):
            continue
        if col[0] in meta:
            continue
        try:
            vals = df[col].dropna()
            if np.issubdtype(vals.dtype, np.number) and vals.nunique() >= 2:
                scanned.append(col)
        except Exception:
            pass
    return scanned


_M_CS = 132.905 * 1.66054e-27   # kg
_K_B  = 1.38065e-23              # J/K

_FIT_TYPES = ('mean', 'linear', 'quadratic', 'cubic', 'poly4', 'poly5', 'gaussian',
              'skew_gaussian', 'exponential', 'quadrature', 'ballistic')

# Fit types whose subplot is drawn in squared axes rather than raw ones.
_QUADRATURE_FITS = ('quadrature',)


def _square_label(label):
    """'sigma_x (um)' -> 'sigma_x² (um²)';  'TOF_Time' -> 'TOF_Time²'."""
    if label.endswith(')') and '(' in label:
        name, unit = label.rsplit('(', 1)
        return f'{name.strip()}² ({unit[:-1]}²)'
    return f'{label}²'


def _square_data(x, y, yerr=None):
    """Map (t, σ, δσ) into quadrature space (t², σ², δσ²)."""
    x2 = np.asarray(x, dtype=float)**2
    y2 = np.asarray(y, dtype=float)**2
    if yerr is None:
        return x2, y2, None
    return x2, y2, 2 * np.abs(y) * np.asarray(yerr, dtype=float)


_RESULT_KEYS_FORMAT = """\
result_keys entries are (result_key, fit) pairs, e.g.
    (('live_image_analysis', 'sigma_x (um)'), None)                      # no fit
    (('live_image_analysis', 'sigma_x (um)'), 'ballistic')               # fit vs every scan key
    (('live_image_analysis', 'sigma_x (um)'), ('TOF_Time', 'ballistic')) # fit vs TOF_Time only
    (('live_image_analysis', 'sigma_x (um)'), {'TOF_Time': 'ballistic',
                                               'Cs_MOT_Load_Time': 'linear'})
A bare string result key such as 'N' means no fit."""


def _check_fit_type(fit_type, entry):
    if fit_type is not None and fit_type not in _FIT_TYPES:
        raise ValueError(f'Unknown fit type {fit_type!r} in result_keys entry {entry!r}. '
                         f'Choose from: {_FIT_TYPES}')
    return fit_type


def _parse_result_keys(result_keys):
    """Normalise result_keys into a list of (rkey, fit_spec) pairs.

    fit_spec is either a fit-type string / None applied to every scan key, or a
    dict {scan_key: fit_type} restricting fits to the scan keys it names.
    See _RESULT_KEYS_FORMAT for the accepted entry forms.
    """
    if isinstance(result_keys, (str, tuple)):
        result_keys = [result_keys]    # a single entry rather than a list of them
    parsed = []
    for entry in result_keys:
        if isinstance(entry, str):
            parsed.append((entry, None))
            continue
        if not (isinstance(entry, (tuple, list)) and len(entry) == 2):
            raise TypeError(f'Bad result_keys entry {entry!r}.\n{_RESULT_KEYS_FORMAT}')
        rkey, spec = entry
        if spec is None or isinstance(spec, str):
            if isinstance(spec, str) and spec not in _FIT_TYPES:
                if not isinstance(rkey, str):
                    _check_fit_type(spec, entry)       # a typo'd fit type
                # otherwise most likely a bare (routine, result) key with no fit
                raise ValueError(
                    f'Bad result_keys entry {entry!r}: {spec!r} is not a fit type. '
                    f'If {entry!r} is the result key itself, write ({entry!r}, None).\n'
                    f'{_RESULT_KEYS_FORMAT}')
            parsed.append((rkey, spec))
        elif isinstance(spec, dict):
            parsed.append((rkey, {s: _check_fit_type(f, entry) for s, f in spec.items()}))
        elif isinstance(spec, (tuple, list)) and len(spec) == 2 and \
                (spec[1] is None or isinstance(spec[1], str)):
            parsed.append((rkey, {spec[0]: _check_fit_type(spec[1], entry)}))
        elif isinstance(spec, list):
            # several (scan_key, fit) pairs for the same result
            try:
                spec = dict(spec)
            except (TypeError, ValueError):
                raise TypeError(f'Bad fit spec in result_keys entry {entry!r}.\n'
                                f'{_RESULT_KEYS_FORMAT}') from None
            parsed.append((rkey, {s: _check_fit_type(f, entry) for s, f in spec.items()}))
        else:
            raise TypeError(f'Bad fit spec in result_keys entry {entry!r}.\n'
                            f'{_RESULT_KEYS_FORMAT}')
    return parsed


def _fit_for(spec, skey):
    """Fit type for the (result, skey) subplot given that result's fit spec.

    Scan keys in a spec dict match the plotted scan key by exact key or by short
    label, so 'TOF_Time' matches the auto-detected global ('TOF_Time', '').
    """
    if not isinstance(spec, dict):
        return spec
    for s, fit_type in spec.items():
        if s == skey or col_label(s) == col_label(skey):
            return fit_type
    return None


def _check_spec_scan_keys(parsed, scan_keys):
    """Raise if a fit spec names a scan key that is not being plotted."""
    labels = {col_label(s) for s in scan_keys}
    for rkey, spec in parsed:
        if isinstance(spec, dict):
            for s in spec:
                if s not in scan_keys and col_label(s) not in labels:
                    raise ValueError(
                        f'Fit for {col_label(rkey)!r} names scan key {s!r}, which is not '
                        f'among the plotted scan keys {[col_label(k) for k in scan_keys]}. '
                        f'Pass it in scan_keys.')


def _do_fit(fit_type, x, y, yerr=None):
    """Fit y(x) and return (x_fine, y_fit, label, marker, coeffs).

    marker is (x, y) for the fit centre (gaussian/quadratic), else None.
    coeffs is a dict of named fit parameters for downstream calculation.
    Raises on failure.
    """
    x = np.asarray(x, dtype=float)
    y = np.asarray(y, dtype=float)
    sigma = np.asarray(yerr, dtype=float) if yerr is not None else None
    if sigma is not None and not np.all(np.isfinite(sigma) & (sigma > 0)):
        sigma = None
    x_fine = np.linspace(x.min(), x.max(), 300)

    if fit_type == 'mean':
        weights = 1 / sigma**2 if sigma is not None else None
        val = np.average(y, weights=weights)
        return (x_fine, np.full_like(x_fine, val), f'mean = {val:.4g}',
                None, {'type': 'mean', 'mean': val})

    if fit_type == 'linear':
        if len(x) < 2:
            raise ValueError('need ≥2 points for linear fit')
        w = np.sqrt(1 / sigma**2) if sigma is not None else None
        a, b = np.polyfit(x, y, 1, w=w)
        sign = '+' if b >= 0 else '-'
        return (x_fine, a * x_fine + b, f'{a:.3g}x {sign} {abs(b):.3g}',
                None, {'type': 'linear', 'slope': a, 'intercept': b})

    if fit_type == 'quadratic':
        if len(x) < 3:
            raise ValueError('need ≥3 points for quadratic fit')
        w = np.sqrt(1 / sigma**2) if sigma is not None else None
        a, b, c = np.polyfit(x, y, 2, w=w)
        x_vertex = -b / (2 * a)
        y_vertex = c - b**2 / (4 * a)
        sign = '+' if b >= 0 else '-'
        label = f'{a:.3g}x² {sign} {abs(b):.3g}x, vertex={x_vertex:.4g}'
        return (x_fine, np.polyval([a, b, c], x_fine), label,
                (x_vertex, y_vertex),
                {'type': 'quadratic', 'a': a, 'b': b, 'c': c,
                 'vertex_x': x_vertex, 'vertex_y': y_vertex})

    if fit_type == 'gaussian':
        if len(x) < 4:
            raise ValueError('need ≥4 points for gaussian fit')
        def gauss(x, A, x0, sig, B):
            return A * np.exp(-(x - x0)**2 / (2 * sig**2)) + B
        A0 = y.max() - y.min()
        x0_0 = x[np.argmax(y)]
        sig0 = max((x.max() - x.min()) / 4, 1e-10)
        popt, _ = curve_fit(gauss, x, y, p0=[A0, x0_0, sig0, y.min()],
                            sigma=sigma, maxfev=10000,
                            bounds=([-np.inf, x.min(), 0, -np.inf],
                                    [np.inf, x.max(), np.inf, np.inf]))
        A, x0, sig, B = popt
        return (x_fine, gauss(x_fine, *popt), f'μ={x0:.4g}, σ={sig:.4g}',
                (x0, A + B),
                {'type': 'gaussian', 'A': A, 'x0': x0, 'sigma': sig, 'B': B})

    if fit_type == 'exponential':
        if len(x) < 3:
            raise ValueError('need ≥3 points for exponential fit')
        # fit A·exp(−rate·(x−x[0])) + B; rate>0 → decay, rate<0 → growth
        xs = x - x[0]
        def exp_func(xs, A, rate, B):
            return A * np.exp(-rate * xs) + B
        A0 = float(y[0] - y[-1])
        span = float(xs[-1]) if xs[-1] != 0 else 1.0
        p0 = [A0 if A0 != 0 else 1.0, 1.0 / span, float(y[-1])]
        popt, _ = curve_fit(exp_func, xs, y, p0=p0, sigma=sigma, maxfev=10000)
        A, rate, B = popt
        tau = 1.0 / rate if rate != 0 else np.inf
        return (x_fine, exp_func(x_fine - x[0], *popt), f'τ={tau:.4g}',
                None, {'type': 'exponential', 'A': A, 'rate': rate, 'tau': tau, 'B': B})

    if fit_type == 'cubic':
        if len(x) < 4:
            raise ValueError('need ≥4 points for cubic fit')
        w = np.sqrt(1 / sigma**2) if sigma is not None else None
        a, b, c, d = np.polyfit(x, y, 3, w=w)
        # local extrema from derivative 3a·x² + 2b·x + c = 0
        marker = None
        disc = (2 * b)**2 - 4 * (3 * a) * c
        if disc >= 0 and a != 0:
            roots = [(-2 * b + s * np.sqrt(disc)) / (6 * a) for s in (1, -1)]
            # keep roots in data range where 2nd derivative < 0 (local max)
            maxima = [r for r in roots if x.min() <= r <= x.max()
                      and 6 * a * r + 2 * b < 0]
            if maxima:
                xm = max(maxima, key=lambda r: np.polyval([a, b, c, d], r))
                marker = (xm, float(np.polyval([a, b, c, d], xm)))
        return (x_fine, np.polyval([a, b, c, d], x_fine),
                f'cubic, a={a:.3g}',
                marker,
                {'type': 'cubic', 'a': a, 'b': b, 'c': c, 'd': d})

    if fit_type in ('poly4', 'poly5'):
        deg = 4 if fit_type == 'poly4' else 5
        if len(x) < deg + 1:
            raise ValueError(f'need ≥{deg + 1} points for {fit_type} fit')
        w = np.sqrt(1 / sigma**2) if sigma is not None else None
        coeffs_poly = np.polyfit(x, y, deg, w=w)
        y_fine = np.polyval(coeffs_poly, x_fine)
        i_max = int(np.argmax(y_fine))
        marker = (float(x_fine[i_max]), float(y_fine[i_max]))
        coeff_keys = ['a', 'b', 'c', 'd', 'e', 'f'][:deg + 1]
        return (x_fine, y_fine,
                f'{fit_type}, max≈{x_fine[i_max]:.4g}',
                marker,
                {'type': fit_type, **dict(zip(coeff_keys, coeffs_poly))})

    if fit_type == 'skew_gaussian':
        if len(x) < 5:
            raise ValueError('need ≥5 points for skew_gaussian fit')
        def skew_gauss(x, A, x0, sig, alpha, B):
            z = (x - x0) / sig
            return A * np.exp(-z**2 / 2) * (1 + erf(alpha * z / np.sqrt(2))) + B
        A0 = (y.max() - y.min()) / 2
        x0_0 = x[np.argmax(y)]
        sig0 = max((x.max() - x.min()) / 4, 1e-10)
        span = x.max() - x.min()
        popt, _ = curve_fit(skew_gauss, x, y,
                            p0=[A0, x0_0, sig0, 0.0, y.min()],
                            sigma=sigma, maxfev=20000,
                            bounds=([0, x.min() - span, 0, -np.inf, -np.inf],
                                    [np.inf, x.max() + span, np.inf, np.inf, np.inf]))
        A, x0, sig, alpha, B = popt
        delta = alpha / np.sqrt(1 + alpha**2)
        x_mode = x0 + sig * delta * np.sqrt(2 / np.pi)
        y_mode = float(skew_gauss(np.array([x_mode]), *popt)[0])
        marker = (x_mode, y_mode) if x.min() <= x_mode <= x.max() else None
        return (x_fine, skew_gauss(x_fine, *popt),
                f'skew-gauss mode≈{x_mode:.4g}, σ={sig:.4g}, α={alpha:.3g}',
                marker,
                {'type': 'skew_gaussian', 'A': A, 'x0': x0, 'sigma': sig,
                 'alpha': alpha, 'B': B, 'mode': x_mode})

    if fit_type == 'quadrature':
        # x and y arrive already squared — plot_scan draws this fit type in
        # quadrature space.  There the ballistic expansion
        # σ²(t) = σ₀² + v_rms²·t² is a straight line, so the temperature reads
        # off the slope and the initial cloud size off the intercept, and any
        # departure from the model shows up as visible curvature.
        if len(x) < 2:
            raise ValueError('need ≥2 points for quadrature fit')
        w = 1 / sigma if sigma is not None else None
        slope, intercept = np.polyfit(x, y, 1, w=w)
        intercept = max(intercept, 0.0)          # σ₀² must be non-negative
        v_rms  = np.sqrt(max(slope, 0.0))        # μm/s
        sigma0 = np.sqrt(intercept)              # μm
        T = _M_CS / _K_B * (v_rms * 1e-6)**2     # K
        label = f'T={T * 1e6:.3g} μK, σ₀={sigma0:.3g} μm'
        return (x_fine, slope * x_fine + intercept, label, None,
                {'type': 'quadrature', 'slope': slope, 'intercept': intercept,
                 'v_rms': v_rms, 'sigma0': sigma0, 'T': T})

    if fit_type == 'ballistic':
        # σ²(t) = σ₀² + v_rms²·t²  — linear fit in (t², σ²) space
        if len(x) < 2:
            raise ValueError('need ≥2 points for ballistic fit')
        t2 = x**2
        s2 = y**2
        w = None
        if sigma is not None:
            s2_err = 2 * y * sigma   # error propagation: d(y²) = 2y·dy
            if np.all(s2_err > 0):
                w = 1 / s2_err
        slope, intercept = np.polyfit(t2, s2, 1, w=w)
        intercept = max(intercept, 0.0)   # σ₀² must be non-negative
        v_rms  = np.sqrt(max(slope, 0.0))
        sigma0 = np.sqrt(intercept)
        y_fit  = np.sqrt(np.maximum(slope * x_fine**2 + intercept, 0.0))
        label  = f'σ₀={sigma0:.3g} μm, v={v_rms:.3g} μm/s'
        return (x_fine, y_fit, label, None,
                {'type': 'ballistic', 'slope': slope, 'intercept': intercept,
                 'v_rms': v_rms, 'sigma0': sigma0})

    raise ValueError(f'Unknown fit type {fit_type!r}. Choose from: {_FIT_TYPES}')


def plot_scan(df, result_keys, scan_keys=None, title=None, show=True, grid=True):
    """Plot result columns vs scanned globals from a load_scan DataFrame.

    One subplot per (result, scan key) pair::

        fig, fit_results = hf.plot_scan(df, scan_keys=['TOF_Time'], result_keys=[
            (('live_image_analysis', 'sigma_x (um)'), 'ballistic'),
            (('live_image_analysis', 'x0_y (um)'),    ('TOF_Time', 'quadratic')),
            (('live_image_analysis', 'N'),            None),
        ])

    Parameters
    ----------
    df : DataFrame
        As returned by load_scan.
    result_keys : list of (result_key, fit) pairs
        result_key is a column key for the y-axis: a (routine, result) tuple,
        or a bare result name resolved as in resolve_column_key.
        fit is the fit to overlay on that result's subplots:
          None                       no fit
          'ballistic'                this fit against every scan key
          ('TOF_Time', 'ballistic')  this fit against that scan key only
          {'TOF_Time': 'ballistic', 'Cs_MOT_Load_Time': 'linear'}
                                     a different fit per scan key (a list of
                                     (scan_key, fit) pairs works too)
        Fit types: 'mean', 'linear', 'quadratic', 'cubic', 'poly4', 'poly5',
        'gaussian', 'skew_gaussian', 'exponential', 'quadrature', 'ballistic'.
        A 'quadrature' fit draws its subplot with both axes squared, so the
        data, the marked max and the fit coefficients are all in quadrature
        units for that subplot.  A bare string entry such as 'N' means no fit.
    scan_keys : list or None
        Column keys to use as the x-axis. None auto-detects varying globals.
    title : str or None
        Figure suptitle. Defaults to the filename of the first shot.
    show : bool
        Call plt.show() before returning.
    grid : bool
        Draw grid lines on each subplot.

    Returns
    -------
    fig : Figure
    fit_results : dict
        Keyed by (result label, scan label), e.g. ('sigma_x (um)', 'TOF_Time').
        Each value is the fit's coefficient dict plus 'data_max'; subplots
        without a fit hold only 'data_max'.
    """
    parsed = _parse_result_keys(result_keys)
    if title is None:
        try:
            first_path = get_column(df, 'filepath').iloc[0]
            title = os.path.basename(first_path)
        except Exception:
            title = 'Scan results'

    scan_keys = scan_keys if scan_keys else find_scanned_globals(df)
    if not scan_keys:
        raise ValueError('No varying globals found. Pass scan_keys explicitly.')

    _check_spec_scan_keys(parsed, scan_keys)

    pairs = [(rkey, skey) for rkey, _ in parsed for skey in scan_keys]
    fit_types = [_fit_for(spec, skey) for _, spec in parsed for skey in scan_keys]
    fit_results = {}
    n = int(np.ceil(np.sqrt(len(pairs))))

    fig, axes = plt.subplots(n, n, figsize=(5 * n, 4 * n), squeeze=False)
    flat_axes = axes.flat
    fig.suptitle(title, fontsize=13)

    for i, (rkey, skey) in enumerate(pairs):
        ax = flat_axes[i]
        try:
            y, yerr = _column_with_errors(df, rkey)
        except (KeyError, TypeError) as e:
            print(f'Skipping result {rkey!r}: {e}')
            ax.set_visible(False)
            continue
        ylabel = col_label(rkey)

        try:
            x = get_column(df, skey).astype(float)
        except (KeyError, TypeError) as e:
            print(f'Skipping scan key {skey!r}: {e}')
            ax.set_visible(False)
            continue
        xlabel = col_label(skey)

        valid = x.notna() & y.notna()
        unique_x, yv_mean, yv_err = _aggregate_repeats(
            x[valid].values, y[valid].values,
            yerr[valid].values if yerr is not None else None)

        fit_type = fit_types[i]
        if fit_type in _QUADRATURE_FITS:
            unique_x, yv_mean, yv_err = _square_data(unique_x, yv_mean, yv_err)
            xlabel, ylabel = _square_label(xlabel), _square_label(ylabel)
            # squaring spreads the values over many orders of magnitude
            ax.ticklabel_format(axis='both', style='sci', scilimits=(-2, 4))

        i_max = int(np.argmax(yv_mean))
        x_max, y_max = float(unique_x[i_max]), float(yv_mean[i_max])
        data_max = {'x': x_max, 'y': y_max}

        ax.errorbar(unique_x, yv_mean, yerr=yv_err,
                    fmt='o', capsize=4, linewidth=1.5, label='data')
        ax.plot(x_max, y_max, '*', color='gold', markersize=12, zorder=6,
                markeredgecolor='k', markeredgewidth=0.5, label=f'max: ({x_max:.4g}, {y_max:.4g})')
        ax.set_xlabel(xlabel)
        ax.set_ylabel(ylabel)

        result_key = (col_label(rkey), col_label(skey))
        if fit_type is not None and len(unique_x) >= 2:
            try:
                xf, yf, flabel, marker, coeffs = _do_fit(fit_type, unique_x, yv_mean, yv_err)
                ax.plot(xf, yf, 'r-', linewidth=1.5, label=flabel)
                if marker is not None and unique_x.min() <= marker[0] <= unique_x.max():
                    ax.axvline(marker[0], color='r', linestyle='--', linewidth=0.8, alpha=0.5)
                    ax.plot(marker[0], marker[1], 'rv', markersize=9, zorder=5)
                coeffs['data_max'] = data_max
                fit_results[result_key] = coeffs
            except Exception as e:
                ax.text(0.05, 0.95, f'fit failed: {e}', transform=ax.transAxes,
                        fontsize=7, va='top', color='red')
                fit_results[result_key] = {'data_max': data_max}
        else:
            fit_results[result_key] = {'data_max': data_max}
        if grid:
            ax.grid(True, alpha=0.3)
        ax.legend(fontsize=8)

    for ax in list(flat_axes)[len(pairs):]:
        ax.set_visible(False)

    plt.tight_layout()
    if show:
        plt.show()
    return fig, fit_results


def live_plot_scan(year, month, day, sequence, number, result_keys,
                   n_shots=None, scan_keys=None, poll_interval=2.0, grid=True):
    """Poll a sequence folder and replot as shots arrive, until n_shots are done.

    result_keys, scan_keys and grid are as in plot_scan::

        fig, fit_results = hf.live_plot_scan(2026, 12, 11, 'cs_molasses_healthcheck', 1,
            scan_keys=['TOF_Time'],
            result_keys=[(('live_image_analysis', 'sigma_x (um)'), 'ballistic'),
                         (('live_image_analysis', 'x0_y (um)'),    'quadratic')])

    n_shots is read automatically from the n_runs attribute of the first h5 file
    if not provided. Retries silently when result columns are missing (lyse not
    yet finished). Interrupt with Ctrl-C to stop early; the last plot drawn is
    still returned.

    Returns
    -------
    fig, fit_results
        As from plot_scan, for the last plot drawn. (None, {}) if interrupted
        before any shot had results.
    """
    # validate up front: inside the polling loop a bad spec would just be
    # printed and retried forever
    parsed = _parse_result_keys(result_keys)
    if scan_keys:
        _check_spec_scan_keys(parsed, scan_keys)
    rkeys = [rkey for rkey, _ in parsed]

    folder = _sequence_folder(year, month, day, sequence, number)
    print(f'Watching {folder}')

    fig, fit_results = None, {}
    tick = 0
    try:
        while True:
            tick += 1
            h5_files = sorted(glob.glob(os.path.join(folder, '*.h5')))
            n_found = len(h5_files)

            if not h5_files:
                clear_output(wait=True)
                print(f'[{tick}] Waiting for first shot in {folder}')
                time.sleep(poll_interval)
                continue

            try:
                df = get_dataframe_from_shots(h5_files)

                if n_shots is None:
                    try:
                        n_shots = int(get_column(df, 'n_runs').dropna().iloc[0])
                    except (KeyError, IndexError):
                        clear_output(wait=True)
                        print(f'[{tick}] {n_found} file(s) — waiting for n_runs attribute')
                        time.sleep(poll_interval)
                        continue

                # Count rows where every result key is non-NaN
                complete = np.ones(len(df), dtype=bool)
                for rkey in rkeys:
                    try:
                        complete &= get_column(df, rkey).notna().values
                    except KeyError:
                        complete[:] = False
                n_complete = int(complete.sum())

                if n_complete == 0:
                    clear_output(wait=True)
                    print(f'[{tick}] {n_found} file(s) — waiting for lyse results '
                          f'(0/{n_shots} complete)')
                    time.sleep(poll_interval)
                    continue

                plt.close('all')
                fig, fit_results = plot_scan(df[complete], parsed, scan_keys=scan_keys,
                                             show=False, grid=grid)
                fig.canvas.draw()
                pct = n_complete / n_shots * 100
                bar = (f'<div style="margin:4px 0 8px">'
                       f'<div style="background:#ddd;border-radius:4px;height:22px">'
                       f'<div style="background:#4caf50;width:{pct:.0f}%;height:22px;'
                       f'border-radius:4px;line-height:22px;color:#fff;text-align:center;'
                       f'font-size:13px">{n_complete}/{n_shots}</div></div></div>')
                clear_output(wait=True)
                display(HTML(bar))
                display(fig)
                plt.close(fig)
                print(f'[{tick}] {n_complete}/{n_shots} complete  ({n_found} files found)')

                if n_complete >= n_shots:
                    print(f'Done — all {n_shots} shots processed.')
                    return fig, fit_results

            except Exception as e:
                clear_output(wait=True)
                print(f'[{tick}] {n_found} file(s) — {type(e).__name__}: {e}')

            time.sleep(poll_interval)
    except KeyboardInterrupt:
        print('Interrupted — returning the last plot drawn.')
        return fig, fit_results


def tof_temperature(fit_results, sigma_key, tof_key='TOF_Time'):
    """Compute temperature from a TOF sigma fit.

    Supports three fit types:
      'linear'    : T = m/k_B * slope²  (assumes point source; underestimates T
                    when initial cloud size is significant)
      'quadrature': T = m/k_B * v_rms², from the slope of σ² against t²
                    (physically correct; accounts for finite initial size)
      'ballistic' : the same model fitted in σ-vs-t axes; kept working for
                    older notebooks, 'quadrature' is preferred

    Parameters
    ----------
    fit_results : dict
        As returned by plot_scan (second element of the tuple).
    sigma_key : str
        Short result name used as the fit_results key, e.g. 'sigma_x (um)'.
    tof_key : str
        Short scan key name, default 'TOF_Time'.

    Returns
    -------
    T : float
        Temperature in Kelvin.
    """
    coeffs = fit_results[(sigma_key, tof_key)]
    if coeffs['type'] == 'linear':
        v_rms_m = coeffs['slope'] * 1e-6           # slope in um/s → m/s
    elif coeffs['type'] in ('quadrature', 'ballistic'):
        v_rms_m = coeffs['v_rms'] * 1e-6           # v_rms in um/s → m/s
    else:
        raise ValueError(f'Expected a linear, quadrature or ballistic fit for '
                         f'{sigma_key!r}, got {coeffs["type"]!r}')
    return _M_CS / _K_B * v_rms_m**2


def tof_gravity(fit_results, pos_key, tof_key='TOF_Time'):
    """Compute gravitational acceleration from a quadratic TOF position fit.

    y(t) = a·t² + b·t + c  →  g = −2a  (converted from um/s² to m/s²)

    Parameters
    ----------
    fit_results : dict
        As returned by plot_scan (second element of the tuple).
    pos_key : str
        Short result name used as the fit_results key, e.g. 'x0_y (um)'.
    tof_key : str
        Short scan key name, default 'TOF_Time'.

    Returns
    -------
    g : float
        Gravitational acceleration in m/s².  Positive value = downward fall.
    """
    coeffs = fit_results[(pos_key, tof_key)]
    if coeffs['type'] != 'quadratic':
        raise ValueError(f'Expected a quadratic fit for {pos_key!r}, got {coeffs["type"]!r}')
    a_um_per_s2 = coeffs['a']          # um/s²
    return -2 * a_um_per_s2 * 1e-6    # m/s²


_G_TRUE = 9.8027  # m/s², local gravitational acceleration in Chicago


def calibrate_from_gravity(fit_results, pos_key, *, at, g_true=_G_TRUE,
                           tof_key='TOF_Time', device='pco_panda'):
    """Calibrate imaging magnification using the known value of g.

    A wrong magnification scales all measured lengths by a constant factor k,
    so measured g = true g * k.  Inverting this gives the true magnification
    and a correction factor for all length and temperature measurements.

    Parameters
    ----------
    fit_results : dict
        As returned by plot_scan / live_plot_scan.
    pos_key : str
        Fit key for the falling-atom position (must be a quadratic fit),
        e.g. 'x0_y (um)'.
    at : str, date or datetime
        When the TOF data was taken.  The magnification and pixel size the
        data was analysed with are looked up for this time in
        calibration/calibration_parameters.toml.  (The shots themselves record
        them too, as the cal_magnification result.)
    g_true : float
        True gravitational acceleration in m/s² (default: Chicago).
    tof_key : str
        Scan key name for TOF time (default 'TOF_Time').
    device : str
        Calibration section to read (default 'pco_panda').

    Returns
    -------
    dict with keys:
        'magnification'  : calibrated magnification
        'conv'           : calibrated μm/pixel conversion factor
        'g_measured'     : raw measured g before calibration (m/s²)
        'magnification_used' : the magnification the data was analysed with
        'length_scale'   : multiply any measured length by this to get true length
        'temp_scale'     : multiply any measured temperature by this to get true T
        'toml'           : a [[device]] block to append to the calibration file,
                           once you have checked the result (fill in `source`)
    """
    from lics_labscript_devices.calibration import get_calibration, parse_time
    cal = get_calibration(device, at=at)
    g_meas = abs(tof_gravity(fit_results, pos_key, tof_key))
    # measured length = true length * (M_true / M_used)
    # g_meas = g_true * (M_true / M_used)  →  M_true = M_used * g_meas / g_true
    mag_calibrated = cal.magnification * g_meas / g_true
    conv_calibrated = cal.pixel_size_um / mag_calibrated   # μm/pixel
    length_scale = g_true / g_meas                         # true = measured * length_scale
    day = parse_time(at).date()
    toml = (f'[[{device}]]\n'
            f'valid_from    = {day.isoformat()}\n'
            f'magnification = {mag_calibrated:.5g}\n'
            f'source        = """TOF gravity fit <sequence, run>: measured '
            f'g = {g_meas:.4g} m/s^2 with magnification {cal.magnification:.5g}, '
            f'against g = {g_true} m/s^2."""\n')
    return {
        'magnification': mag_calibrated,
        'conv': conv_calibrated,
        'g_measured': g_meas,
        'magnification_used': cal.magnification,
        'length_scale': length_scale,
        'temp_scale': length_scale**2,
        'toml': toml,
    }


def _portal():
    """The imaging portal module, imported on first use.

    Deferred because it pulls in h5py and the whole processing stack, which
    the scan-plotting half of this module has no use for.  The absolute import
    is the fallback for running this file as a script, where the relative one
    has no parent package.
    """
    try:
        from .imaging import portal
    except ImportError:                                   # pragma: no cover
        from analysislib.imaging import portal
    return portal


def _sequence_folder(year, month, day, sequence, number, storage=None):
    """Return the path to a sequence folder using experiment_shot_storage from labconfig.

    ``storage`` reads a shot tree other than this machine's — an archive, or a
    copy of another rig's run.  Normally left alone: labconfig is where each
    machine's paths belong.  Shared with the imaging portal, so both halves of
    analysislib resolve a sequence folder the same way.
    """
    return os.path.join(_portal().shot_storage(storage), sequence,
                        f'{year:04d}', f'{month:02d}', f'{day:02d}', f'{number:04d}')


# ── defringed absorption imaging ──────────────────────────────────────────
# Thin re-exports of analysislib.imaging.portal, so a daily notebook that has
# already done `import analysislib.helperfuncs as hf` can reach the imaging
# pipeline without a second import.  The imaging package is imported lazily:
# it pulls in h5py and the whole processing stack, which the scan-plotting
# half of this module has no use for.

def view_shot(year, month, day, sequence, number, shot=0, **kwargs):
    """Load, defringe, fit and plot one shot.  See imaging.portal.view_shot.

    Addressed like :func:`live_plot_scan`, plus a shot index within the run,
    and a required ``at=`` naming the calibration (magnification, pixel size,
    OD corrections) to use -- normally the date the data was taken::

        view = hf.view_shot(2026, 8, 21, 'cs_molasses_healthcheck', 57, shot=12, at='2026-08-21')

    The two defringe knobs, and the diagnostics that set them::

        view = hf.view_shot(2026, 8, 21, 'cs_molasses_healthcheck', 57, shot=12, at='2026-08-21',
                            n_reference=8,    # how far back to look
                            pca_number=6,     # components kept
                            debug=True)       # plot the components and scans
    """
    return _portal().view_shot(year, month, day, sequence, number,
                              shot=shot, **kwargs)


def view_scan(year, month, day, sequence, number, shots=None, **kwargs):
    """Run the defringed analysis over a whole run, as a DataFrame.

    See ``imaging.portal.view_scan``.  The offline equivalent of letting lyse
    chew through the folder with ``df_image_analysis.py``.  Requires ``at=``,
    as in :func:`view_shot`.
    """
    return _portal().view_scan(year, month, day, sequence, number,
                              shots=shots, **kwargs)


def _find_h5_files(folder):
    h5_files = sorted(glob.glob(os.path.join(folder, '*.h5')))
    if not h5_files:
        raise FileNotFoundError(f'No h5 files found in {folder}')
    return h5_files


def _dtype_label(dtype):
    """Short name for a dataset dtype: compound dtypes list their fields."""
    if dtype.names:
        shown = ', '.join(dtype.names[:5])
        extra = len(dtype.names) - 5
        return f'({shown}{f", +{extra} more" if extra > 0 else ""})'
    return str(dtype)


class Shot:
    """One shot: the lyse Series plus every array in the HDF5 file.

    ``get_series_from_shot`` only reports globals and saved results, so the raw
    arrays a device wrote -- camera frames, the IDS counts trace -- never show
    up in ``keys()`` and look as though they were never saved.  This wraps the
    Series so both halves are reachable from one object::

        shot = hf.load_shot(2026, 9, 11, 'cs_molasses_healthcheck', 75)
        shot['TOF_Time']                                 # a global, as before
        shot['counts']                                   # the IDS counts trace
        shot['images/ids_fluoro/fluorescence/counts']    # ...the long way

    Datasets are indexed by name/shape/dtype when the shot is opened and read
    only when asked for, so touching a shot with full-frame camera images costs
    nothing until you ask for the frames.  Anything not defined here falls
    through to the Series, so ``.index``, ``.get`` and ``.loc`` still work.
    """

    def __init__(self, path):
        self.path = path
        self._series = None
        self._cache = {}
        self._datasets = {}
        self.attrs = {}
        with h5py.File(path, 'r') as f:
            self.attrs = dict(f.attrs)

            def index(name, obj):
                if isinstance(obj, h5py.Dataset):
                    self._datasets[name] = (obj.shape, obj.dtype)

            f.visititems(index)

    @property
    def series(self):
        """The lyse Series of globals and results, loaded on first use."""
        if self._series is None:
            self._series = get_series_from_shot(self.path)
        return self._series

    @property
    def datasets(self):
        """{hdf5 path: (shape, dtype)} for every dataset, without reading any."""
        return dict(self._datasets)

    def _resolve(self, key):
        """Return the full HDF5 path `key` refers to, or None.

        Accepts a full path or a bare trailing name, resolved the way
        resolve_column_key resolves a bare column name: a unique match wins and
        an ambiguous one raises rather than guessing.
        """
        if key in self._datasets:
            return key
        matches = [p for p in self._datasets if p.rsplit('/', 1)[-1] == key]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise KeyError(
                f"Ambiguous dataset {key!r} — matches {matches}. Use a full path.")
        return None

    def __getitem__(self, key):
        try:
            return self.series[key]
        except (KeyError, TypeError):
            pass
        path = self._resolve(key)
        if path is None:
            raise KeyError(
                f"{key!r} is not a global, a result, or a dataset in {self.path}")
        if path not in self._cache:
            with h5py.File(self.path, 'r') as f:
                self._cache[path] = f[path][:]
        return self._cache[path]

    def __contains__(self, key):
        try:
            self[key]
        except KeyError:
            return False
        return True

    def __getattr__(self, name):
        # Only reached for attributes not found on the instance or class, so
        # self.path/_series/... never land here and recurse.
        return getattr(self.series, name)

    def keys(self):
        """Every key in the shot: Series entries first, then dataset paths."""
        return list(self.series.keys()) + list(self._datasets)

    # ── sequence timing ──────────────────────────────────────────────────
    # Device timestamps are real seconds from the master pseudoclock start, but
    # time_markers are in labscript time.  A wait stops the pseudoclock without
    # advancing labscript time, so the two bases drift apart by the accumulated
    # wait duration -- 0.1 s per line_trigger timeout here.

    def time_markers(self):
        """[(label, labscript_time), ...] as written by labscript, in order."""
        if 'time_markers' not in self._datasets:
            return []
        markers = self['time_markers']
        return [(m['label'].decode(), float(m['time'])) for m in markers]

    def waits(self):
        """[(label, labscript_time, duration), ...] for waits that executed.

        Empty unless the wait monitor recorded durations under data/waits.
        """
        if 'data/waits' not in self._datasets:
            return []
        return [(w['label'].decode(), float(w['time']), float(w['duration']))
                for w in self['data/waits']]

    def real_time(self, labscript_time):
        """Convert a labscript time to real seconds since the sequence start.

        Adds the duration of every wait that has already executed by then, so a
        time_marker can be laid over a device's recorded timestamps.
        """
        elapsed = sum(duration for _, t, duration in self.waits()
                      if t <= labscript_time)
        return labscript_time + elapsed

    def marker_times(self):
        """[(label, real_time), ...] -- time_markers on the device time base."""
        return [(label, self.real_time(t)) for label, t in self.time_markers()]

    def __repr__(self):
        series = self.series
        n_globals = sum(1 for k in series.keys()
                        if len(_key_parts(k)) == 1)
        lines = [f'<Shot {os.path.basename(self.path)}>',
                 f'  {n_globals} globals, {len(series) - n_globals} results']
        if self._datasets:
            lines.append(f'  {len(self._datasets)} datasets:')
            width = max(len(p) for p in self._datasets)
            lines += [f'    {p:<{width}}  {shape}  {_dtype_label(dtype)}'
                      for p, (shape, dtype) in self._datasets.items()]
        return '\n'.join(lines)


def load_shot(year, month, day, sequence, number, shot=0):
    """Load one shot from the specified sequence folder.

    Addressed like :func:`view_shot`, with ``shot`` indexing into the run.
    Returns a :class:`Shot`: the lyse Series of globals and results, plus every
    array in the HDF5 file.
    """
    folder = _sequence_folder(year, month, day, sequence, number)
    h5_files = _find_h5_files(folder)
    return Shot(h5_files[shot])


def load_scan(year, month, day, sequence, number):
    """Load all shots from the specified sequence folder as a DataFrame.

    Autodetects all h5 files in the folder, sorted by filename.
    """
    folder = _sequence_folder(year, month, day, sequence, number)
    h5_files = _find_h5_files(folder)
    return get_dataframe_from_shots(h5_files)


# testing:
if __name__ == '__main__':
    shot = load_shot(2026, 8, 10, 'cs_mot_healthcheck', 39)
    print('load_shot keys:', shot.index.tolist())

    scan = load_scan(2026, 8, 10, 'cs_mot_healthcheck', 40)
    print('load_scan shape:', scan.shape)
    print('load_scan columns:', scan.columns.tolist())
