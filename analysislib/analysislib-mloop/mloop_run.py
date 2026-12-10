"""Run an M-LOOP optimisation and plot its progress from a single lyse routine.

Combines mloop_multishot.py and plot_mloop_results.py so the config path only
has to be set in one place.  On every shot this routine first hands the cost
to M-LOOP (or starts the optimisation on the first shot), then updates the
cost-vs-parameter panels for the current session.

Use it directly by editing CONFIG_PATH below, or load one of the per-config
wrappers (mloop_run_cs_mot.py, mloop_run_cs_molasses.py, mloop_run_cs_cmot.py) into
lyse instead.  Each lyse routine runs in its own subprocess with its own
routine_storage, so only have ONE M-LOOP routine active at a time -- two active
routines would each start an optimisation and fight over runmanager.
"""

import math
import os

import lyse
import matplotlib.pyplot as plt
import numpy as np

import mloop_config
import mloop_multishot

# Default config when this file itself is loaded as the lyse routine.
CONFIG_PATH = os.path.join(os.path.dirname(__file__), 'mloop_configs',
                           'mloop_config_cs_mot_optimization.toml')

# Fraction of each parameter's range counted as "near" its best value; see
# plot_mloop_results.py.
TOLERANCE = 0.2
MIN_HIGHLIGHTED = 3

# lyse figure identifier for the cost-vs-parameter panels.
FIGURE_ID = 'mloop'


def optimise(config_path, config):
    """One lyse execution of the mloop_multishot.py routine for config_path."""
    # verify_globals() names mloop_multishot.CONFIG_PATH in its error message.
    mloop_multishot.CONFIG_PATH = config_path
    mloop_multishot.configure_logging(config)
    logger = mloop_multishot.logger

    if not hasattr(lyse.routine_storage, 'queue'):
        logger.info('First execution of lyse routine...')
        from queue import Queue
        logger.debug('Creating queue.')
        lyse.routine_storage.queue = Queue()

    running_config_path = getattr(lyse.routine_storage, 'mloop_config_path', None)
    optimisation_running = (
        hasattr(lyse.routine_storage, 'optimisation')
        and lyse.routine_storage.optimisation.is_alive()
    )

    if optimisation_running and running_config_path != config_path:
        # The live thread keeps the config it was constructed with, so costs
        # would be verified against parameters it never requested.
        message = (
            'Config is {new}, but the optimisation still running was started '
            'with {old}.\nRestart the lyse analysis subprocess for this routine '
            '(right-click it in lyse -> Restart worker process) to start a new '
            'optimisation from the current config.'
        ).format(new=config_path, old=running_config_path)
        logger.error(message)
    elif optimisation_running:
        cost_dict = mloop_multishot.cost_analysis(
            cost_key=config['cost_key'] if not config['mock'] else [],
            maximize=config['maximize'],
            x=list(lyse.routine_storage.params.values())[0] if config['mock'] else None,
        )

        if not cost_dict['bad'] or not config['ignore_bad']:
            if mloop_multishot.check_runmanager(config):
                if mloop_multishot.verify_globals(config):
                    logger.debug('Putting cost in queue.')
                    lyse.routine_storage.queue.put(cost_dict)
                    if not hasattr(lyse.routine_storage, 'mloop_shots'):
                        # Optimisation started before this code was loaded.
                        lyse.routine_storage.mloop_shots = []
                    # lyse.path is None in a multishot routine; like cost_analysis
                    # and verify_globals, take the shot to be the newest one.
                    shot = lyse.data(n_sequences=1)['filepath'].iloc[-1]
                    lyse.routine_storage.mloop_shots.append(shot)
                else:
                    logger.debug('NOT putting cost in queue because verify_globals failed.')
            else:
                logger.debug('NOT putting cost in queue because check_runmanager failed.')
        else:
            logger.debug(
                'NOT putting cost in queue because cost was bad and ignore_bad is True.'
            )

    elif mloop_multishot.check_runmanager(config):
        logger.info('(Re)starting optimisation process...')
        import threading
        import mloop_interface

        lyse.routine_storage.mloop_config_path = config_path
        # Shots whose cost was handed to this optimisation; only these are
        # plotted, so shots already queued in lyse before it started are not.
        lyse.routine_storage.mloop_shots = []
        logger.debug('Starting interface thread...')
        lyse.routine_storage.optimisation = threading.Thread(
            target=mloop_interface.main
        )
        lyse.routine_storage.optimisation.daemon = True
        lyse.routine_storage.optimisation.start()
        logger.debug('Interface thread started.')
    else:
        print(
            '\nNot (re)starting optimisation process.',
            'Please address above warnings before trying again.',
        )


def near_best(params, best_vals, ranges, exclude, n_shots):
    """Mask of shots close to the best value of every parameter but `exclude`.

    Returns ``(mask, tolerance)``.  The tolerance is widened until at least
    MIN_HIGHLIGHTED shots qualify, so a panel is never empty just because the
    search moved on in the other parameters.
    """
    others = [name for name in params if name != exclude]
    if not others:
        return np.ones(n_shots, dtype=bool), TOLERANCE

    for tolerance in (TOLERANCE, 2 * TOLERANCE, 3 * TOLERANCE):
        mask = np.ones(n_shots, dtype=bool)
        for name in others:
            mask &= (params[name] - best_vals[name]).abs() < tolerance * ranges[name]
        if mask.sum() >= MIN_HIGHLIGHTED:
            return mask, tolerance
    return mask, tolerance


def keep_figure_between_shots():
    """Stop lyse clearing the M-LOOP figure before every shot.

    Rebuilding all the panels from scratch is most of the plotting time, so a
    Plot subclass whose clear() does nothing lets plot_results update the
    existing artists instead.  The class is cached in routine_storage because
    lyse recreates the window whenever the registered class changes identity.
    """
    worker = lyse.utils.worker
    if not worker.spinning_top:
        return
    cls = getattr(lyse.routine_storage, 'mloop_plot_class', None)
    if cls is None:
        class PersistentPlot(worker.Plot):
            def clear(self):
                pass
        cls = lyse.routine_storage.mloop_plot_class = PersistentPlot
    lyse.register_plot_class(FIGURE_ID, cls)


def build_figure(fig, param_names, ylabel):
    """Create the empty panels; plot_results fills them in on every shot."""
    old = getattr(lyse.routine_storage, 'mloop_plot', None)
    if old is not None and old['fig'] is fig:
        fig.canvas.mpl_disconnect(old['resize_cid'])
    fig.clear()

    n = len(param_names)
    ncols = math.ceil(math.sqrt(n))
    nrows = math.ceil(n / ncols)
    fig.set_size_inches(5 * ncols, 4 * nrows)
    axes = fig.subplots(nrows, ncols, squeeze=False).flatten()

    panels = []
    for i, name in enumerate(param_names):
        ax = axes[i]
        far = ax.scatter([], [], color='lightgray', s=20, zorder=1)
        near = ax.scatter([], [], color=f'C{i % 10}', s=50, zorder=2)
        best = ax.axvline(0, color='red', linestyle='--', linewidth=1)
        ax.set_xlabel(name)
        ax.set_ylabel(ylabel)
        title = ax.set_title('', fontsize='small')
        panels.append(dict(ax=ax, far=far, near=near, best=best, title=title))

    for ax in axes[n:]:
        ax.set_visible(False)

    # The lyse window restores its saved geometry after the figure is created,
    # and the user may resize it, so lay the panels out again at the new size.
    resize_cid = fig.canvas.mpl_connect('resize_event',
                                        lambda event: fig.tight_layout())
    return dict(fig=fig, key=(tuple(param_names), ylabel), panels=panels,
                resize_cid=resize_cid)


def tick_values(panels):
    return [(tuple(p['ax'].get_xticks()), tuple(p['ax'].get_yticks())) for p in panels]


def plot_results(config):
    """Cost against each optimisation parameter, as in plot_mloop_results.py."""
    # Claim the figure before anything can raise, so lyse keeps it under
    # FIGURE_ID rather than reassigning it as its default figure 1.
    keep_figure_between_shots()
    fig = plt.figure(FIGURE_ID)

    df = lyse.data()
    param_names = list(config['mloop_params'].keys())
    y_col = config['cost_key']
    ylabel = y_col[-1] if isinstance(y_col, tuple) else y_col
    maximize = config.get('maximize', True)

    # Only the shots the current optimisation has used (see optimise()).
    shots = getattr(lyse.routine_storage, 'mloop_shots', [])
    subdf = df[df['filepath'].isin(shots)]
    if subdf.empty:
        print('No M-LOOP shots to plot yet.')
        fig.clear()  # don't leave a previous optimisation's results up
        return

    # Lexsort the column MultiIndex, otherwise every lookup raises a PerformanceWarning.
    subdf = subdf.sort_index(axis=1)

    def get_col(name):
        col = (name, '') if (name, '') in subdf.columns else name
        return subdf[col].astype(float)

    if y_col not in subdf.columns:
        print(f'Cost column {y_col} not found in dataframe.')
        print('Available result columns:',
              [c for c in subdf.columns if c[0] not in ('', 'globals')])
        raise KeyError(y_col)

    y = subdf[y_col].astype(float)
    params = {name: get_col(name) for name in param_names}

    best_idx = y.idxmax() if maximize else y.idxmin()
    best_vals = {name: float(params[name][best_idx]) for name in param_names}

    ranges = {name: config['mloop_params'][name].max - config['mloop_params'][name].min
              for name in param_names}

    state = getattr(lyse.routine_storage, 'mloop_plot', None)
    rebuilt = (state is None or state['fig'] is not fig or not fig.axes
               or state['key'] != (tuple(param_names), ylabel))
    if rebuilt:
        state = lyse.routine_storage.mloop_plot = build_figure(fig, param_names, ylabel)

    ticks_before = tick_values(state['panels'])
    y_vals = y.to_numpy()
    for name, panel in zip(param_names, state['panels']):
        x = params[name].to_numpy()
        mask, _ = near_best(params, best_vals, ranges, name, len(subdf))

        panel['far'].set_offsets(np.column_stack([x[~mask], y_vals[~mask]]))
        panel['near'].set_offsets(np.column_stack([x[mask], y_vals[mask]]))
        panel['best'].set_xdata([best_vals[name]] * 2)
        panel['title'].set_text(f'best {name} = {best_vals[name]:.3g}')

        ax = panel['ax']
        xy = np.column_stack([x, y_vals])
        ax.ignore_existing_data_limits = True
        ax.update_datalim(xy[np.isfinite(xy).all(axis=1)])
        ax.autoscale_view()

    # The layout only depends on the tick labels, so skip the (comparatively
    # slow) re-layout unless the new limits changed which ticks are shown.
    if rebuilt or tick_values(state['panels']) != ticks_before:
        fig.tight_layout()
    plt.show()


def run(config_path):
    """Optimise then plot, both from the config at config_path."""
    config = mloop_config.get(config_path)
    print(f'M-LOOP config: {os.path.basename(config_path)}')

    # Hand the cost to M-LOOP before plotting, so a plotting error can never
    # stall the optimisation.
    optimise(config_path, config)

    try:
        plot_results(config)
    except Exception as e:
        import traceback
        print(f'plot_results error: {e}')
        traceback.print_exc()


if __name__ == '__main__':
    run(CONFIG_PATH)
