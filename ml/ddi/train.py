import argparse
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import mlflow
import numpy as np
import pandas as pd
import structlog
from numpy.typing import NDArray
from sklearn.metrics import (
    average_precision_score,
    brier_score_loss,
    f1_score,
    precision_score,
    recall_score,
    roc_auc_score,
)

from backend.app.services.drug_normalizer import normalize_canonical_salt
from ml.ddi.artifact import DdiClassifier, save_ddi_artifact
from ml.ddi.data_prep import canonicalize_smiles, compute_murcko_scaffold
from ml.ddi.features import DdiPairFeatureExtractor
from ml.ddi.kernel_features import ChemicalKernelFeaturizer
from ml.ddi.models import (
    MAJOR_CLASS_INDEX,
    NUM_CLASSES,
    BaseDdiModel,
    EnsembleDdiModel,
    LightGbmDdiModel,
    OrdinalLightGbmDdiModel,
    SiameseDdiModel,
    SymmetrizedLightGbmDdiModel,
    TorchMlpDdiModel,
    apply_safety_thresholds,
)
from ml.ddi.schemas import (
    LABEL_TO_INDEX,
    ArtifactManifest,
    DdiFeatureConfig,
    ModelMetrics,
    ModelName,
    SplitSummary,
)
from ml.ddi.splits import scaffold_drug_disjoint_split

logger = structlog.get_logger(__name__)


@dataclass(slots=True)
class TrainingComparisonResult:
    winner_name: ModelName
    artifact_path: Path
    manifest: ArtifactManifest
    all_val_metrics: dict[str, ModelMetrics]
    all_test_metrics: dict[str, ModelMetrics]


def tune_safety_thresholds(
    y_true: NDArray[np.int64],
    probs: NDArray[np.float32],
    min_recall_target: float = 0.72,
) -> tuple[float, float]:
    y_major = (y_true == MAJOR_CLASS_INDEX).astype(np.int64)
    if int(np.sum(y_major)) == 0:
        return 0.50, 0.55

    none_mask = y_true == LABEL_TO_INDEX["NONE"]
    has_none = bool(np.any(none_mask))

    best_major = 0.25
    best_moderate = 0.55
    best_score = -1e9

    for t_maj in np.linspace(0.14, 0.50, 25):
        for t_mod in np.linspace(0.50, 0.85, 8):
            preds = apply_safety_thresholds(
                probs=probs,
                major_threshold=float(t_maj),
                moderate_threshold=float(t_mod),
            )
            pred_major = (preds == MAJOR_CLASS_INDEX).astype(np.int64)
            rec = float(recall_score(y_major, pred_major, zero_division=0))
            prec = float(precision_score(y_major, pred_major, zero_division=0))
            beta2 = 1.6**2
            f_beta = ((1.0 + beta2) * prec * rec) / max((beta2 * prec) + rec, 1e-9)
            macro_f1 = float(f1_score(y_true, preds, average="macro", zero_division=0))
            none_rec = (
                float(np.mean(preds[none_mask] == LABEL_TO_INDEX["NONE"])) if has_none else 0.5
            )
            none_to_major_fpr = float(np.mean(pred_major[none_mask])) if has_none else 0.0
            fpr_penalty = 0.55 * max(0.0, none_to_major_fpr - 0.30)
            recall_bonus = 0.06 if (rec >= min_recall_target and none_to_major_fpr <= 0.38) else 0.0

            score = (
                (0.40 * macro_f1)
                + (0.35 * f_beta)
                + (0.15 * none_rec)
                + (0.10 * rec)
                + recall_bonus
                - fpr_penalty
            )
            if score > best_score:
                best_score = score
                best_major = float(t_maj)
                best_moderate = float(t_mod)

    return round(best_major, 4), round(best_moderate, 4)


def tune_major_threshold(
    y_true: NDArray[np.int64],
    probs: NDArray[np.float32],
    min_recall_target: float = 0.72,
) -> float:
    major_t, _ = tune_safety_thresholds(y_true, probs, min_recall_target=min_recall_target)
    return major_t


def evaluate_predictions(
    *,
    model_name: str,
    split: Literal["val", "test"],
    y_true: NDArray[np.int64],
    probs: NDArray[np.float32],
    major_threshold: float,
    moderate_threshold: float = 0.55,
) -> ModelMetrics:
    y_pred = apply_safety_thresholds(
        probs=probs,
        major_threshold=major_threshold,
        moderate_threshold=moderate_threshold,
    )
    y_major = (y_true == MAJOR_CLASS_INDEX).astype(np.int64)
    p_major = probs[:, MAJOR_CLASS_INDEX]
    pred_major = (y_pred == MAJOR_CLASS_INDEX).astype(np.int64)

    macro_f1 = float(f1_score(y_true, y_pred, average="macro", zero_division=0))
    weighted_f1 = float(f1_score(y_true, y_pred, average="weighted", zero_division=0))
    major_recall = float(recall_score(y_major, pred_major, zero_division=0))
    major_precision = float(precision_score(y_major, pred_major, zero_division=0))

    if len(np.unique(y_major)) > 1:
        major_pr_auc = float(average_precision_score(y_major, p_major))
    else:
        major_pr_auc = 1.0 if int(np.sum(y_major)) > 0 else 0.0

    brier_major = float(brier_score_loss(y_major, np.clip(p_major, 0.0, 1.0)))

    roc_auc_ovr: float | None = None
    unique_classes = np.unique(y_true)
    if len(unique_classes) >= 2:
        try:
            if len(unique_classes) == 2:
                pos_cls = int(unique_classes[1])
                roc_auc_ovr = float(
                    roc_auc_score((y_true == pos_cls).astype(np.int64), probs[:, pos_cls])
                )
            else:
                sliced = probs[:, unique_classes]
                sliced = sliced / np.clip(sliced.sum(axis=1, keepdims=True), 1e-9, None)
                roc_auc_ovr = float(
                    roc_auc_score(
                        y_true,
                        sliced,
                        multi_class="ovr",
                        average="macro",
                        labels=unique_classes,
                    )
                )
        except ValueError:
            roc_auc_ovr = None

    return ModelMetrics(
        model_name=model_name,
        split=split,
        macro_f1=round(macro_f1, 4),
        weighted_f1=round(weighted_f1, 4),
        major_recall=round(major_recall, 4),
        major_precision=round(major_precision, 4),
        major_pr_auc=round(major_pr_auc, 4),
        roc_auc_ovr=round(roc_auc_ovr, 4) if roc_auc_ovr is not None else None,
        brier_major=round(brier_major, 4),
        major_threshold=major_threshold,
        moderate_threshold=moderate_threshold,
        sample_count=len(y_true),
    )


def _selection_score(metrics: ModelMetrics, min_recall_target: float = 0.72) -> float:
    brier_bonus = max(0.0, 1.0 - metrics.brier_major)
    roc = metrics.roc_auc_ovr if metrics.roc_auc_ovr is not None else 0.5
    recall_target_bonus = 0.04 if metrics.major_recall >= min_recall_target else 0.0
    return (
        (0.35 * roc)
        + (0.25 * metrics.major_pr_auc)
        + (0.20 * brier_bonus)
        + (0.15 * metrics.macro_f1)
        + (0.05 * metrics.major_precision)
        + recall_target_bonus
    )


def _load_prepared_dataframe(dataset_path: Path) -> pd.DataFrame:
    if dataset_path.suffix.lower() == ".parquet":
        return pd.read_parquet(dataset_path)
    return pd.read_csv(dataset_path)


def _load_holdout_exclusions(holdout_path: Path | None) -> tuple[set[str], set[str]]:
    if holdout_path is None or not holdout_path.exists():
        return set(), set()
    raw = json.loads(holdout_path.read_text(encoding="utf-8"))
    drugs: set[str] = set()
    scaffolds: set[str] = set()
    for pair in raw.get("pairs", []):
        for side in ("a", "b"):
            salt = normalize_canonical_salt(str(pair.get(f"salt_{side}", "")))
            if salt:
                drugs.add(salt)
            smi = canonicalize_smiles(str(pair.get(f"smiles_{side}", "")))
            if smi:
                scaffolds.add(compute_murcko_scaffold(smi))
    return drugs, scaffolds


_STR_TO_INDEX: dict[str, int] = {str(k): v for k, v in LABEL_TO_INDEX.items()}


def _encode_labels(df: pd.DataFrame) -> NDArray[np.int64]:
    return np.asarray([_STR_TO_INDEX[str(sev).upper()] for sev in df["severity"]], dtype=np.int64)


def _compute_drug_balanced_weights(df: pd.DataFrame) -> NDArray[np.float32]:
    deg: dict[str, int] = {}
    for row in df.itertuples(index=False):
        a = str(row.salt_a)
        b = str(row.salt_b)
        deg[a] = deg.get(a, 0) + 1
        deg[b] = deg.get(b, 0) + 1
    raw = np.asarray(
        [
            1.0 / ((max(deg[str(row.salt_a)], 1) * max(deg[str(row.salt_b)], 1)) ** 0.20)
            for row in df.itertuples(index=False)
        ],
        dtype=np.float64,
    )
    mean_w = float(np.mean(raw)) if len(raw) else 1.0
    norm = np.clip(raw / max(mean_w, 1e-9), 0.40, 2.50)
    return norm.astype(np.float32)


def _compute_train_drug_aux_profiles(
    train_df: pd.DataFrame,
    y_train: NDArray[np.int64],
) -> tuple[NDArray[np.float32], NDArray[np.float32]]:
    global_counts = np.bincount(y_train, minlength=NUM_CLASSES).astype(np.float64)
    prior = (global_counts + 1.0) / max(float(np.sum(global_counts)) + NUM_CLASSES, 1.0)
    alpha = 3.0

    drug_counts: dict[str, NDArray[np.float64]] = {}
    for idx, row in enumerate(train_df.itertuples(index=False)):
        cls_id = int(y_train[idx])
        for salt in (str(row.salt_a), str(row.salt_b)):
            arr = drug_counts.get(salt)
            if arr is None:
                arr = np.zeros(NUM_CLASSES, dtype=np.float64)
                drug_counts[salt] = arr
            arr[cls_id] += 1.0

    drug_probs: dict[str, NDArray[np.float32]] = {}
    for salt, cnt in drug_counts.items():
        smoothed = cnt + (alpha * prior)
        drug_probs[salt] = (smoothed / np.sum(smoothed)).astype(np.float32)

    aux_a = np.stack([drug_probs[str(s)] for s in train_df["salt_a"]], axis=0)
    aux_b = np.stack([drug_probs[str(s)] for s in train_df["salt_b"]], axis=0)
    return aux_a, aux_b


def _log_model_run_to_mlflow(
    *,
    model_name: str,
    feature_config: DdiFeatureConfig,
    split_summary: SplitSummary,
    train_meta: dict[str, Any],
    val_metrics: ModelMetrics,
    test_metrics: ModelMetrics,
) -> None:
    with mlflow.start_run(run_name=f"ddi-{model_name}", nested=True):
        mlflow.log_params(
            {
                "model_name": model_name,
                "fp_radius": feature_config.fp_radius,
                "fp_bits": feature_config.fp_bits,
                "fcfp_bits": feature_config.fcfp_bits,
                "use_maccs": feature_config.use_maccs,
                "use_chirality": feature_config.use_chirality,
                "total_features": feature_config.total_features,
                "split_strategy": "murcko_scaffold_and_drug_disjoint",
                "train_pairs": split_summary.train_pairs,
                "val_pairs": split_summary.val_pairs,
                "test_pairs": split_summary.test_pairs,
                "drug_overlap_count": split_summary.drug_overlap_count,
                "scaffold_overlap_count": split_summary.scaffold_overlap_count,
                **{f"hp_{k}": str(v) for k, v in train_meta.items()},
            }
        )
        metrics_payload: dict[str, float] = {
            "val_macro_f1": val_metrics.macro_f1,
            "val_weighted_f1": val_metrics.weighted_f1,
            "val_major_recall": val_metrics.major_recall,
            "val_major_precision": val_metrics.major_precision,
            "val_major_pr_auc": val_metrics.major_pr_auc,
            "val_brier_major": val_metrics.brier_major,
            "test_macro_f1": test_metrics.macro_f1,
            "test_weighted_f1": test_metrics.weighted_f1,
            "test_major_recall": test_metrics.major_recall,
            "test_major_precision": test_metrics.major_precision,
            "test_major_pr_auc": test_metrics.major_pr_auc,
            "test_brier_major": test_metrics.brier_major,
            "major_threshold": val_metrics.major_threshold,
            "moderate_threshold": val_metrics.moderate_threshold,
            "selection_score": _selection_score(val_metrics),
        }
        if val_metrics.roc_auc_ovr is not None:
            metrics_payload["val_roc_auc_ovr"] = val_metrics.roc_auc_ovr
        if test_metrics.roc_auc_ovr is not None:
            metrics_payload["test_roc_auc_ovr"] = test_metrics.roc_auc_ovr
        mlflow.log_metrics(metrics_payload)


def _prepare_mlflow_tracking_uri(tracking_uri: str) -> str:
    if tracking_uri.startswith("sqlite:///"):
        db_file = Path(tracking_uri.removeprefix("sqlite:///"))
        db_file.parent.mkdir(parents=True, exist_ok=True)
    return tracking_uri


def _evaluate_s2_semi_cold_start(
    *,
    full_df: pd.DataFrame,
    train_drugs: set[str],
    test_drugs: set[str],
    winner_name: ModelName,
    winner_model: DdiClassifier,
    extractor: DdiPairFeatureExtractor,
    kernel_featurizer: ChemicalKernelFeaturizer,
    major_threshold: float,
    moderate_threshold: float,
) -> dict[str, Any] | None:
    """Measure real-world S2 generalization (1 known cabinet drug + 1 unseen scaffold)."""
    s2_mask = (full_df["salt_a"].isin(train_drugs) & full_df["salt_b"].isin(test_drugs)) | (
        full_df["salt_b"].isin(train_drugs) & full_df["salt_a"].isin(test_drugs)
    )
    s2_df = full_df.loc[s2_mask].reset_index(drop=True)
    if len(s2_df) < 20:
        return None
    if len(s2_df) > 20_000:
        s2_df = s2_df.sample(n=20_000, random_state=42).reset_index(drop=True)

    s2_pairs = list(zip(s2_df["smiles_a"], s2_df["smiles_b"], strict=True))
    y_s2 = _encode_labels(s2_df)

    if isinstance(winner_model, EnsembleDdiModel):
        x_s2, _ = extractor.extract_batch(s2_pairs)
        ma_s2, mb_s2, sim_s2, _ = extractor.extract_molecule_pairs_batch(s2_pairs)
        k_s2 = kernel_featurizer.transform_pairs(s2_pairs)
        probs = winner_model.predict_proba_full(x_s2, ma_s2, mb_s2, sim_s2, kernel_features=k_s2)
    elif isinstance(winner_model, OrdinalLightGbmDdiModel) or winner_name in {
        "kernel_lgbm",
        "kernel_mlp",
    }:
        k_s2 = kernel_featurizer.transform_pairs(s2_pairs)
        probs = winner_model.predict_proba(k_s2)
    elif isinstance(winner_model, (SiameseDdiModel, SymmetrizedLightGbmDdiModel)):
        ma_s2, mb_s2, sim_s2, _ = extractor.extract_molecule_pairs_batch(s2_pairs)
        probs = winner_model.predict_proba_molecule_pairs(ma_s2, mb_s2, sim_s2)
    else:
        x_s2, _ = extractor.extract_batch(s2_pairs)
        probs = winner_model.predict_proba(x_s2)

    s2_metrics = evaluate_predictions(
        model_name=winner_name,
        split="test",
        y_true=y_s2,
        probs=probs,
        major_threshold=major_threshold,
        moderate_threshold=moderate_threshold,
    )
    return s2_metrics.model_dump(mode="json")


def train_and_evaluate(
    *,
    dataset_path: Path,
    artifact_output_path: Path,
    mlflow_tracking_uri: str = "sqlite:///mlruns/mlflow.db",
    experiment_name: str = "pillscope-ddi-severity",
    feature_config: DdiFeatureConfig | None = None,
    seed: int = 42,
    torch_epochs: int = 35,
    holdout_exclude_path: Path | None = None,
    ddinter_raw_dir: Path | None = None,
) -> TrainingComparisonResult:
    df = _load_prepared_dataframe(dataset_path)
    pinned_drugs, pinned_scaffolds = _load_holdout_exclusions(holdout_exclude_path)
    train_df, val_df, test_df, split_summary = scaffold_drug_disjoint_split(
        df,
        seed=seed,
        pinned_test_drugs=pinned_drugs or None,
        pinned_test_scaffolds=pinned_scaffolds or None,
    )

    if train_df.empty or val_df.empty or test_df.empty:
        raise ValueError(
            f"Disjoint split produced an empty partition: {split_summary.model_dump()}"
        )

    cfg = feature_config or DdiFeatureConfig()
    extractor = DdiPairFeatureExtractor(cfg)

    resolved_raw_dir = ddinter_raw_dir
    if resolved_raw_dir is None and len(df) > 1000:
        default_raw = Path("data/raw/ddinter")
        if default_raw.exists():
            resolved_raw_dir = default_raw

    train_pairs = list(zip(train_df["smiles_a"], train_df["smiles_b"], strict=True))
    train_scaffolds_pairs = list(zip(train_df["scaffold_a"], train_df["scaffold_b"], strict=True))
    val_pairs = list(zip(val_df["smiles_a"], val_df["smiles_b"], strict=True))
    test_pairs = list(zip(test_df["smiles_a"], test_df["smiles_b"], strict=True))

    x_train, _ = extractor.extract_batch(train_pairs)
    x_val, _ = extractor.extract_batch(val_pairs)
    x_test, _ = extractor.extract_batch(test_pairs)

    mol_a_tr, mol_b_tr, sim_tr, _ = extractor.extract_molecule_pairs_batch(train_pairs)
    mol_a_va, mol_b_va, sim_va, _ = extractor.extract_molecule_pairs_batch(val_pairs)
    mol_a_te, mol_b_te, sim_te, _ = extractor.extract_molecule_pairs_batch(test_pairs)

    kernel_featurizer = ChemicalKernelFeaturizer(extractor=extractor).fit(
        train_df, ddinter_raw_dir=resolved_raw_dir
    )
    k_train = kernel_featurizer.transform_pairs(train_pairs, pair_scaffolds=train_scaffolds_pairs)
    k_val = kernel_featurizer.transform_pairs(val_pairs)
    k_test = kernel_featurizer.transform_pairs(test_pairs)

    y_train = _encode_labels(train_df)
    y_val = _encode_labels(val_df)
    y_test = _encode_labels(test_df)

    deg_weights = _compute_drug_balanced_weights(train_df)
    aux_a_tr, aux_b_tr = _compute_train_drug_aux_profiles(train_df, y_train)

    mlflow.set_tracking_uri(_prepare_mlflow_tracking_uri(mlflow_tracking_uri))
    mlflow.set_experiment(experiment_name)

    base_specs: list[tuple[ModelName, BaseDdiModel, str]] = [
        ("lightgbm", LightGbmDdiModel(seed=seed), "pair"),
        ("sym_lightgbm", SymmetrizedLightGbmDdiModel(seed=seed), "mol_pair"),
        (
            "torch_mlp",
            TorchMlpDdiModel(
                continuous_start=extractor.continuous_feature_start,
                epochs=torch_epochs,
                seed=seed,
            ),
            "pair",
        ),
        (
            "siamese_nn",
            SiameseDdiModel(
                single_mol_continuous_start=extractor.single_mol_continuous_start,
                epochs=torch_epochs,
                seed=seed,
            ),
            "mol_pair",
        ),
        ("ordinal_kernel_lgbm", OrdinalLightGbmDdiModel(seed=seed), "kernel"),
        (
            "kernel_lgbm",
            LightGbmDdiModel(
                n_estimators=900,
                learning_rate=0.025,
                num_leaves=23,
                max_depth=6,
                min_child_samples=120,
                colsample_bytree=0.45,
                extra_trees=True,
                use_class_weights=True,
                seed=seed + 11,
            ),
            "kernel",
        ),
        (
            "kernel_mlp",
            TorchMlpDdiModel(
                continuous_start=0,
                hidden_dims=(192, 96),
                dropout=0.35,
                input_dropout=0.15,
                epochs=torch_epochs,
                batch_size=512,
                seed=seed + 23,
            ),
            "kernel",
        ),
    ]

    trained_models: dict[ModelName, DdiClassifier] = {}
    val_probs_map: dict[str, NDArray[np.float32]] = {}
    val_metrics_map: dict[str, ModelMetrics] = {}
    test_metrics_map: dict[str, ModelMetrics] = {}
    thresholds_map: dict[str, tuple[float, float]] = {}

    with mlflow.start_run(run_name=f"ddi-comparison-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}"):
        mlflow.log_params(
            {
                "dataset_path": str(dataset_path),
                "total_rows": len(df),
                "seed": seed,
                "kernel_feature_dim": kernel_featurizer.feature_dim,
                "holdout_exclude_path": str(holdout_exclude_path) if holdout_exclude_path else "",
            }
        )

        for name, model, space in base_specs:
            if space == "mol_pair" and isinstance(model, SymmetrizedLightGbmDdiModel):
                train_meta = model.fit_molecule_pairs(
                    mol_a_tr,
                    mol_b_tr,
                    sim_tr,
                    y_train,
                    mol_a_va,
                    mol_b_va,
                    sim_va,
                    y_val,
                    sample_weight_extra=deg_weights,
                )
                val_probs = model.predict_proba_molecule_pairs(mol_a_va, mol_b_va, sim_va)
                test_probs = model.predict_proba_molecule_pairs(mol_a_te, mol_b_te, sim_te)
            elif space == "mol_pair" and isinstance(model, SiameseDdiModel):
                train_meta = model.fit_molecule_pairs(
                    mol_a_tr,
                    mol_b_tr,
                    sim_tr,
                    y_train,
                    mol_a_va,
                    mol_b_va,
                    sim_va,
                    y_val,
                    sample_weight_extra=deg_weights,
                    aux_targets_a=aux_a_tr,
                    aux_targets_b=aux_b_tr,
                )
                val_probs = model.predict_proba_molecule_pairs(mol_a_va, mol_b_va, sim_va)
                test_probs = model.predict_proba_molecule_pairs(mol_a_te, mol_b_te, sim_te)
            elif space == "kernel":
                assert isinstance(
                    model, (OrdinalLightGbmDdiModel, LightGbmDdiModel, TorchMlpDdiModel)
                )
                train_meta = model.fit(k_train, y_train, k_val, y_val)
                val_probs = model.predict_proba(k_val)
                test_probs = model.predict_proba(k_test)
            else:
                assert isinstance(model, (LightGbmDdiModel, TorchMlpDdiModel))
                train_meta = model.fit(
                    x_train, y_train, x_val, y_val, sample_weight_extra=deg_weights
                )
                val_probs = model.predict_proba(x_val)
                test_probs = model.predict_proba(x_test)

            major_threshold, moderate_threshold = tune_safety_thresholds(y_val, val_probs)
            val_metrics = evaluate_predictions(
                model_name=name,
                split="val",
                y_true=y_val,
                probs=val_probs,
                major_threshold=major_threshold,
                moderate_threshold=moderate_threshold,
            )
            test_metrics = evaluate_predictions(
                model_name=name,
                split="test",
                y_true=y_test,
                probs=test_probs,
                major_threshold=major_threshold,
                moderate_threshold=moderate_threshold,
            )

            _log_model_run_to_mlflow(
                model_name=name,
                feature_config=cfg,
                split_summary=split_summary,
                train_meta=train_meta,
                val_metrics=val_metrics,
                test_metrics=test_metrics,
            )

            trained_models[name] = model
            val_probs_map[name] = val_probs
            val_metrics_map[name] = val_metrics
            test_metrics_map[name] = test_metrics
            thresholds_map[name] = (major_threshold, moderate_threshold)

        # Build calibrated multi-architecture ensemble from the top-4 models on val
        ranked_specs = sorted(
            base_specs,
            key=lambda spec: _selection_score(val_metrics_map[spec[0]]),
            reverse=True,
        )[:4]
        ensemble_members: list[tuple[str, BaseDdiModel, NDArray[np.float32], str]] = [
            (name, model, val_probs_map[name], space) for name, model, space in ranked_specs
        ]
        ensemble_model = EnsembleDdiModel.fit_from_val_predictions(ensemble_members, y_val)
        ens_val_probs = ensemble_model.predict_proba_full(
            x_val, mol_a_va, mol_b_va, sim_va, kernel_features=k_val
        )
        ens_test_probs = ensemble_model.predict_proba_full(
            x_test, mol_a_te, mol_b_te, sim_te, kernel_features=k_test
        )
        ens_major_t, ens_mod_t = tune_safety_thresholds(y_val, ens_val_probs)
        ens_val_metrics = evaluate_predictions(
            model_name="ensemble",
            split="val",
            y_true=y_val,
            probs=ens_val_probs,
            major_threshold=ens_major_t,
            moderate_threshold=ens_mod_t,
        )
        ens_test_metrics = evaluate_predictions(
            model_name="ensemble",
            split="test",
            y_true=y_test,
            probs=ens_test_probs,
            major_threshold=ens_major_t,
            moderate_threshold=ens_mod_t,
        )
        _log_model_run_to_mlflow(
            model_name="ensemble",
            feature_config=cfg,
            split_summary=split_summary,
            train_meta={"member_weights": ensemble_model.member_weights},
            val_metrics=ens_val_metrics,
            test_metrics=ens_test_metrics,
        )
        trained_models["ensemble"] = ensemble_model
        val_metrics_map["ensemble"] = ens_val_metrics
        test_metrics_map["ensemble"] = ens_test_metrics
        thresholds_map["ensemble"] = (ens_major_t, ens_mod_t)

        winner_name: ModelName = max(
            trained_models.keys(),
            key=lambda m: _selection_score(val_metrics_map[m]),
        )
        winner_model = trained_models[winner_name]
        winner_major_t, winner_mod_t = thresholds_map[winner_name]

        train_drugs_set = set(train_df["salt_a"]).union(set(train_df["salt_b"]))
        test_drugs_set = set(test_df["salt_a"]).union(set(test_df["salt_b"]))
        train_drugs = sorted(train_drugs_set)
        train_scaffolds = sorted(set(train_df["scaffold_a"]).union(set(train_df["scaffold_b"])))
        now_utc = datetime.now(UTC)
        manifest = ArtifactManifest(
            model_name=winner_name,
            model_version=f"{winner_name}-{now_utc.strftime('%Y%m%dT%H%M%SZ')}",
            created_at_utc=now_utc.isoformat(),
            feature_config=cfg,
            major_threshold=winner_major_t,
            moderate_threshold=winner_mod_t,
            val_metrics=val_metrics_map[winner_name],
            test_metrics=test_metrics_map[winner_name],
            split_summary=split_summary,
            train_drugs=train_drugs,
            train_scaffolds=train_scaffolds,
        )

        needs_kernel = winner_name in {
            "ensemble",
            "ordinal_kernel_lgbm",
            "kernel_lgbm",
            "kernel_mlp",
        }
        save_ddi_artifact(
            artifact_output_path,
            manifest,
            winner_model,
            kernel_featurizer=kernel_featurizer if needs_kernel else None,
        )

        s2_metrics = _evaluate_s2_semi_cold_start(
            full_df=df,
            train_drugs=train_drugs_set,
            test_drugs=test_drugs_set,
            winner_name=winner_name,
            winner_model=winner_model,
            extractor=extractor,
            kernel_featurizer=kernel_featurizer,
            major_threshold=winner_major_t,
            moderate_threshold=winner_mod_t,
        )

        report_path = artifact_output_path.with_suffix(".report.json")
        report_payload: dict[str, Any] = {
            "winner": winner_name,
            "artifact_path": str(artifact_output_path),
            "ensemble_weights": ensemble_model.member_weights,
            "split_summary": split_summary.model_dump(mode="json"),
            "val_metrics": {k: v.model_dump(mode="json") for k, v in val_metrics_map.items()},
            "test_metrics": {k: v.model_dump(mode="json") for k, v in test_metrics_map.items()},
            "s2_semi_cold_start_test_metrics": s2_metrics,
        }
        report_path.write_text(json.dumps(report_payload, indent=2), encoding="utf-8")

        mlflow.log_param("winner_model", winner_name)
        mlflow.log_artifact(str(report_path), artifact_path="evaluation")
        mlflow.log_artifact(str(artifact_output_path), artifact_path="model_bundle")

    logger.info(
        "ddi_training_complete",
        winner=winner_name,
        artifact_path=str(artifact_output_path),
        val_roc_auc=val_metrics_map[winner_name].roc_auc_ovr,
        test_roc_auc=test_metrics_map[winner_name].roc_auc_ovr,
        val_major_pr_auc=val_metrics_map[winner_name].major_pr_auc,
        test_major_pr_auc=test_metrics_map[winner_name].major_pr_auc,
        test_macro_f1=test_metrics_map[winner_name].macro_f1,
        s2_roc_auc=(s2_metrics["roc_auc_ovr"] if s2_metrics else None),
        drug_overlap=split_summary.drug_overlap_count,
        scaffold_overlap=split_summary.scaffold_overlap_count,
    )

    return TrainingComparisonResult(
        winner_name=winner_name,
        artifact_path=artifact_output_path,
        manifest=manifest,
        all_val_metrics=val_metrics_map,
        all_test_metrics=test_metrics_map,
    )


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Train & compare Chemical-Kernel Ordinal/Multiclass LightGBM, Symmetrized LightGBM, "
            "PyTorch MLP, Siamese Molecular NN, and Calibrated Ensemble for pairwise DDI severity."
        )
    )
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument(
        "--artifact-output",
        type=Path,
        default=Path("ml/artifacts/ddi_ensemble.joblib"),
    )
    parser.add_argument("--mlflow-uri", type=str, default="sqlite:///mlruns/mlflow.db")
    parser.add_argument("--experiment", type=str, default="pillscope-ddi-severity")
    parser.add_argument("--fp-bits", type=int, default=1024)
    parser.add_argument("--fcfp-bits", type=int, default=512)
    parser.add_argument("--fp-radius", type=int, default=2)
    parser.add_argument("--torch-epochs", type=int, default=35)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument(
        "--holdout-exclude",
        type=Path,
        default=None,
        help="Optional holdout JSON whose drugs & scaffolds are pinned out of train.",
    )
    parser.add_argument(
        "--ddinter-raw-dir",
        type=Path,
        default=None,
        help="Optional DDInter raw CSV directory for training-only UNKNOWN mask and ATC profiles.",
    )
    return parser


def main() -> None:
    args = _build_arg_parser().parse_args()
    result = train_and_evaluate(
        dataset_path=args.dataset,
        artifact_output_path=args.artifact_output,
        mlflow_tracking_uri=args.mlflow_uri,
        experiment_name=args.experiment,
        feature_config=DdiFeatureConfig(
            fp_radius=args.fp_radius,
            fp_bits=args.fp_bits,
            fcfp_bits=args.fcfp_bits,
        ),
        seed=args.seed,
        torch_epochs=args.torch_epochs,
        holdout_exclude_path=args.holdout_exclude,
        ddinter_raw_dir=args.ddinter_raw_dir,
    )
    print(
        json.dumps(
            {
                "winner": result.winner_name,
                "artifact_path": str(result.artifact_path),
                "split_summary": result.manifest.split_summary.model_dump(mode="json"),
                "val_metrics": {
                    k: v.model_dump(mode="json") for k, v in result.all_val_metrics.items()
                },
                "test_metrics": {
                    k: v.model_dump(mode="json") for k, v in result.all_test_metrics.items()
                },
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
