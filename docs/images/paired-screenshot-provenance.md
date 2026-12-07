# Paired screenshot provenance

The three screenshots were captured in LightKeeper 0.6.0 from read-only excerpts of two LightKeeper field runs on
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
