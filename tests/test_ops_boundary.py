"""ops/ never imports processing code.

ops/ (the dataset inventory, the device registry and, to follow, the sync
audit) is the network-operations side of this repo. It may use
infrastructure (paths, config loading, credentials, rclone, the logger
client) and fluxtools, but never the processing layers: TERN's
orchestration and site-config loading, or fluxcore's builders and
services. Keeping that boundary is what lets ops/ move to its own package
later (see the network inventory and sync audit design note).

Checks every import statement, including ones inside functions.
"""

import ast
import unittest
from pathlib import Path

OPS = Path(__file__).resolve().parents[1] / "ops"

FORBIDDEN = (
    "orchestration",  # TERN build wrappers, site runners, exports
    "services.data",
    "services.metadata",  # site registry, runtime-config and QC-config loading
    "tasks",  # the task registry imports everything
    "fluxcore.orchestration",
    "fluxcore.services",
)
# fluxcore's top-level API re-exports its builders and runners
# (build_L1_zarr, build_dataframe_from_context, run_L1, ...); ops may not use them.
FORBIDDEN_FLUXCORE_PREFIXES = ("build_", "run_")


def _violations(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(), filename=str(path))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules = [(a.name, []) for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            modules = [(node.module, [a.name for a in node.names])]
        else:
            continue
        for module, names in modules:
            if any(module == f or module.startswith(f + ".") for f in FORBIDDEN):
                found.append(f"{path.name}:{node.lineno} imports {module}")
            bad = [n for n in names if n.startswith(FORBIDDEN_FLUXCORE_PREFIXES)]
            if module == "fluxcore" and bad:
                found.append(f"{path.name}:{node.lineno} imports {bad} from fluxcore")
    return found


class OpsBoundaryTestCase(unittest.TestCase):
    def test_ops_imports_no_processing_code(self):
        files = sorted(OPS.rglob("*.py"))
        self.assertTrue(files)
        bad = [v for f in files for v in _violations(f)]
        self.assertEqual(bad, [])

    def test_the_check_catches_a_violation(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "x.py"
            f.write_text(
                "def g():\n"
                "    from orchestration.build_runner import build_L1_zarr_for_site\n"
                "from fluxcore import build_L1_zarr, SITE_PLACEHOLDER\n"
                "import services.metadata.site_registry\n"
            )
            self.assertEqual(len(_violations(f)), 3)


if __name__ == "__main__":
    unittest.main()
