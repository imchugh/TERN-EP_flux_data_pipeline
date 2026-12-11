#!/usr/bin/env python3
"""TERN-adapter loading of a site's L3 config.

Resolves where a TERN site's own L3 config file lives (the
site_config_files_L3 stream, site_configs/operational/L3/{site_name}.yml)
via infrastructure.paths, then delegates to the generic-core load_L3_config.
"""

from fluxcore import L3ConfigSchema, load_L3_config

from infrastructure import paths


def load_site_L3_config(site_name: str) -> L3ConfigSchema:
    """Load a TERN site's L3 config (all-defaults config if none exists)."""
    config_dir = paths.get_local_stream_path("configs", "site_config_files_L3")
    return load_L3_config(site_name, config_dir=config_dir)
