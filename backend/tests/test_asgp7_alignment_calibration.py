"""ASGP-7: the alignment provider reads low/high from a calibration file, or refuses to start."""

import json
from pathlib import Path

import pytest
from app.services.container import PipelineOptions, build_container
from app.services.embeddings import DEFAULT_CALIBRATION, build_alignment_provider

MODEL = "sentence-transformers/all-MiniLM-L6-v2"


def write(tmp_path: Path, document: object) -> str:
    path = tmp_path / "alignment_calibration.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return str(path)


def calibration(**encoders: dict) -> dict:
    return {"encoders": encoders}


def test_without_a_file_the_defaults_are_used() -> None:
    for name, (low, high) in DEFAULT_CALIBRATION.items():
        provider = build_alignment_provider(name, model=MODEL)
        assert (provider.low, provider.high) == (low, high)


def test_the_file_sets_low_and_high_for_its_encoder(tmp_path: Path) -> None:
    path = write(
        tmp_path,
        calibration(
            hashing={"low": 0.05, "high": 0.4},
            **{"sentence-transformers": {"model": MODEL, "low": 0.2, "high": 0.55}},
        ),
    )
    hashing = build_alignment_provider("hashing", calibration=path)
    embedding = build_alignment_provider("sentence-transformers", model=MODEL, calibration=path)
    assert (hashing.low, hashing.high) == (0.05, 0.4)
    assert (embedding.low, embedding.high) == (0.2, 0.55)


def test_a_line_that_leaves_zero_to_one_is_accepted(tmp_path: Path) -> None:
    """The percentile rule may put low below 0 or high above 1: only the order matters."""
    path = write(tmp_path, calibration(hashing={"low": -0.2, "high": 1.3}))
    provider = build_alignment_provider("hashing", calibration=path)
    assert (provider.low, provider.high) == (-0.2, 1.3)


def test_the_lexical_provider_ignores_the_file(tmp_path: Path) -> None:
    assert build_alignment_provider("lexical", calibration=str(tmp_path / "missing.json"))


@pytest.mark.parametrize(
    ("document", "message"),
    [
        (None, "no usable"),  # file missing
        ("not json", "no usable"),
        (calibration(), "no usable"),  # encoder absent
        (calibration(hashing={"low": "x", "high": 0.4}), "no usable"),
        (calibration(hashing={"low": 0.5, "high": 0.4}), "low < high"),
        (calibration(hashing={"low": 0.4, "high": 0.4}), "low < high"),
        (calibration(hashing={"low": "nan", "high": 0.4}), "finite"),
    ],
)
def test_an_unusable_file_refuses_to_start(tmp_path: Path, document, message: str) -> None:
    """A calibration that was asked for is never replaced by the untuned defaults silently."""
    if document is None:
        path = str(tmp_path / "missing.json")
    elif isinstance(document, str):
        path = str(tmp_path / "bad.json")
        Path(path).write_text(document, encoding="utf-8")
    else:
        path = write(tmp_path, document)
    with pytest.raises(ValueError, match=message):
        build_alignment_provider("hashing", calibration=path)


def test_a_calibration_for_another_model_is_refused(tmp_path: Path) -> None:
    path = write(
        tmp_path,
        calibration(**{"sentence-transformers": {"model": "other/model", "low": 0.2, "high": 0.5}}),
    )
    with pytest.raises(ValueError, match="made for 'other/model'"):
        build_alignment_provider("sentence-transformers", model=MODEL, calibration=path)


def test_the_container_passes_the_setting_through(tmp_path: Path) -> None:
    path = write(tmp_path, calibration(hashing={"low": 0.05, "high": 0.4}))
    services = build_container(
        "sqlite+pysqlite:///:memory:",
        initialize_schema=True,
        options=PipelineOptions(alignment_provider="hashing", alignment_calibration=path),
    )
    provider = services.governance.alignment.provider
    assert (provider.low, provider.high) == (0.05, 0.4)

    with pytest.raises(ValueError, match="no usable"):
        build_container(
            "sqlite+pysqlite:///:memory:",
            initialize_schema=True,
            options=PipelineOptions(
                alignment_provider="hashing", alignment_calibration=str(tmp_path / "nope.json")
            ),
        )
