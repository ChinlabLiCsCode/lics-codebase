"""Shared absorption-imaging physics for the pco_panda camera.

This is the single source of truth for the OD / density / cloud-size
calculation used by both:

    - analysislib/absorption_image_analysis.py  (post-shot lyse analysis,
      full plots + fit)
    - lics_labscript_devices/PCOCamera/blacs_workers.py  (live BLACS-tab
      display in 'absorption' display_mode, + 'live_image_analysis' logging)

Changing a fit option or the calculation itself here changes both consumers
together. Only plotting (matplotlib) is lyse-specific and stays in analysislib.

Calibrations (pixel size, magnification) are NOT constants here: they come from
calibration/calibration_parameters.toml for a given time, so full_analysis()
takes a required at= (the shot's own run time when analysing as it is taken;
see lics_labscript_devices.calibration).  The lower-level abs_calc() and
fit_extract() take the pixel conversion `conv` explicitly instead.
"""

import numpy as np
from scipy.optimize import curve_fit

from lics_labscript_devices.calibration import get_calibration

# Device name under which images are saved in the shot HDF5 file
# (images/<DEVICE_NAME>/<exposure name>/<frametype>), i.e. the labscript
# device name of the PCOCamera in apparatus/connection_table.py.
DEVICE_NAME = 'pco_panda'

# Calibration values full_analysis() uses, saved with its results as cal_<name>.
CALIBRATION_KEYS = ('pixel_size_um', 'magnification')


def calibration(at):
    """The pco_panda calibration in force at time `at`."""
    return get_calibration(DEVICE_NAME, at=at)


def conv_um_per_pix(cal):
    """Object-plane pixel size in um, from a calibration."""
    return cal.pixel_size_um / cal.magnification

# Resonant D2 transition wavelengths, meters. Species affects only the resonant cross
# section (and therefore density/atom-number results) -- the OD image itself doesn't
# depend on species.
LAMBDA_852_M = 852.34727582e-9   # Cs-133 D2
LAMBDA_671_M = 670.977338e-9     # Li-7 D2
SPECIES_WAVELENGTH_M = {
    'Cs': LAMBDA_852_M,
    'Li': LAMBDA_671_M,
}
DEFAULT_SPECIES = 'Cs'


def resonant_cross_section_um2(species=DEFAULT_SPECIES):
    """Resonant scattering cross section sigma0 = 3*lambda^2/(2*pi), in um^2."""
    if species not in SPECIES_WAVELENGTH_M:
        raise ValueError(f"species must be one of {list(SPECIES_WAVELENGTH_M)}, not {species!r}")
    wavelength_um = SPECIES_WAVELENGTH_M[species] * 1e6
    return 3 * wavelength_um ** 2 / (2 * np.pi)


SENSOR_PIXELS = 2048

# --- fit options ---
FIT_OFFSET = True           # fit a constant background term B in the Gaussian
INCLUDE_OFFSET_IN_N = False  # include the B*span contribution in N_x and N_y


def abs_calc(dark_image, light_image, atoms_image, *, conv, species=DEFAULT_SPECIES):
    """Compute the OD (log) image, 2D atomic density rho (atoms/pixel^2), and
    total atom number N_int (from first principles / summed OD) from
    dark/light/atoms frames. `conv` is the object-plane pixel size in um (see
    conv_um_per_pix). `species` ('Cs' or 'Li') selects the resonant cross
    section used to convert OD to density -- it does not affect log_image."""
    dark_image = np.asarray(dark_image, dtype=float)
    light_image = np.asarray(light_image, dtype=float)
    atoms_image = np.asarray(atoms_image, dtype=float)

    atoms_minus_dark = atoms_image - dark_image
    light_minus_dark = light_image - dark_image
    ratio = np.divide(
        atoms_minus_dark,
        light_minus_dark,
        out=np.full(atoms_image.shape, 1.0, dtype=float),
        where=light_minus_dark != 0,
    )

    ratio[ratio <= 0] = 1
    log_image = -np.log(ratio)

    # 2D density and atom number from first principles
    sigma0 = resonant_cross_section_um2(species)
    rho = log_image * conv ** 2 / sigma0  # atoms/pixel^2
    N_int = rho.sum()  # total atom number, summed OD

    return log_image, rho, N_int


# --- cloud size fitting ---

def gaussian_dist(x, A, x0: float, sigma: float, B: float = 0.0):
    return A * np.exp(-(x - x0) ** 2 / (2 * sigma ** 2)) + B


def gaussian_dist_nooffset(x, A, x0: float, sigma: float):
    return gaussian_dist(x, A, x0, sigma, 0.0)


def fit_fun(x, line_density, fit_offset=FIT_OFFSET):
    """Fit a 1D Gaussian to line_density.

    Always returns popt/perr of length 4, ordered (A, x0, sigma, B). When
    fit_offset is False the constant term is not a free parameter and is
    reported as B = 0 with zero uncertainty.
    """
    A_guess = line_density.max()
    B_guess = np.median(line_density)

    x0_guess = x[np.argmax(line_density)]

    if fit_offset:
        model = gaussian_dist
        p0 = np.array([A_guess - B_guess, x0_guess, 2000, B_guess])
        bounds = ([0, x.min(), 1, -np.inf],
                  [np.inf, x.max(), np.ptp(x), np.inf])
    else:
        model = gaussian_dist_nooffset
        p0 = np.array([A_guess, x0_guess, 2000])
        bounds = ([0, x.min(), 1],
                  [np.inf, x.max(), np.ptp(x)])

    try:
        popt, pcov = curve_fit(
            model,
            x,
            line_density,
            p0=p0,
            bounds=bounds
        )

        perr = np.sqrt(np.diag(pcov))
        popt[2] = abs(popt[2])
    except Exception as e:
        print("Failed to fit")
        print(e)

        perr = np.full(p0.shape, 0.1)
        popt = np.full(p0.shape, 0.1)

    if not fit_offset:
        # pad with B = 0 so callers always see the same parameter ordering
        popt = np.append(popt, 0.0)
        perr = np.append(perr, 0.0)

    return popt, perr


def fit_extract(x_int, y_int, span_x=None, span_y=None, *, conv,
                 fit_offset=FIT_OFFSET, include_offset_in_N=INCLUDE_OFFSET_IN_N):
    """Fit Gaussians to the x/y integrated density profiles and return the
    fitted distributions, atom numbers, centres, widths and offsets.

    span_x/span_y default to a pixel-position array matching len(x_int)/len(y_int) --
    NOT necessarily SENSOR_PIXELS long. This makes fit_extract (and full_analysis, which
    calls it) work correctly for a cropped image (e.g. after Save ROI cropping), not just
    a full 2048x2048 frame; x_int and y_int need not even be the same length as each
    other, if the crop isn't square."""
    if span_x is None:
        span_x = np.linspace(0, len(x_int) * conv, len(x_int))
    if span_y is None:
        span_y = np.linspace(0, len(y_int) * conv, len(y_int))

    popt_x, perr_x = fit_fun(span_x, x_int / conv, fit_offset=fit_offset)
    popt_y, perr_y = fit_fun(span_y, y_int / conv, fit_offset=fit_offset)

    A_x, x0_x, sigma_x, B_x = popt_x
    A_y, x0_y, sigma_y, B_y = popt_y

    # the curves to plot: the full fit, offset included if it was fitted
    x_dist = gaussian_dist(span_x, A_x, x0_x, sigma_x, B_x)
    y_dist = gaussian_dist(span_y, A_y, x0_y, sigma_y, B_y)

    # get the atom number along x and y, with or without the constant term
    B_x_N = B_x if include_offset_in_N else 0.0
    B_y_N = B_y if include_offset_in_N else 0.0

    N_x = gaussian_dist(span_x, A_x, x0_x, sigma_x, B_x_N).sum() * conv
    N_y = gaussian_dist(span_y, A_y, x0_y, sigma_y, B_y_N).sum() * conv

    return x_dist, N_x, x0_x, sigma_x, B_x, y_dist, N_y, x0_y, sigma_y, B_y


def full_analysis(dark_image, light_image, atoms_image, *, at, species=DEFAULT_SPECIES,
                   fit=True, fit_offset=FIT_OFFSET, include_offset_in_N=INCLUDE_OFFSET_IN_N):
    """Run the full OD/density/(optionally fit) pipeline and return everything a
    consumer might want. `results` holds exactly the set of named results that
    absorption_image_analysis.py saves via run.save_result()/save_results(), also used
    verbatim for BLACS's 'live_image_analysis' logging. It includes cal_<name> for
    each calibration value used (CALIBRATION_KEYS), so the shot file records them.

    `at` picks the calibration (see lics_labscript_devices.calibration.parse_time):
    pass shot_time(h5_file) when analysing a shot as it is taken, or the date you
    mean when re-analysing old data.

    Works for any image size, not just the full 2048x2048 sensor -- e.g. after Save ROI
    cropping -- since span_x/span_y are computed from the actual image shape.

    fit=False skips fit_extract() (the two scipy.optimize.curve_fit calls, by far the
    slowest part of this pipeline) entirely -- for BLACS's live per-shot display, where
    fit results are nice to have but not required every shot and the fit time can lag
    the display behind real time. log_image/rho/density/x_int/y_int/N_int (all direct,
    non-fit computations) are unaffected; every fit-derived quantity (x_dist, y_dist,
    N_x, N_y, x0_x, x0_y, sigma_x, sigma_y, B_x, B_y, N, rho_2d) is NaN instead."""
    cal = calibration(at)
    conv = conv_um_per_pix(cal)
    log_image, rho, N_int = abs_calc(dark_image, light_image, atoms_image,
                                     conv=conv, species=species)
    density = rho / conv ** 2  # atoms/um^2

    x_int = rho.sum(axis=0)
    y_int = rho.sum(axis=1)
    img_h, img_w = rho.shape
    span_x = np.linspace(0, img_w * conv, img_w)
    span_y = np.linspace(0, img_h * conv, img_h)

    if fit:
        x_dist, N_x, x0_x, sigma_x, B_x, y_dist, N_y, x0_y, sigma_y, B_y = fit_extract(
            x_int, y_int, span_x=span_x, span_y=span_y, conv=conv,
            fit_offset=fit_offset, include_offset_in_N=include_offset_in_N
        )
        # "True" atom number: geometric mean of the two independent 1D-fit atom numbers.
        N = np.sqrt(N_x * N_y)
        area = np.pi * sigma_x * sigma_y
        rho_2d = N / area
    else:
        x_dist = np.full_like(span_x, np.nan)
        y_dist = np.full_like(span_y, np.nan)
        N_x = x0_x = sigma_x = B_x = N_y = x0_y = sigma_y = B_y = N = rho_2d = np.nan

    results = {
        "N_int": N_int,
        "sigma_x (um)": sigma_x,
        "sigma_y (um)": sigma_y,
        "x0_x (um)": x0_x,
        "x0_y (um)": x0_y,
        "B_x": B_x,
        "B_y": B_y,
        "N_x": N_x,
        "N_y": N_y,
        "N": N,
        "rho_2d (atoms/um^2)": rho_2d,
        **cal.as_results(*CALIBRATION_KEYS),
    }

    return {
        'log_image': log_image,
        'rho': rho,
        'density': density,
        'x_int': x_int,
        'y_int': y_int,
        'x_dist': x_dist,
        'y_dist': y_dist,
        'span_x': span_x,
        'span_y': span_y,
        'N': N,
        'conv': conv,
        'calibration': cal,
        'results': results,
    }
