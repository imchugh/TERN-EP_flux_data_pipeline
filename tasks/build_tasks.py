"""Build tasks: data product construction and local file processing."""

import datetime as dt

from fluxtools.file_io import list_available_files
from infrastructure import paths
from tasks.registry import register


@register
def construct_L1_nc(site: str) -> dict:
    """Build the current-year L1 NetCDF file from the site's Zarr store."""
    from orchestration import build_runner

    this_year = dt.datetime.now().year
    written = build_runner.build_L1_nc_from_zarr_for_site(site, year=this_year)
    return {"status": "success", "files_written": [str(p) for p in written]}


@register
def construct_L1_zarr(site: str) -> dict:
    """Incrementally update the site's whole-history L1 Zarr store.

    Runs before construct_L1_nc on the same cron line, which exports the
    store's current year. Cheap regardless of total site history length:
    checkpoints off the store's own last timestamp and appends only newer
    records.

    Falls back to a full rebuild (decided in fluxcore's
    incremental_zarr.incremental_update) when:
      - the store doesn't exist yet;
      - the hash of the site's assembled runtime config no longer matches
        the config_hash stamped on the store by the last full build, i.e.
        any site-config change that alters processing (so a config edit
        takes effect on the next 30-min cycle, not the nightly rebuild).
        The hash covers config only, not code: a fluxcore change that
        alters a store's contents or format needs a manual rebuild (or
        waits for the nightly one);
      - the incremental append fails (e.g. the tail's schema no longer
        matches the store's).

    See rebuild_L1_zarr for the nightly full-rebuild reconciliation pass
    this depends on to pick up backfilled raw records older than the
    store's checkpoint, which neither the hash nor an append can see.
    """
    from orchestration import build_runner

    store_path = build_runner.update_L1_zarr_for_site(site)
    return {"status": "success", "store_path": str(store_path)}


@register
def rebuild_L1_zarr(site: str) -> dict:
    """Full rebuild of the site's whole-history L1 Zarr store from raw data.

    Reconciliation pass for construct_L1_zarr's incremental appends —
    corrects for late-arriving/backfilled raw records and site-config
    changes an append can't see. Scheduled nightly, off-peak.
    """
    from orchestration import build_runner

    store_path = build_runner.build_L1_zarr_for_site(site)
    return {"status": "success", "store_path": str(store_path)}


@register
def rebuild_L1_nc(site: str) -> dict:
    """Rebuild every year's L1 NetCDF file from the site's Zarr store.

    construct_L1_nc only rewrites the current year, so without this pass a
    site-config rename or removal never reaches earlier years' files, and
    the years then disagree on variable names (which also breaks
    construct_toa5_from_nc, which merges the last two years). Scheduled
    nightly, chained after rebuild_L1_zarr; cheap (seconds per site).
    """
    from orchestration import build_runner

    written = build_runner.build_L1_nc_from_zarr_for_site(site)
    return {"status": "success", "files_written": [str(p) for p in written]}


@register
def rebuild_L2_zarr(site: str) -> dict:
    """Full rebuild of the site's whole-history L2 Zarr store from its L1 store.

    Applies the site's resolved QC config to the entire L1 store and
    overwrites the L2 store. Scheduled nightly, chained after
    rebuild_L1_zarr so it reads freshly reconciled L1 data. No incremental
    (build_L2_zarr.update()) cadence is scheduled yet.
    """
    from orchestration import build_runner

    store_path = build_runner.build_L2_zarr_for_site(site)
    return {"status": "success", "store_path": str(store_path)}


@register
def rebuild_L3_zarr(site: str) -> dict:
    """Full rebuild of the site's whole-history L3 Zarr store from its L2 store.

    Applies the site's resolved L3 config (site_configs operational/L3) to the
    entire L2 store and overwrites the L3 store. Scheduled nightly, chained
    after rebuild_L2_zarr. Massman geometry from network defaults is allowed
    (the facts L3 defaulted are recorded in the store's l3_defaulted attr).
    """
    from orchestration import build_runner

    store_path = build_runner.build_L3_zarr_for_site(site)
    return {"status": "success", "store_path": str(store_path)}


@register
def construct_toa5_from_nc(site: str) -> dict:
    """Rebuild the legacy-format merged TOA5 file (RTMC) from the L1 Zarr store.

    The name predates the switch from reading the annual L1 NetCDF files;
    it's kept because tasks.csv, cron and the task logs key on it.
    """
    import orchestration.legacy_rtmc_export as toa5con

    store_path = paths.homogenised_zarr_dir("L1") / f"{site}_L1.zarr"
    output_path = (
        paths.get_local_stream_path(resource="homogenised_data", stream="toa5")
        / f"{site}_merged_std.dat"
    )
    legacy_reference = (
        paths.get_local_stream_path(resource="homogenised_data", stream="toa5_legacy")
        / f"{site}_merged_std.dat"
    )
    if not legacy_reference.exists():
        legacy_reference = None

    toa5con.build_legacy_toa5(
        site_name=site,
        store_path=store_path,
        output_path=output_path,
        legacy_reference=legacy_reference,
    )
    return {"status": "success", "output_path": str(output_path)}


@register
def construct_site_details_toa5(site: str) -> None:
    """Construct the site details TOA5 file for RTMC plotting."""
    from orchestration.site_details_construction import build_site_details_toa5

    build_site_details_toa5(site=site)


@register
def construct_site_details_json() -> None:
    """Generate site_info.json for all sites (RTMC data source)."""
    from orchestration.site_details_construction import build_site_details_json
    from tasks.tasks import mngr

    build_site_details_json(site_list=mngr.get_site_list())


@register
def update_EddyPro_master(site: str) -> dict:
    """Append new SmartFlux daily EddyPro summary files to the site's master file."""
    from fluxcore import FluxSystemType

    from fluxtools import eddypro_concatenator as epc
    from services.metadata.site_registry import SiteRegistry

    runtime_cfg = SiteRegistry().get_runtime_config(site)
    if runtime_cfg.flux_system != FluxSystemType.SMARTFLUX:
        # Guards against tasks.csv drift / a stray direct call fanning this
        # out to a non-EddyPro site — derived from the site's own config
        # rather than a separately maintained site list, so there's nothing
        # to keep in sync.
        raise ValueError(
            f"'{site}' does not run SmartFlux (flux_system="
            f"{runtime_cfg.flux_system.value!r}) — update_EddyPro_master "
            "only applies to SmartFlux sites."
        )

    master = runtime_cfg.input_data_path / runtime_cfg.flux_filename
    candidates = list_available_files(runtime_cfg.input_data_path, "*EP-Summary.txt")
    slaves = epc.select_new_slaves(master=master, candidates=candidates)

    report = epc.concatenate_eddypro(master=master, slaves=slaves, output=master)
    return {"status": "success", **report}


@register
def process_profile_data(site: str) -> dict:
    """Compute the CO2 storage term for legacy profile-instrumented sites."""
    from orchestration import profile_processing

    return profile_processing.build_profile_output(site=site)


@register
def parse_main_fast_data(site: str) -> None:
    """Split the main fast-flux (TOB3) daily files into 30-minute TOA5 blocks."""
    _parse_fast_data(site=site, is_aux=False)


@register
def parse_aux_fast_data(site: str) -> None:
    """Split the auxiliary fast-flux (TOB3) daily files into 30-minute TOA5 blocks."""
    _parse_fast_data(site=site, is_aux=True)


def _parse_fast_data(site: str, is_aux: bool) -> None:
    """Shared implementation for parse_main_fast_data/parse_aux_fast_data."""
    import services.network.tob_file_processor as tfp

    tfp.process_daily_tob_files(site=site, is_aux=is_aux)
