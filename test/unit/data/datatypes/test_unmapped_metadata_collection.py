import json
from types import SimpleNamespace

import pytest

from galaxy.datatypes import metadata
from galaxy.datatypes.binary import Bam
from galaxy.datatypes.metadata import (
    MetadataTempFile,
    UnmappedMetadataCollection,
)


class PlainDataset:
    def __init__(self, datatype):
        self.datatype = datatype
        self.dataset = SimpleNamespace(object_store=None)
        self._metadata = {}
        self.metadata = UnmappedMetadataCollection(self)


@pytest.fixture(autouse=True)
def no_model(monkeypatch):
    def fail(*args, **kwds):
        raise AssertionError("SQLAlchemy or the model used for a dataset that is not a model object")

    monkeypatch.setattr(metadata, "object_session", fail)
    monkeypatch.setattr(metadata, "flag_modified", fail)
    monkeypatch.setattr(metadata, "_metadata_file_class", fail)


def test_set_and_read_metadata():
    dataset = PlainDataset(Bam())
    dataset.metadata.dbkey = "hg19"
    dataset.metadata.reference_names = ["chr1"]

    assert dataset.metadata.dbkey == "hg19"
    assert dataset.metadata.reference_names == ["chr1"]
    assert dataset.metadata.bam_index is None
    assert dataset._metadata == {"dbkey": ["hg19"], "reference_names": ["chr1"]}


def test_metadata_file_is_a_temp_file(tmp_path):
    dataset = PlainDataset(Bam())
    index = dataset.metadata.spec["bam_index"].param.new_file(dataset=dataset, metadata_tmp_files_dir=str(tmp_path))
    assert isinstance(index, MetadataTempFile)
    dataset.metadata.bam_index = index

    assert dataset.metadata.bam_index is index
    meta_dict = json.loads(dataset.metadata.to_JSON_dict())
    assert meta_dict["bam_index"] == {
        "__class__": "MetadataTempFile",
        "filename": index.get_file_name(),
        "kwds": {},
    }
    assert index.get_file_name().startswith(str(tmp_path))
