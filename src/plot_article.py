"""Build article figures and print the target-concentration comparison."""

from pathlib import Path

import matplotlib
matplotlib.use("pdf")
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D
from matplotlib.ticker import FuncFormatter, MaxNLocator
import numpy as np

from solution import kk_beta


ROOT = Path(__file__).resolve().parents[1]
FIGURES = ROOT / "article" / "figures"
COMMON_CONCENTRATION_M = 0.010
TARGET = 0.04
DYES = [
    ("tartrazine", "Тартразин", "#a45a14", "-"),
    ("indigo_carmine", "Индигокармин", "#195b93", "--"),
    ("methylene_blue", "Метиленовый синий", "#724096", "-."),
    ("fluorescein", "Флуоресцеин", "#1e784d", ":"),
]
WAVE_STYLES = [
    (600, "#9b4b20", "-", "o"),
    (650, "#136d86", "--", "s"),
    (700, "#70418e", "-.", "D"),
    (750, "#1e784d", ":", "^"),
]
REFERENCE = "#69737a"
ZERO = "#858c91"
GRID = "#e2e6e8"

plt.rcParams.update({
    "font.family": "DejaVu Sans",
    "font.size": 8,
    "pdf.fonttype": 42,
    "axes.spines.top": False,
    "axes.spines.right": False,
    "axes.edgecolor": "#a5adb2",
    "axes.labelcolor": "#263038",
    "xtick.color": "#414b53",
    "ytick.color": "#414b53",
    "text.color": "#172129",
})


def decimal_comma(places):
    return FuncFormatter(
        lambda value, _: f"{value:.{places}f}".replace(".", ",").replace("-", "−")
    )


def water_index(wavelength_nm):
    """Real index of water at 20 °C, Daimon and Masumura, DOI 10.1364/AO.46.003811."""
    wavelength_um_squared = (np.asarray(wavelength_nm) / 1000) ** 2
    squared_index = np.ones_like(wavelength_um_squared)
    for strength, resonance in (
        (5.684027565e-1, 5.101829712e-3),
        (1.726177391e-1, 1.821153936e-2),
        (2.086189578e-2, 2.620722293e-2),
        (1.130748688e-1, 1.069792721e1),
    ):
        squared_index += strength * wavelength_um_squared / (wavelength_um_squared - resonance)
    return np.sqrt(squared_index)


def read_spectrum(dye, kind):
    directory = "results" if kind == "beta" else "stain_data"
    return np.loadtxt(
        ROOT / directory / f"{dye}_{kind}.csv", delimiter=",", skiprows=1, unpack=True
    )


def save(figure, filename):
    figure.savefig(
        FIGURES / filename, facecolor="white", dpi=400,
        metadata={"CreationDate": None, "ModDate": None},
    )
    plt.close(figure)


def plot_intro():
    # Match the Gaussian and the 1 nm numerical grid in the authors' Fig2A.m.
    wavelengths = np.arange(200, 1001, dtype=float)
    imaginary = 0.5 * np.exp(-0.5 * ((wavelengths - 428) / 40) ** 2)
    water = water_index(wavelengths)
    real = water + kk_beta(wavelengths, imaginary)
    figure = plt.figure(figsize=(6.7, 2.02))
    grid = figure.add_gridspec(
        1, 3, width_ratios=[1.44, 1, 1], left=0.067, right=0.995,
        top=0.88, bottom=0.22, wspace=0.38,
    )
    left = figure.add_subplot(grid[0])
    right = left.twinx()
    real_color, imaginary_color = "#136775", "#a45a14"
    left.axhspan(1.43, 1.53, color="#ebeff1")
    left.plot(wavelengths, real, color=real_color, lw=1.65)
    left.plot(wavelengths, water, color=REFERENCE, ls="--", lw=0.9)
    right.plot(wavelengths, imaginary, color=imaginary_color, ls="--", lw=1.35)
    right.axvline(428, color="#a8adb3", lw=0.65, ls=":", zorder=0)
    left.set(xlim=(300, 800), ylim=(1.03, 1.75), xlabel="Длина волны, нм",
             xticks=[300, 400, 500, 600, 700, 800], yticks=[1.1, 1.3, 1.5, 1.7])
    right.set(ylim=(-0.035, 0.56), yticks=[0, 0.25, 0.5])
    left.set_ylabel("$n'$", color=real_color, labelpad=0)
    right.set_ylabel("$n''$", color=imaginary_color, labelpad=0)
    left.tick_params(axis="y", colors=real_color, length=2, pad=2)
    right.tick_params(axis="y", colors=imaginary_color, length=2, pad=2)
    left.spines["left"].set_color(real_color)
    right.spines["left"].set_visible(False)
    right.spines["right"].set_visible(True)
    right.spines["right"].set_color(imaginary_color)
    left.yaxis.set_major_formatter(decimal_comma(1))
    right.yaxis.set_major_formatter(decimal_comma(2))
    left.text(793, 1.519, "Липиды и коллаген", ha="right", va="center", fontsize=6.5)
    left.text(793, 1.315, "Вода", ha="right", va="top", fontsize=6.5, color=REFERENCE)
    right.annotate("428 нм", (428, 0.5), (332, 0.52), fontsize=6.5, color=REFERENCE,
                   arrowprops={"arrowstyle": "-", "color": "#a8adb3", "lw": 0.65})
    left.set_title("A   Модель дисперсии", loc="left", fontsize=8.2, weight="bold")
    for column, name, title in [
        (1, "chicken-before.png", "B   До добавления"),
        (2, "chicken-after.png", "C   После · 0,6 М"),
    ]:
        axis = figure.add_subplot(grid[column])
        axis.imshow(plt.imread(FIGURES / name), interpolation="none")
        axis.set_anchor("N")
        axis.set_axis_off()
        axis.set_title(title, loc="left", fontsize=8.2, weight="bold")
    save(figure, "figure-1.pdf")


def plot_spectral_comparison():
    figure, axes = plt.subplots(1, 2, figsize=(6.7, 2.32))
    figure.subplots_adjust(left=0.106, right=0.974, top=0.73, bottom=0.19, wspace=0.28)
    beta_spectra = [read_spectrum(name, "beta") for name, *_ in DYES]
    lower = max(wave[0] for wave, _ in beta_spectra)
    upper = min(wave[-1] for wave, _ in beta_spectra)
    for (_, label, color, style), (wave, beta) in zip(DYES, beta_spectra):
        common_wave = np.r_[lower, wave[(wave > lower) & (wave < upper)], upper]
        change = COMMON_CONCENTRATION_M * np.interp(common_wave, wave, beta)
        axes[0].plot(common_wave, change, label=label, color=color, ls=style, lw=1.45)
        axes[1].plot(common_wave, water_index(common_wave) + change, color=color, ls=style, lw=1.45)
    wave = np.linspace(lower, upper, 401)
    water, = axes[1].plot(
        wave, water_index(wave), color=REFERENCE, ls=(0, (5, 3)), lw=0.95, label="Вода"
    )
    axes[0].axhline(0, color=ZERO, lw=0.7)
    labels = [("A   Прирост при 10 мМ", r"$\Delta n'$"), ("Раствор при 10 мМ", "$n'$")]
    for axis, (title, ylabel) in zip(axes, labels):
        axis.set_title(title, loc="left", fontsize=8.4, weight="bold")
        axis.set(xlim=(lower, upper), xticks=[400, 500, 600, 700, 800],
                 xlabel="Длина волны, нм", ylabel=ylabel)
        axis.yaxis.set_major_locator(MaxNLocator(5))
        axis.yaxis.set_major_formatter(decimal_comma(3))
        axis.grid(axis="y", color=GRID, lw=0.55)
    axes[0].set_yticks([-0.002, 0, 0.002, 0.004, 0.006, 0.008])
    axes[0].yaxis.set_label_coords(-0.215, 0.5)
    handles, _ = axes[0].get_legend_handles_labels()
    figure.legend(handles=[*handles, water], ncol=3, frameon=False, loc="upper left",
                  bbox_to_anchor=(0.08, 0.997), fontsize=7.6, handlelength=2.1, columnspacing=1.6)
    save(figure, "figure-2a.pdf")


def plot_concentration_comparison():
    figure, axes = plt.subplots(2, 2, figsize=(6.7, 4.02), sharey=True)
    figure.subplots_adjust(left=0.087, right=0.985, top=0.81, bottom=0.125,
                           hspace=0.6, wspace=0.22)
    figure.text(0.087, 0.945, "B   Прирост показателя преломления с концентрацией",
                fontsize=8.6, weight="bold")
    limits = [820, 50, 150, 700]
    reference_concentrations = [
        [(600, "Опыт · 600", "left")],
        [(17.2, "BLUDIGO · 17,2", "left")],
        [(15.6, "PROVAYBLUE · 15,6", "left"), (135, "Растворимость · ≈135", "right")],
        [(266, "AK-FLUOR · 266", "left")],
    ]
    for axis, (name, label, _, _), end, refs in zip(axes.flat, DYES, limits, reference_concentrations):
        wave, beta = read_spectrum(name, "beta")
        concentration = np.linspace(0, end, 201)
        axis.axhline(0, color=ZERO, lw=0.65)
        axis.axhline(TARGET, color="#323b44", ls=(0, (4, 3)), lw=0.9)
        for wavelength, color, style, marker in WAVE_STYLES:
            slope = np.interp(wavelength, wave, beta)
            axis.plot(concentration, slope * concentration / 1000, color=color, ls=style, lw=1.35)
            if slope > 0 and (crossing := 1000 * TARGET / slope) <= end:
                axis.plot(crossing, TARGET, marker, color=color, ms=4,
                          mec="white", mew=0.4, zorder=5)
        for row, (location, description, alignment) in enumerate(refs):
            axis.axvline(location, color="#8b9399", ls=":", lw=0.9)
            offset = (0.014 if alignment == "left" else -0.014) * end
            axis.text(location + offset, 0.96 - 0.14 * row, description,
                      transform=axis.get_xaxis_transform(), fontsize=6.6,
                      ha=alignment, va="top", color="#46545f",
                      bbox={"facecolor": "white", "edgecolor": "none", "alpha": 0.92, "pad": 1})
        axis.set_title(label, loc="left", fontsize=8.2, weight="bold")
        axis.set(xlim=(0, end), ylim=(-0.045, 0.108), xlabel="Концентрация, мМ",
                 yticks=[-0.04, 0, 0.04, 0.08])
        axis.yaxis.set_major_formatter(decimal_comma(2))
        axis.xaxis.set_major_locator(MaxNLocator(5, integer=True))
        axis.grid(axis="y", color=GRID, lw=0.55)
    for axis in axes[:, 0]:
        axis.set_ylabel(r"$\Delta n'$")
    handles = [
        Line2D([], [], color=color, ls=style, lw=1.4, marker=marker, ms=3.6,
               label=f"{wavelength} нм")
        for wavelength, color, style, marker in WAVE_STYLES
    ]
    handles.append(Line2D([], [], color="#323b44", ls=(0, (4, 3)), lw=0.9,
                          label=r"Цель $\Delta n'=0{,}04$"))
    figure.legend(handles=handles, ncol=5, frameon=False, loc="upper left",
                  bbox_to_anchor=(0.080, 0.927), fontsize=7.5, handlelength=2, columnspacing=1.45)
    save(figure, "figure-2b.pdf")


def print_comparison():
    print("Краситель | Длина волны, нм | c*, мМ | Добавленное поглощение, мм^-1")
    for name, label, _, _ in DYES:
        alpha_wave, alphas = read_spectrum(name, "alpha")
        beta_wave, betas = read_spectrum(name, "beta")
        for wavelength, *_ in WAVE_STYLES:
            beta = np.interp(wavelength, beta_wave, betas)
            alpha = np.interp(wavelength, alpha_wave, alphas)
            if beta <= 0:
                print(f"{label} | {wavelength} | — | —")
                continue
            concentration_m = TARGET / beta
            wavelength_mm = wavelength * 1e-6
            absorption = f"{4 * np.pi * alpha * concentration_m / wavelength_mm:.4g}" if alpha > 0 else "н.д."
            print(f"{label} | {wavelength} | {1000 * concentration_m:.2f} | {absorption}")


if __name__ == "__main__":
    plot_intro()
    plot_spectral_comparison()
    plot_concentration_comparison()
    print_comparison()
