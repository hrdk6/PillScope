from dataclasses import dataclass
from pathlib import Path
from typing import Any

import joblib

from ml.ddi.features import DdiPairFeatureExtractor
from ml.ddi.kernel_features import ChemicalKernelFeaturizer
from ml.ddi.models import (
    EnsembleDdiModel,
    LightGbmDdiModel,
    OrdinalLightGbmDdiModel,
    SiameseDdiModel,
    SymmetrizedLightGbmDdiModel,
    TorchMlpDdiModel,
)
from ml.ddi.schemas import ArtifactManifest

DdiClassifier = (
    LightGbmDdiModel
    | SymmetrizedLightGbmDdiModel
    | TorchMlpDdiModel
    | SiameseDdiModel
    | OrdinalLightGbmDdiModel
    | EnsembleDdiModel
)


@dataclass(slots=True)
class LoadedDdiArtifact:
    manifest: ArtifactManifest
    model: DdiClassifier
    kernel_featurizer: ChemicalKernelFeaturizer | None = None


def save_ddi_artifact(
    artifact_path: Path,
    manifest: ArtifactManifest,
    model: DdiClassifier,
    *,
    kernel_featurizer: ChemicalKernelFeaturizer | None = None,
) -> Path:
    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    bundle: dict[str, Any] = {
        "schema_version": 3,
        "manifest": manifest.model_dump(mode="json"),
        "model_payload": model.to_payload(),
        "kernel_payload": (
            kernel_featurizer.to_payload() if kernel_featurizer is not None else None
        ),
    }
    joblib.dump(bundle, artifact_path, compress=3)
    return artifact_path


def load_ddi_artifact(artifact_path: Path) -> LoadedDdiArtifact:
    if not artifact_path.exists():
        raise FileNotFoundError(f"DDI model artifact not found: {artifact_path}")
    bundle: dict[str, Any] = joblib.load(artifact_path)
    manifest = ArtifactManifest.model_validate(bundle["manifest"])
    payload: dict[str, Any] = bundle["model_payload"]

    model: DdiClassifier
    if manifest.model_name in {"lightgbm", "kernel_lgbm"}:
        model = LightGbmDdiModel.from_payload(payload)
    elif manifest.model_name == "sym_lightgbm":
        model = SymmetrizedLightGbmDdiModel.from_payload(payload)
    elif manifest.model_name in {"torch_mlp", "kernel_mlp"}:
        model = TorchMlpDdiModel.from_payload(payload)
    elif manifest.model_name == "siamese_nn":
        model = SiameseDdiModel.from_payload(payload)
    elif manifest.model_name == "ordinal_kernel_lgbm":
        model = OrdinalLightGbmDdiModel.from_payload(payload)
    elif manifest.model_name == "ensemble":
        model = EnsembleDdiModel.from_payload(payload)
    else:
        raise ValueError(f"Unsupported model_name in artifact: {manifest.model_name}")

    kernel_payload = bundle.get("kernel_payload")
    kernel_featurizer: ChemicalKernelFeaturizer | None = None
    if kernel_payload is not None:
        extractor = DdiPairFeatureExtractor(manifest.feature_config)
        kernel_featurizer = ChemicalKernelFeaturizer.from_payload(
            kernel_payload, extractor=extractor
        )

    return LoadedDdiArtifact(
        manifest=manifest,
        model=model,
        kernel_featurizer=kernel_featurizer,
    )
