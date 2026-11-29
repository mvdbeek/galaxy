"""
Execute an external process to set_meta() on a provided list of pickled datasets.

This was formerly scripts/set_metadata.py and expects these arguments:

    %prog datatypes_conf.xml job_metadata_file metadata_in,metadata_kwds,metadata_out,metadata_results_code,output_filename_override,metadata_override... max_metadata_value_size

Galaxy should be importable on sys.path and output_filename_override should be
set to the path of the dataset on which metadata is being set
(output_filename_override could previously be left empty and the path would be
constructed automatically).

This module is only imported by the job's ``metadata/set.py`` script, so it is
also where the short-lived metadata process is tuned: most of its wall time is
importing Galaxy and tearing the interpreter down again, not setting metadata.
"""

import gc
import os
import sys

# insert *this* galaxy before all others on sys.path
sys.path.insert(1, os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir, os.pardir)))

# Pydantic loads its plugins (logfire and with it opentelemetry) when the first
# model class is built. The metadata process does not use that instrumentation.
os.environ.setdefault("PYDANTIC_DISABLE_PLUGINS", "__all__")


def _defer_galaxy_imports(importing_module, imported_module, fromlist):
    # Only imports written in Galaxy's own modules are deferred. Third-party
    # packages keep importing their internals eagerly, so a dependency that
    # relies on import side effects cannot break the metadata process.
    return importing_module is not None and importing_module.partition(".")[0] in ("galaxy", "galaxy_ext")


if hasattr(sys, "set_lazy_imports"):
    # Python 3.15 (PEP 810): galaxy.model pulls in the API schema, tool models
    # and file source plugins. Setting metadata uses almost none of them.
    sys.set_lazy_imports_filter(_defer_galaxy_imports)
    sys.set_lazy_imports("all")

from galaxy.metadata.set_metadata import set_metadata as _set_metadata  # noqa: E402


def set_metadata():
    _set_metadata()
    # Without this the interpreter spends most of a second collecting the
    # Galaxy model graph on shutdown. The OS reclaims the memory anyway.
    gc.freeze()


__all__ = ("set_metadata",)
