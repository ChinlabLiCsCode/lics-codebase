import os
import lyse
import h5py
import numpy as np
import matplotlib.pyplot as plt
from scipy.optimize import curve_fit
from labscript_utils.properties import get as get_props

try:
    from analysislib import helperfuncs
except ImportError:      # lyse runs routines with their own folder as sys.path[0]
    import helperfuncs

#analysis code for fitting MOT loading data

SETTLE_TIME = 0.1    # s skipped after loading starts, while the repump shutter opens
DROP_SEARCH = 0.3    # s either side of the start marker to look for the MOT dump
MIN_RISE = 5         # rise across the window, in frame-noise sigmas, that counts as a load
MIN_FRAMES = 10      # fewest frames in the window worth fitting

# A sequence that runs CMOT straight after loading puts both markers at the same
# time, and labscript keeps only the last marker per time -- so the end may be
# recorded under either name.
END_MARKERS = ('Cs_MOT_Loading_End', 'Cs_CMOT')


def exponential_model(t, a, b, c):
    return a * (1 - np.exp(-t / b)) + c


def loading_window(shot_path, start='Cs_MOT_Loading', stops=END_MARKERS):
    """Return (t0, tf) of the MOT loading stage on the camera's time base.

    The markers are in labscript time while the camera measures real elapsed
    seconds, so a wait — the line_trigger, which stops the clock for up to
    0.1 s — shifts everything after it. Shot.marker_times does that bookkeeping.

    Returns None for shots whose timestamps predate the sequence time base
    (no 'time_base' attribute), since a marker time means nothing against a
    recording that starts at BLACS programming time, and for shots missing
    the markers.
    """
    shot = helperfuncs.Shot(shot_path)
    with h5py.File(shot_path, 'r') as f:
        grp = f['images/ids_fluoro/fluorescence']
        if grp.attrs.get('time_base') != 'sequence':
            return None

    markers = dict(shot.marker_times())
    stop = next((s for s in stops if s in markers), None)
    if start not in markers or stop is None:
        return None
    return markers[start], markers[stop]


def find_loading_start(time, counts, t_marker, search=DROP_SEARCH):
    """Return the time loading actually began, near the marker at t_marker.

    The sequence dumps the MOT left over from manual mode as loading starts, so
    the counts fall by a few hundred thousand within a frame or two. The camera
    time base is aligned by wall clock and lands up to ~0.25 s off the sequence,
    so the marker alone can start the fit before the dump. Returns the first
    frame after the steepest drop within `search` of the marker, or the marker
    itself when no drop stands well clear of the frame-to-frame noise (e.g. a
    sequence that starts without a MOT).
    """
    sel = np.flatnonzero((time > t_marker - search) & (time < t_marker + search))
    if len(sel) < 3:
        return t_marker
    steps = np.diff(counts[sel].astype(float))
    i = np.argmin(steps)
    noise = np.median(np.abs(np.diff(counts.astype(float))))
    if -steps[i] < 20 * noise:
        return t_marker
    return time[sel][i + 1]


def has_camera_data(shot_path):
    """Whether the IDS camera saved a counts trace -- it saves nothing if no frames arrived."""
    with h5py.File(shot_path, 'r') as f:
        return 'images/ids_fluoro/fluorescence/counts' in f


def load_significance(counts):
    """Return how far the counts rise across the window, in per-frame noise sigmas.

    Compares the first and last fifths of the window without fitting, so a flat
    or falling trace -- no MOT loaded -- reads near zero or negative instead of
    as a fit pinned at a bound. Loading shots read above ~9; shots without a MOT
    read below 2.
    """
    n = max(len(counts) // 5, 3)
    rise = np.median(counts[-n:]) - np.median(counts[:n])
    noise = 1.4826 * np.median(np.abs(np.diff(counts))) / np.sqrt(2)
    return rise / noise if noise > 0 else 0.0


def collect_data(shot_path):
    """Return the IDS camera's frame timestamps, whole-frame counts per ms of
    exposure, and the exposure (ms) with a note of where it came from.

    The worker records the exposure in use on the camera group. Older shots
    lack it and fall back to the connection table, which is only the exposure
    the worker starts with -- a change made on the BLACS slider goes unnoticed.
    """
    with h5py.File(shot_path, 'r') as f:
        grp = f['images/ids_fluoro/fluorescence']
        counts = grp['counts'][:].astype(float)
        time = grp['timestamps'][:]
        if 'exposure_us' in grp.attrs:
            exposure_ms = float(grp.attrs['exposure_us']) / 1000
            source = 'recorded by the camera'
        else:
            props = get_props(f, 'ids_fluoro', 'connection_table_properties')
            exposure_ms = props['manual_mode_exposure_time_ms']
            source = 'not recorded in this shot; taken from the connection table'
    return time, counts / exposure_ms, exposure_ms, source


def fit_to_exp(time, counts):
    """Fit the loading curve, with time measured from the start of loading.

    c is then the empty-MOT signal (beam scatter plus dark counts) and the
    loading rate is the initial slope a/b. Loads shorter than the MOT lifetime
    are nearly linear, which leaves a and b individually loose but a/b well
    determined, so the fit starts from a straight line and is bounded to keep
    it from running off to a, b -> infinity.
    """
    slope, intercept = np.polyfit(time, counts, 1)
    p0 = (max(slope, 1.0) * 10.0, 10.0, intercept)    # b guess 10 s, a/b = slope
    popt, pcov = curve_fit(exponential_model, time, counts, p0=p0,
                           bounds=([0, 1e-3, 0], [np.inf, 1e3, np.inf]))

    a_opt, b_opt, c_opt = popt
    print(f"Fitted parameters: a={a_opt:.2f}, b={b_opt:.2f}, c={c_opt:.2f}")
    return popt, pcov

def main():
    """Analyse lyse.path. A shot with nothing to fit is skipped: it prints why
    and returns before saving any results or drawing a plot."""
    shot_path = lyse.path
    if not has_camera_data(shot_path):
        print('No IDS camera counts in this shot; skipping it.')
        return
    time, counts, exposure_ms, exposure_source = collect_data(shot_path)
    print(f'Counts normalized to the {exposure_ms:g} ms exposure ({exposure_source})')

    # Prefer the sequence's own markers; fall back to the hand-tuned window for
    # shots recorded before the camera timestamps were aligned to sequence time.
    window = loading_window(shot_path)
    if window is None:
        window = (0.5, 5.5)
        print(f'No usable time markers in this shot; using the fixed window {window}.')
    else:
        print(f'MOT loading window from time markers: {window[0]:.3f} to {window[1]:.3f} s')

    # Shift the whole window by however far the camera's clock sits from the marker
    t_load = find_loading_start(time, counts, window[0])
    t_offset = t_load - window[0]
    t_end = window[1] + t_offset
    print(f'Loading starts {t_offset * 1e3:+.0f} ms from the marker on the camera clock')

    fit_mask = (time >= t_load + SETTLE_TIME) & (time <= t_end)
    t_fit = time[fit_mask] - t_load
    if fit_mask.sum() < MIN_FRAMES:
        print(f'Only {fit_mask.sum()} camera frames in the loading window; skipping this shot.')
        return
    rise = load_significance(counts[fit_mask])
    if rise < MIN_RISE:
        print(f'No MOT load: the counts rise {rise:.1f} sigma across the loading window '
              f'(a load needs {MIN_RISE}); skipping this shot.')
        return
    run_name = os.path.basename(shot_path).split('_')
    run_name = run_name[0] + "_" + run_name[1] #get the name of the run from the shot file name

    #fit and exctract parameters
    try:
        (a, b, c), pcov = fit_to_exp(t_fit, counts[fit_mask])
    except RuntimeError as e:
        print(f'Loading fit did not converge ({e}); skipping this shot.')
        return
    loading_rate = a/b
    J = np.array([1/b, -a/b**2, 0])               # d(a/b)/d(a, b, c)
    u_loading_rate = np.sqrt(J @ pcov @ J)


    # Plot the fitted frames with a little context either side, on loading time
    param_text = (f"Exponential Fit: $a(1 - e^{{-t/b}})+c$\n$a$ = {a:.0f} counts/ms\n$b$ = {b:.2f} s\n"
                  f"$c$ = {c:.0f} counts/ms\nrate = {loading_rate:.3g} ± {u_loading_rate:.2g} counts/ms/s")

    fig, axe = plt.subplots()

    context = (time >= t_load - 0.3) & (time <= t_end + 0.3) & ~fit_mask
    x_line = np.linspace(0, t_fit.max(), 200)
    axe.scatter(time[context] - t_load, counts[context], s=12, color='#898781', alpha=0.6, label='Excluded frames')
    axe.scatter(t_fit, counts[fit_mask], s=12, color='#2a78d6', alpha=0.6, label='Fitted frames')
    axe.plot(x_line, exponential_model(x_line, a, b, c), color='#eb6834', linewidth=2, label=param_text)
    axe.axvline(0, color='#898781', linewidth=1, linestyle='--')
    # Zoom on the loading curve; the MOT dump and TOF frames would otherwise flatten it
    lo, hi = counts[fit_mask].min(), counts[fit_mask].max()
    axe.set_ylim(lo - 0.5 * (hi - lo), hi + 0.5 * (hi - lo))

    axe.set_title('Cs MOT Loading Curve: ' + run_name)
    axe.set_xlabel('Time since loading started (s)')
    axe.set_ylabel('Camera Counts per ms Exposure (whole frame)')
    axe.legend()

    run = lyse.Run(shot_path)
    run.save_result('tau (s)', b)
    run.save_result('loading_rate (counts/ms/s)', loading_rate)
    run.save_result('u_loading_rate (counts/ms/s)', u_loading_rate)
    run.save_result('background (counts/ms)', c)
    run.save_result('max_counts (counts/ms)', a)

    plt.tight_layout()
    plt.show()


# lyse only catches Exception, so sys.exit() here would escape it; skipping a
# shot is a return from main() instead.
main()
