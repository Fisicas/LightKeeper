# Paired screenshot provenance

## December 7 paired field run

`screenshot-paired-field-run.png` shows the **Combined spectrum** tab opened on a read-only excerpt of
`2026-12-07_forest_Maya_sky_USB650_pair_v01`. The pair manifest identifies the Maya2000 Pro forest view and USB650 sky
view. The recording used SeaBreeze for both devices.

| Trace | Stream folder | `blocks/mean` row | Slot midpoint (EST, UTC−05:00) | Integration per scan | Scans | Saturated scans |
| --- | --- | ---: | --- | ---: | ---: | ---: |
| Maya2000 Pro | `maya/2026-12-07_forest_Maya_sky_USB650_v01` | 878 | 2026-12-07 12:14:38.257384450 | 50 ms | 20 | 0 |
| USB650 | `usb650/2026-12-07_forest_Maya_sky_USB650_v01` | 878 | 2026-12-07 12:14:38.257358250 | 50 ms | 19 | 0 |

Each row comes from `spectra_20261207_1200.h5` within its stream folder. The source timestamps in `blocks/t_wall_ns`
differ by 26.20 µs. Each trace uses its own exact 50 ms covered pre-dark from session 1. The correction subtracts the
mean of 600 rows, zero-based indices 6250–6849 inclusive in `dark_scans/spectrum` of the corresponding
`spectra_20261207_0200.h5`. The display divides each corrected trace by its own largest positive displayed count
(Maya 46,952.062 counts at 746.906 nm, USB650 2,118.841 counts at 494.923 nm).

Both curves use the native, ascending `wavelength_nm_device` axes. With terminal channels and flagged hot and cold
pixels hidden, the plot contains 2,010 Maya points (204.750–1,118.595 nm) and 1,908 USB650 points
(340.235–1,025.034 nm). Straight plot segments join the neighboring measured points across up to three flagged pixels
without adding samples (38 gaps in the Maya trace and 128 in the USB650 trace). The display preserves negative corrected
values. There is no smoothing, wavelength resampling, or additional baseline correction. The traces reflect each view
and the corresponding instrument response.

| SHA-256 inputs | Maya2000 Pro | USB650 |
| --- | --- | --- |
| Daylight slots | `91ffdc79f10b91dfd04357f78e5616df6d5ffd65ea388803a1f6750905129102` | `b5a72026ecc7d15a479d2b51598d1553a6a0996550e67dabca21e167055df362` |
| Covered dark scans | `5148c32b6d419cc3575e19b8eb1c90d85fca33ace63c90b070d7dabc6d18faef` | `28b33b2fd0f0b9fa588276258e28da1333318e55279624e461edadac6751cbd1` |

## December 4 field recordings

The previous overlay and both waterfall screenshots were captured in LightKeeper 0.6.0 from read-only excerpts of two LightKeeper field runs on
December 4, 2026. Each excerpt uses zero-based rows 420–779 inclusive from `blocks` in its run's
`spectra_20261204_1300_day_03.h5`. The Maya measured the forest with a 600 µm fiber. The USB650 measured the sky
with an 800 µm probe. Both views were directed south, with elevation angles of 0° and 87°, respectively.

| Trace | Source folder | `blocks/mean` row | Slot midpoint (UTC) | Integration per scan | Scans |
| --- | --- | ---: | --- | ---: | ---: |
| Maya2000 Pro | `2026-12-04_Forest_Maya2000Pro_600um_50ms_backoff_unattend_day_03_v01` | 599 | 2026-12-04 18:09:59.922693000 | 50 ms | 20 |
| USB650 | `2026-12-04_Sky_USB650_800um_50ms_int_backoff_unattend_day_03_v01` | 600 | 2026-12-04 18:10:00.256739900 | 10 ms | 50 |

Neither overlay slot contained saturated scans. The two curves use the stored `wavelength_nm_device` axes, in their
recorded channel order. Each curve is divided by its largest positive displayed count, with the app's default terminal
channel exclusions. The overlay displays 2,025 Maya channels and 1,906 USB650 channels. It applies no baseline correction,
dark subtraction, smoothing, or wavelength resampling. The shapes reflect different views, fibers, and instrument responses.

The waterfall panels use the app's **Raw counts, as recorded** mode, with its 380–1,050 nm display window. The color
scale in each panel spans that instrument's 1st through 99th display percentiles.

SHA-256 of the original hourly inputs:

- Maya2000 Pro · `2cabe7208d24f6d4e871bc92e8c9d034a86d8fa9f8193a9934f0d23b71c46ce6`
- USB650 · `58e146ca4c30768fe5325a6f1e4cd5f20929bfa3a06f4be9c96cb782b026bc75`
