"""The transform TSV writer never emits a raw tab, CR or LF inside a cell.

Each becomes a single space, for scalar and multivalued fields alike, so every
row stays on one line with one field per column
(monarch-initiative/monarch-ingest#734).
"""

from biolink_model.datamodel.pydanticmodel_v2 import (
    AgentTypeEnum,
    Disease,
    GeneToDiseaseAssociation,
    KnowledgeLevelEnum,
)

from koza.io.writer.tsv_writer import TSVWriter
from koza.model.writer import WriterConfig


def test_tsv_writer_replaces_tabs_and_newlines(tmp_path):
    config = WriterConfig(
        node_properties=["id", "category", "name", "synonym"],
        edge_properties=["id", "subject", "predicate", "object", "category", "publications", "has_evidence"],
    )
    disease = Disease(id="MONDO:1", name="name\twith tab", synonym=["syn\none", "syn\r\ntwo"])
    edge = GeneToDiseaseAssociation(
        id="E:1",
        subject="HGNC:1",
        predicate="biolink:contributes_to",
        object="MONDO:1",
        publications=["PMID:1\t", "PMID:2"],
        has_evidence=["ECO:1\nx"],
        knowledge_level=KnowledgeLevelEnum.not_provided,
        agent_type=AgentTypeEnum.not_provided,
    )

    writer = TSVWriter(tmp_path, "breaks", config=config)
    writer.write([disease, edge])
    writer.finalize()

    for name in ("breaks_nodes.tsv", "breaks_edges.tsv"):
        content = (tmp_path / name).read_bytes().decode("utf-8")
        assert "\r" not in content
        lines = content.rstrip("\n").split("\n")
        assert len(lines) == 2, name
        assert len(lines[1].split("\t")) == len(lines[0].split("\t")), name

    node_header, node_row = (tmp_path / "breaks_nodes.tsv").read_text(encoding="utf-8").rstrip("\n").split("\n")
    node = dict(zip(node_header.split("\t"), node_row.split("\t"), strict=True))
    assert node["name"] == "name with tab"
    assert node["synonym"] == "syn one|syn  two"

    edge_header, edge_row = (tmp_path / "breaks_edges.tsv").read_text(encoding="utf-8").rstrip("\n").split("\n")
    edge_cells = dict(zip(edge_header.split("\t"), edge_row.split("\t"), strict=True))
    assert edge_cells["publications"] == "PMID:1 |PMID:2"
    assert edge_cells["has_evidence"] == "ECO:1 x"
