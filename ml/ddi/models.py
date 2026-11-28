from collections.abc import Sequence
from typing import Any

import lightgbm as lgb
import numpy as np
import torch
import torch.nn.functional as F
from numpy.typing import NDArray
from scipy.optimize import minimize
from sklearn.preprocessing import StandardScaler
from torch import nn
from torch.utils.data import DataLoader, TensorDataset

from ml.ddi.schemas import LABEL_TO_INDEX, SEVERITY_LABELS

FloatArray = NDArray[np.float32]
IntArray = NDArray[np.int64]

NUM_CLASSES = len(SEVERITY_LABELS)
MAJOR_CLASS_INDEX = LABEL_TO_INDEX["MAJOR"]
MODERATE_CLASS_INDEX = LABEL_TO_INDEX["MODERATE"]


def apply_safety_thresholds(
    probs: NDArray[np.float32],
    major_threshold: float,
    moderate_threshold: float,
) -> NDArray[np.int64]:
    preds = np.argmax(probs, axis=1).astype(np.int64)
    moderate_mask = (probs[:, MODERATE_CLASS_INDEX] >= moderate_threshold) & (
        preds < MODERATE_CLASS_INDEX
    )
    preds[moderate_mask] = MODERATE_CLASS_INDEX
    major_mask = probs[:, MAJOR_CLASS_INDEX] >= major_threshold
    preds[major_mask] = MAJOR_CLASS_INDEX
    return preds


def _compute_class_weights(
    y: IntArray,
    *,
    power: float = 0.45,
    major_boost: float = 1.25,
) -> dict[int, float]:
    counts = np.bincount(y, minlength=NUM_CLASSES).astype(np.float64)
    present = counts > 0
    total = float(len(y))
    n_present = int(np.sum(present))
    weights: dict[int, float] = {}
    for cls_idx in range(NUM_CLASSES):
        if counts[cls_idx] > 0:
            raw = total / (max(n_present, 1) * counts[cls_idx])
            w = float(np.clip(raw**power, 0.5, 4.0))
            if cls_idx == MAJOR_CLASS_INDEX:
                w *= major_boost
            weights[cls_idx] = float(w)
        else:
            weights[cls_idx] = 1.0
    return weights


def _expand_probabilities(raw_probs: NDArray[np.float64], classes: NDArray[np.int64]) -> FloatArray:
    expanded = np.zeros((raw_probs.shape[0], NUM_CLASSES), dtype=np.float32)
    for col_idx, cls_id in enumerate(classes):
        expanded[:, int(cls_id)] = raw_probs[:, col_idx].astype(np.float32)
    row_sums = expanded.sum(axis=1, keepdims=True)
    row_sums = np.where(row_sums > 0, row_sums, 1.0)
    return (expanded / row_sums).astype(np.float32)


def _softmax_np(logits: NDArray[np.float64]) -> FloatArray:
    shifted = logits - np.max(logits, axis=1, keepdims=True)
    exps = np.exp(np.clip(shifted, -50.0, 50.0))
    sums = np.sum(exps, axis=1, keepdims=True)
    return (exps / np.where(sums > 0, sums, 1.0)).astype(np.float32)


def _probs_to_log_probs(probs: FloatArray) -> NDArray[np.float64]:
    clipped = np.clip(probs.astype(np.float64), 1e-6, 1.0)
    clipped = clipped / np.sum(clipped, axis=1, keepdims=True)
    return np.log(clipped)


def _fit_temperature_calibration(
    probs: FloatArray,
    y_true: IntArray,
) -> tuple[float, list[float]]:
    if len(y_true) < 40 or len(np.unique(y_true)) < 2:
        return 1.0, [0.0] * NUM_CLASSES

    # Pure 1-parameter temperature scaling preserves exact class rankings and avoids
    # crushing minority classes (like NONE/MINOR) when val class prevalence is skewed.
    log_p = _probs_to_log_probs(probs)

    def temp_only_loss(params: NDArray[np.float64]) -> float:
        temp = float(np.exp(np.clip(params[0], -0.7, 1.4)))
        logits = log_p / temp
        shifted = logits - np.max(logits, axis=1, keepdims=True)
        lse = np.log(np.sum(np.exp(shifted), axis=1))
        return float(np.mean(lse - shifted[np.arange(len(y_true)), y_true]))

    res = minimize(
        temp_only_loss,
        x0=np.zeros(1, dtype=np.float64),
        method="L-BFGS-B",
        bounds=[(-0.7, 1.4)],
    )
    if res.success:
        return round(float(np.exp(np.clip(res.x[0], -0.7, 1.4))), 6), [0.0] * NUM_CLASSES
    return 1.0, [0.0] * NUM_CLASSES


def _apply_calibration(
    probs: FloatArray,
    temperature: float,
    bias: list[float],
) -> FloatArray:
    if abs(temperature - 1.0) < 1e-6 and all(abs(b) < 1e-6 for b in bias):
        return probs
    log_p = _probs_to_log_probs(probs)
    bias_arr = np.asarray(bias, dtype=np.float64)
    logits = (log_p / max(temperature, 1e-3)) + bias_arr[None, :]
    return _softmax_np(logits)


class LightGbmDdiModel:
    model_name = "lightgbm"
    accepts_molecule_pairs = False

    def __init__(
        self,
        *,
        n_estimators: int = 900,
        learning_rate: float = 0.03,
        num_leaves: int = 31,
        max_depth: int = 8,
        min_child_samples: int = 40,
        subsample: float = 0.80,
        colsample_bytree: float = 0.30,
        extra_trees: bool = True,
        use_class_weights: bool = True,
        seed: int = 42,
    ) -> None:
        self._use_class_weights = use_class_weights
        self._params: dict[str, Any] = {
            "n_estimators": n_estimators,
            "learning_rate": learning_rate,
            "num_leaves": num_leaves,
            "max_depth": max_depth,
            "min_child_samples": min_child_samples,
            "subsample": subsample,
            "subsample_freq": 1,
            "colsample_bytree": colsample_bytree,
            "extra_trees": extra_trees,
            "reg_alpha": 2.0,
            "reg_lambda": 10.0,
            "random_state": seed,
            "n_jobs": -1,
            "verbose": -1,
        }
        self._booster: lgb.Booster | None = None
        self._classes: NDArray[np.int64] = np.arange(NUM_CLASSES, dtype=np.int64)
        self._temperature: float = 1.0
        self._calib_bias: list[float] = [0.0] * NUM_CLASSES

    def fit(
        self,
        x_train: FloatArray,
        y_train: IntArray,
        x_val: FloatArray,
        y_val: IntArray,
        sample_weight_extra: FloatArray | None = None,
    ) -> dict[str, Any]:
        present_classes = np.unique(y_train).astype(np.int64)
        self._classes = present_classes
        remap = {int(c): idx for idx, c in enumerate(present_classes)}
        y_train_mapped = np.asarray([remap[int(v)] for v in y_train], dtype=np.int64)

        if self._use_class_weights:
            class_weights = _compute_class_weights(y_train)
            sample_weight = np.asarray([class_weights[int(v)] for v in y_train], dtype=np.float32)
        else:
            sample_weight = np.ones((len(y_train),), dtype=np.float32)
        if sample_weight_extra is not None:
            sample_weight = (sample_weight * sample_weight_extra).astype(np.float32)

        num_present = len(present_classes)
        objective = "binary" if num_present == 2 else "multiclass"
        adaptive_mcs = (
            max(self._params["min_child_samples"], len(y_train) // 500)
            if len(y_train) >= 2000
            else min(self._params["min_child_samples"], max(2, len(y_train) // 10))
        )
        clf_params: dict[str, Any] = {
            **self._params,
            "objective": objective,
            "min_child_samples": int(adaptive_mcs),
        }
        if num_present > 2:
            clf_params["num_class"] = num_present

        classifier = lgb.LGBMClassifier(**clf_params)
        val_mask = np.isin(y_val, present_classes)
        if np.any(val_mask):
            y_val_mapped = np.asarray([remap[int(v)] for v in y_val[val_mask]], dtype=np.int64)
            classifier.fit(
                x_train,
                y_train_mapped,
                sample_weight=sample_weight,
                eval_X=x_val[val_mask],
                eval_y=y_val_mapped,
                callbacks=[lgb.early_stopping(stopping_rounds=50, verbose=False)],
            )
        else:
            classifier.fit(x_train, y_train_mapped, sample_weight=sample_weight)

        self._booster = classifier.booster_
        raw_val_probs = self._predict_raw_proba(x_val)
        self._temperature, self._calib_bias = _fit_temperature_calibration(raw_val_probs, y_val)
        return {
            **self._params,
            "effective_min_child_samples": int(adaptive_mcs),
            "best_iteration": int(classifier.best_iteration_ or self._params["n_estimators"]),
            "calib_temperature": self._temperature,
        }

    def _predict_raw_proba(self, x: FloatArray) -> FloatArray:
        if self._booster is None:
            raise RuntimeError("LightGbmDdiModel has not been fitted or loaded.")
        raw = np.asarray(self._booster.predict(x), dtype=np.float64)
        if raw.ndim == 1:
            raw = np.stack([1.0 - raw, raw], axis=1)
        return _expand_probabilities(raw, self._classes)

    def predict_proba(self, x: FloatArray) -> FloatArray:
        raw_probs = self._predict_raw_proba(x)
        return _apply_calibration(raw_probs, self._temperature, self._calib_bias)

    def to_payload(self) -> dict[str, Any]:
        if self._booster is None:
            raise RuntimeError("Cannot serialize unfitted LightGbmDdiModel.")
        return {
            "booster_str": self._booster.model_to_string(),
            "classes": self._classes.tolist(),
            "params": self._params,
            "temperature": self._temperature,
            "calib_bias": self._calib_bias,
        }

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "LightGbmDdiModel":
        params = payload["params"]
        instance = cls(
            n_estimators=int(params["n_estimators"]),
            learning_rate=float(params["learning_rate"]),
            num_leaves=int(params["num_leaves"]),
            max_depth=int(params.get("max_depth", 8)),
            min_child_samples=int(params["min_child_samples"]),
            subsample=float(params["subsample"]),
            colsample_bytree=float(params["colsample_bytree"]),
            extra_trees=bool(params.get("extra_trees", False)),
            seed=int(params["random_state"]),
        )
        instance._booster = lgb.Booster(model_str=str(payload["booster_str"]))
        instance._classes = np.asarray(payload["classes"], dtype=np.int64)
        instance._temperature = float(payload.get("temperature", 1.0))
        instance._calib_bias = [float(v) for v in payload.get("calib_bias", [0.0] * NUM_CLASSES)]
        return instance


class SymmetrizedLightGbmDdiModel:
    """LightGBM on ordered [mol_a, mol_b, sim] with (A,B)+(B,A) augmentation and averaging."""

    model_name = "sym_lightgbm"
    accepts_molecule_pairs = True

    def __init__(
        self,
        *,
        n_estimators: int = 900,
        learning_rate: float = 0.03,
        num_leaves: int = 31,
        max_depth: int = 8,
        min_child_samples: int = 50,
        subsample: float = 0.80,
        colsample_bytree: float = 0.25,
        extra_trees: bool = True,
        seed: int = 42,
    ) -> None:
        self._params: dict[str, Any] = {
            "n_estimators": n_estimators,
            "learning_rate": learning_rate,
            "num_leaves": num_leaves,
            "max_depth": max_depth,
            "min_child_samples": min_child_samples,
            "subsample": subsample,
            "subsample_freq": 1,
            "colsample_bytree": colsample_bytree,
            "extra_trees": extra_trees,
            "reg_alpha": 2.0,
            "reg_lambda": 12.0,
            "random_state": seed,
            "n_jobs": -1,
            "verbose": -1,
        }
        self._booster: lgb.Booster | None = None
        self._classes: NDArray[np.int64] = np.arange(NUM_CLASSES, dtype=np.int64)
        self._temperature: float = 1.0
        self._calib_bias: list[float] = [0.0] * NUM_CLASSES

    @staticmethod
    def _concat_ordered(mol_a: FloatArray, mol_b: FloatArray, sim: FloatArray) -> FloatArray:
        return np.concatenate([mol_a, mol_b, sim], axis=1).astype(np.float32, copy=False)

    def fit_molecule_pairs(
        self,
        mol_a_train: FloatArray,
        mol_b_train: FloatArray,
        sim_train: FloatArray,
        y_train: IntArray,
        mol_a_val: FloatArray,
        mol_b_val: FloatArray,
        sim_val: FloatArray,
        y_val: IntArray,
        sample_weight_extra: FloatArray | None = None,
    ) -> dict[str, Any]:
        present_classes = np.unique(y_train).astype(np.int64)
        self._classes = present_classes
        remap = {int(c): idx for idx, c in enumerate(present_classes)}

        x_tr_ab = self._concat_ordered(mol_a_train, mol_b_train, sim_train)
        x_tr_ba = self._concat_ordered(mol_b_train, mol_a_train, sim_train)
        x_tr = np.concatenate([x_tr_ab, x_tr_ba], axis=0)
        y_tr_full = np.concatenate([y_train, y_train], axis=0)
        y_tr_mapped = np.asarray([remap[int(v)] for v in y_tr_full], dtype=np.int64)

        class_weights = _compute_class_weights(y_train)
        sw_base = np.asarray([class_weights[int(v)] for v in y_train], dtype=np.float32)
        if sample_weight_extra is not None:
            sw_base = (sw_base * sample_weight_extra).astype(np.float32)
        sample_weight = np.concatenate([sw_base, sw_base], axis=0)

        num_present = len(present_classes)
        objective = "binary" if num_present == 2 else "multiclass"
        adaptive_mcs = (
            max(self._params["min_child_samples"], len(y_tr_full) // 800)
            if len(y_tr_full) >= 4000
            else min(self._params["min_child_samples"], max(2, len(y_tr_full) // 12))
        )
        clf_params: dict[str, Any] = {
            **self._params,
            "objective": objective,
            "min_child_samples": int(adaptive_mcs),
        }
        if num_present > 2:
            clf_params["num_class"] = num_present

        classifier = lgb.LGBMClassifier(**clf_params)
        val_mask = np.isin(y_val, present_classes)
        if np.any(val_mask):
            x_va = self._concat_ordered(mol_a_val[val_mask], mol_b_val[val_mask], sim_val[val_mask])
            y_va_mapped = np.asarray([remap[int(v)] for v in y_val[val_mask]], dtype=np.int64)
            classifier.fit(
                x_tr,
                y_tr_mapped,
                sample_weight=sample_weight,
                eval_X=x_va,
                eval_y=y_va_mapped,
                callbacks=[lgb.early_stopping(stopping_rounds=50, verbose=False)],
            )
        else:
            classifier.fit(x_tr, y_tr_mapped, sample_weight=sample_weight)

        self._booster = classifier.booster_
        raw_val_probs = self._predict_raw_molecule_pairs(mol_a_val, mol_b_val, sim_val)
        self._temperature, self._calib_bias = _fit_temperature_calibration(raw_val_probs, y_val)
        return {
            **self._params,
            "effective_min_child_samples": int(adaptive_mcs),
            "best_iteration": int(classifier.best_iteration_ or self._params["n_estimators"]),
            "calib_temperature": self._temperature,
        }

    def _predict_raw_molecule_pairs(
        self,
        mol_a: FloatArray,
        mol_b: FloatArray,
        sim: FloatArray,
    ) -> FloatArray:
        if self._booster is None:
            raise RuntimeError("SymmetrizedLightGbmDdiModel has not been fitted or loaded.")
        x_ab = self._concat_ordered(mol_a, mol_b, sim)
        x_ba = self._concat_ordered(mol_b, mol_a, sim)
        raw_ab = np.asarray(self._booster.predict(x_ab), dtype=np.float64)
        raw_ba = np.asarray(self._booster.predict(x_ba), dtype=np.float64)
        if raw_ab.ndim == 1:
            raw_ab = np.stack([1.0 - raw_ab, raw_ab], axis=1)
            raw_ba = np.stack([1.0 - raw_ba, raw_ba], axis=1)
        p_ab = _expand_probabilities(raw_ab, self._classes)
        p_ba = _expand_probabilities(raw_ba, self._classes)
        return (0.5 * (p_ab + p_ba)).astype(np.float32)

    def predict_proba_molecule_pairs(
        self,
        mol_a: FloatArray,
        mol_b: FloatArray,
        sim: FloatArray,
    ) -> FloatArray:
        raw_probs = self._predict_raw_molecule_pairs(mol_a, mol_b, sim)
        return _apply_calibration(raw_probs, self._temperature, self._calib_bias)

    def predict_proba(self, x: FloatArray) -> FloatArray:
        raise NotImplementedError(
            "SymmetrizedLightGbmDdiModel requires predict_proba_molecule_pairs."
        )

    def to_payload(self) -> dict[str, Any]:
        if self._booster is None:
            raise RuntimeError("Cannot serialize unfitted SymmetrizedLightGbmDdiModel.")
        return {
            "booster_str": self._booster.model_to_string(),
            "classes": self._classes.tolist(),
            "params": self._params,
            "temperature": self._temperature,
            "calib_bias": self._calib_bias,
        }

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "SymmetrizedLightGbmDdiModel":
        params = payload["params"]
        instance = cls(
            n_estimators=int(params["n_estimators"]),
            learning_rate=float(params["learning_rate"]),
            num_leaves=int(params["num_leaves"]),
            max_depth=int(params.get("max_depth", 8)),
            min_child_samples=int(params["min_child_samples"]),
            subsample=float(params["subsample"]),
            colsample_bytree=float(params["colsample_bytree"]),
            extra_trees=bool(params.get("extra_trees", True)),
            seed=int(params["random_state"]),
        )
        instance._booster = lgb.Booster(model_str=str(payload["booster_str"]))
        instance._classes = np.asarray(payload["classes"], dtype=np.int64)
        instance._temperature = float(payload.get("temperature", 1.0))
        instance._calib_bias = [float(v) for v in payload.get("calib_bias", [0.0] * NUM_CLASSES)]
        return instance


class _DdiMlpNet(nn.Module):
    def __init__(
        self,
        input_dim: int,
        hidden_dims: tuple[int, int] = (256, 128),
        dropout: float = 0.35,
        input_dropout: float = 0.20,
        num_classes: int = NUM_CLASSES,
    ) -> None:
        super().__init__()
        self.in_drop = nn.Dropout(input_dropout)
        self.in_proj = nn.Sequential(
            nn.Linear(input_dim, hidden_dims[0]),
            nn.LayerNorm(hidden_dims[0]),
            nn.GELU(),
            nn.Dropout(dropout),
        )
        self.res_block = nn.Sequential(
            nn.Linear(hidden_dims[0], hidden_dims[0]),
            nn.LayerNorm(hidden_dims[0]),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(hidden_dims[0], hidden_dims[0]),
            nn.LayerNorm(hidden_dims[0]),
        )
        self.head = nn.Sequential(
            nn.GELU(),
            nn.Linear(hidden_dims[0], hidden_dims[1]),
            nn.LayerNorm(hidden_dims[1]),
            nn.GELU(),
            nn.Dropout(dropout * 0.75),
            nn.Linear(hidden_dims[1], num_classes),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        h = self.in_proj(self.in_drop(x))
        h = h + self.res_block(h)
        out: torch.Tensor = self.head(h)
        return out


class TorchMlpDdiModel:
    model_name = "torch_mlp"
    accepts_molecule_pairs = False

    def __init__(
        self,
        *,
        continuous_start: int,
        hidden_dims: tuple[int, int] = (256, 128),
        dropout: float = 0.38,
        input_dropout: float = 0.20,
        learning_rate: float = 1e-3,
        weight_decay: float = 3e-2,
        epochs: int = 35,
        batch_size: int = 256,
        patience: int = 8,
        seed: int = 42,
    ) -> None:
        self._continuous_start = continuous_start
        self._hidden_dims = hidden_dims
        self._dropout = dropout
        self._input_dropout = input_dropout
        self._learning_rate = learning_rate
        self._weight_decay = weight_decay
        self._epochs = epochs
        self._batch_size = batch_size
        self._patience = patience
        self._seed = seed
        self._device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        self._scaler = StandardScaler()
        self._input_dim: int | None = None
        self._net: _DdiMlpNet | None = None
        self._temperature: float = 1.0
        self._calib_bias: list[float] = [0.0] * NUM_CLASSES

    def _transform_features(self, x: FloatArray, *, fit_scaler: bool) -> FloatArray:
        out = x.astype(np.float32, copy=True)
        cont = np.nan_to_num(out[:, self._continuous_start :], nan=0.0, posinf=0.0, neginf=0.0)
        scaled = self._scaler.fit_transform(cont) if fit_scaler else self._scaler.transform(cont)
        out[:, self._continuous_start :] = np.clip(
            np.nan_to_num(scaled.astype(np.float32, copy=False), nan=0.0, posinf=0.0, neginf=0.0),
            -10.0,
            10.0,
        )
        return out

    def fit(
        self,
        x_train: FloatArray,
        y_train: IntArray,
        x_val: FloatArray,
        y_val: IntArray,
        sample_weight_extra: FloatArray | None = None,
    ) -> dict[str, Any]:
        torch.manual_seed(self._seed)
        np.random.seed(self._seed)

        x_train_scaled = self._transform_features(x_train, fit_scaler=True)
        x_val_scaled = self._transform_features(x_val, fit_scaler=False)

        self._input_dim = int(x_train_scaled.shape[1])
        net = _DdiMlpNet(
            input_dim=self._input_dim,
            hidden_dims=self._hidden_dims,
            dropout=self._dropout,
            input_dropout=self._input_dropout,
            num_classes=NUM_CLASSES,
        ).to(self._device)

        weights_dict = _compute_class_weights(y_train)
        weight_tensor = torch.tensor(
            [weights_dict[i] for i in range(NUM_CLASSES)],
            dtype=torch.float32,
            device=self._device,
        )
        criterion = nn.CrossEntropyLoss(
            weight=weight_tensor, label_smoothing=0.04, reduction="none"
        )
        val_criterion = nn.CrossEntropyLoss(weight=weight_tensor)
        optimizer = torch.optim.AdamW(
            net.parameters(),
            lr=self._learning_rate,
            weight_decay=self._weight_decay,
        )
        scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(
            optimizer, T_max=max(self._epochs, 1)
        )

        sw_arr = (
            sample_weight_extra.astype(np.float32)
            if sample_weight_extra is not None
            else np.ones((len(y_train),), dtype=np.float32)
        )
        eff_batch = (
            min(self._batch_size, max(16, len(y_train) // 4))
            if len(y_train) >= 64
            else len(y_train)
        )
        dataset = TensorDataset(
            torch.from_numpy(x_train_scaled),
            torch.from_numpy(y_train.astype(np.int64)),
            torch.from_numpy(sw_arr),
        )
        loader = DataLoader(dataset, batch_size=max(1, eff_batch), shuffle=True)

        x_val_t = torch.from_numpy(x_val_scaled).to(self._device)
        y_val_t = torch.from_numpy(y_val.astype(np.int64)).to(self._device)

        best_val_loss = float("inf")
        best_state: dict[str, torch.Tensor] | None = None
        best_epoch = 0
        no_improve = 0

        for epoch in range(1, self._epochs + 1):
            net.train()
            for xb, yb, wb in loader:
                xb = xb.to(self._device)
                yb = yb.to(self._device)
                wb = wb.to(self._device)
                optimizer.zero_grad()
                logits = net(xb)
                per_sample = criterion(logits, yb)
                loss = torch.mean(per_sample * wb)
                loss.backward()  # type: ignore[no-untyped-call]
                nn.utils.clip_grad_norm_(net.parameters(), max_norm=2.0)
                optimizer.step()
            scheduler.step()

            net.eval()
            with torch.no_grad():
                val_logits = net(x_val_t)
                val_loss = float(val_criterion(val_logits, y_val_t).item())

            if val_loss < best_val_loss - 1e-4:
                best_val_loss = val_loss
                best_epoch = epoch
                best_state = {k: v.detach().cpu().clone() for k, v in net.state_dict().items()}
                no_improve = 0
            else:
                no_improve += 1
                if no_improve >= self._patience:
                    break

        if best_state is not None:
            net.load_state_dict(best_state)
        net.eval()
        self._net = net
        raw_val_probs = self._predict_raw_proba(x_val)
        self._temperature, self._calib_bias = _fit_temperature_calibration(raw_val_probs, y_val)
        return {
            "hidden_dims": list(self._hidden_dims),
            "dropout": self._dropout,
            "learning_rate": self._learning_rate,
            "weight_decay": self._weight_decay,
            "epochs_configured": self._epochs,
            "best_epoch": best_epoch,
            "best_val_loss": round(best_val_loss, 6),
            "calib_temperature": self._temperature,
        }

    def _predict_raw_proba(self, x: FloatArray) -> FloatArray:
        if self._net is None:
            raise RuntimeError("TorchMlpDdiModel has not been fitted or loaded.")
        x_scaled = self._transform_features(x, fit_scaler=False)
        self._net.eval()
        chunks: list[FloatArray] = []
        with torch.no_grad():
            for start in range(0, len(x_scaled), 2048):
                tensor_x = torch.from_numpy(x_scaled[start : start + 2048]).to(self._device)
                logits = self._net(tensor_x)
                probs = torch.softmax(logits, dim=-1).cpu().numpy()
                chunks.append(np.asarray(probs, dtype=np.float32))
        return (
            np.concatenate(chunks, axis=0)
            if chunks
            else np.empty((0, NUM_CLASSES), dtype=np.float32)
        )

    def predict_proba(self, x: FloatArray) -> FloatArray:
        raw_probs = self._predict_raw_proba(x)
        return _apply_calibration(raw_probs, self._temperature, self._calib_bias)

    def to_payload(self) -> dict[str, Any]:
        if self._net is None or self._input_dim is None:
            raise RuntimeError("Cannot serialize unfitted TorchMlpDdiModel.")
        state_numpy = {k: v.detach().cpu().numpy() for k, v in self._net.state_dict().items()}
        return {
            "input_dim": self._input_dim,
            "continuous_start": self._continuous_start,
            "hidden_dims": list(self._hidden_dims),
            "dropout": self._dropout,
            "input_dropout": self._input_dropout,
            "scaler_mean": self._scaler.mean_.tolist(),
            "scaler_scale": self._scaler.scale_.tolist(),
            "scaler_var": self._scaler.var_.tolist(),
            "state_dict_numpy": state_numpy,
            "temperature": self._temperature,
            "calib_bias": self._calib_bias,
        }

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "TorchMlpDdiModel":
        hidden = payload["hidden_dims"]
        instance = cls(
            continuous_start=int(payload["continuous_start"]),
            hidden_dims=(int(hidden[0]), int(hidden[1])),
            dropout=float(payload["dropout"]),
            input_dropout=float(payload.get("input_dropout", 0.20)),
        )
        instance._input_dim = int(payload["input_dim"])
        instance._scaler.mean_ = np.asarray(payload["scaler_mean"], dtype=np.float64)
        instance._scaler.scale_ = np.asarray(payload["scaler_scale"], dtype=np.float64)
        instance._scaler.var_ = np.asarray(payload["scaler_var"], dtype=np.float64)
        instance._scaler.n_features_in_ = len(instance._scaler.mean_)

        net = _DdiMlpNet(
            input_dim=instance._input_dim,
            hidden_dims=instance._hidden_dims,
            dropout=instance._dropout,
            input_dropout=instance._input_dropout,
            num_classes=NUM_CLASSES,
        ).to(instance._device)
        state_tensors = {
            k: torch.from_numpy(np.asarray(v)) for k, v in payload["state_dict_numpy"].items()
        }
        net.load_state_dict(state_tensors)
        net.eval()
        instance._net = net
        instance._temperature = float(payload.get("temperature", 1.0))
        instance._calib_bias = [float(v) for v in payload.get("calib_bias", [0.0] * NUM_CLASSES)]
        return instance


class _SiameseDdiNet(nn.Module):
    """Shared molecular encoder + symmetric Hadamard/sum/diff head + aux drug risk head."""

    def __init__(
        self,
        fp_dim: int,
        desc_dim: int,
        sim_dim: int,
        embed_dim: int = 192,
        dropout: float = 0.35,
        fp_dropout: float = 0.35,
        num_classes: int = NUM_CLASSES,
    ) -> None:
        super().__init__()
        self.fp_dim = fp_dim
        self.fp_drop = nn.Dropout(fp_dropout)
        fp_out = (embed_dim * 2) // 3
        desc_out = embed_dim - fp_out
        self.fp_branch = nn.Sequential(
            nn.Linear(fp_dim, fp_out),
            nn.LayerNorm(fp_out),
            nn.GELU(),
            nn.Dropout(dropout),
        )
        self.desc_branch = nn.Sequential(
            nn.Linear(desc_dim, desc_out),
            nn.LayerNorm(desc_out),
            nn.GELU(),
            nn.Dropout(dropout * 0.6),
        )
        self.mol_encoder = nn.Sequential(
            nn.Linear(embed_dim, embed_dim),
            nn.LayerNorm(embed_dim),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(embed_dim, embed_dim),
            nn.LayerNorm(embed_dim),
        )
        self.aux_drug_head = nn.Linear(embed_dim, num_classes)

        pair_dim = (3 * embed_dim) + sim_dim
        self.pair_head = nn.Sequential(
            nn.Linear(pair_dim, 256),
            nn.LayerNorm(256),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(256, 128),
            nn.LayerNorm(128),
            nn.GELU(),
            nn.Dropout(dropout * 0.75),
            nn.Linear(128, num_classes),
        )

    def encode_molecule(self, mol: torch.Tensor) -> torch.Tensor:
        fp = self.fp_drop(mol[:, : self.fp_dim])
        desc = mol[:, self.fp_dim :]
        if self.training:
            desc = desc + (0.04 * torch.randn_like(desc))
        h = torch.cat([self.fp_branch(fp), self.desc_branch(desc)], dim=-1)
        z = F.gelu(h + self.mol_encoder(h))
        return z

    def forward(
        self,
        mol_a: torch.Tensor,
        mol_b: torch.Tensor,
        sim: torch.Tensor,
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        z_a = self.encode_molecule(mol_a)
        z_b = self.encode_molecule(mol_b)
        z_sum = z_a + z_b
        z_diff = torch.abs(z_a - z_b)
        z_prod = z_a * z_b
        pair_vec = torch.cat([z_sum, z_diff, z_prod, sim], dim=-1)
        logits: torch.Tensor = self.pair_head(pair_vec)
        aux_a: torch.Tensor = self.aux_drug_head(z_a)
        aux_b: torch.Tensor = self.aux_drug_head(z_b)
        return logits, aux_a, aux_b


class SiameseDdiModel:
    model_name = "siamese_nn"
    accepts_molecule_pairs = True

    def __init__(
        self,
        *,
        single_mol_continuous_start: int,
        embed_dim: int = 192,
        dropout: float = 0.35,
        fp_dropout: float = 0.35,
        learning_rate: float = 1e-3,
        weight_decay: float = 3e-2,
        aux_loss_weight: float = 0.25,
        epochs: int = 35,
        batch_size: int = 512,
        patience: int = 8,
        seed: int = 42,
    ) -> None:
        self._fp_dim = single_mol_continuous_start
        self._embed_dim = embed_dim
        self._dropout = dropout
        self._fp_dropout = fp_dropout
        self._learning_rate = learning_rate
        self._weight_decay = weight_decay
        self._aux_loss_weight = aux_loss_weight
        self._epochs = epochs
        self._batch_size = batch_size
        self._patience = patience
        self._seed = seed
        self._device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        self._desc_scaler = StandardScaler()
        self._sim_scaler = StandardScaler()
        self._desc_dim: int | None = None
        self._sim_dim: int | None = None
        self._net: _SiameseDdiNet | None = None
        self._temperature: float = 1.0
        self._calib_bias: list[float] = [0.0] * NUM_CLASSES

    def _transform_mols(
        self,
        mol_a: FloatArray,
        mol_b: FloatArray,
        sim: FloatArray,
        *,
        fit_scaler: bool,
    ) -> tuple[FloatArray, FloatArray, FloatArray]:
        a_out = mol_a.astype(np.float32, copy=True)
        b_out = mol_b.astype(np.float32, copy=True)
        desc_a = np.nan_to_num(a_out[:, self._fp_dim :], nan=0.0, posinf=0.0, neginf=0.0)
        desc_b = np.nan_to_num(b_out[:, self._fp_dim :], nan=0.0, posinf=0.0, neginf=0.0)
        if fit_scaler:
            combined_desc = np.concatenate([desc_a, desc_b], axis=0)
            self._desc_scaler.fit(combined_desc)
            sim_clean = np.nan_to_num(sim, nan=0.0, posinf=0.0, neginf=0.0)
            sim_scaled = self._sim_scaler.fit_transform(sim_clean)
        else:
            sim_clean = np.nan_to_num(sim, nan=0.0, posinf=0.0, neginf=0.0)
            sim_scaled = self._sim_scaler.transform(sim_clean)

        a_out[:, self._fp_dim :] = np.clip(
            np.nan_to_num(self._desc_scaler.transform(desc_a), nan=0.0, posinf=0.0, neginf=0.0),
            -10.0,
            10.0,
        ).astype(np.float32)
        b_out[:, self._fp_dim :] = np.clip(
            np.nan_to_num(self._desc_scaler.transform(desc_b), nan=0.0, posinf=0.0, neginf=0.0),
            -10.0,
            10.0,
        ).astype(np.float32)
        sim_out = np.clip(
            np.nan_to_num(sim_scaled, nan=0.0, posinf=0.0, neginf=0.0),
            -10.0,
            10.0,
        ).astype(np.float32)
        return a_out, b_out, sim_out

    def fit_molecule_pairs(
        self,
        mol_a_train: FloatArray,
        mol_b_train: FloatArray,
        sim_train: FloatArray,
        y_train: IntArray,
        mol_a_val: FloatArray,
        mol_b_val: FloatArray,
        sim_val: FloatArray,
        y_val: IntArray,
        sample_weight_extra: FloatArray | None = None,
        aux_targets_a: FloatArray | None = None,
        aux_targets_b: FloatArray | None = None,
    ) -> dict[str, Any]:
        torch.manual_seed(self._seed)
        np.random.seed(self._seed)

        a_tr, b_tr, s_tr = self._transform_mols(
            mol_a_train, mol_b_train, sim_train, fit_scaler=True
        )
        a_va, b_va, s_va = self._transform_mols(mol_a_val, mol_b_val, sim_val, fit_scaler=False)

        self._desc_dim = int(a_tr.shape[1] - self._fp_dim)
        self._sim_dim = int(s_tr.shape[1])

        net = _SiameseDdiNet(
            fp_dim=self._fp_dim,
            desc_dim=self._desc_dim,
            sim_dim=self._sim_dim,
            embed_dim=self._embed_dim,
            dropout=self._dropout,
            fp_dropout=self._fp_dropout,
            num_classes=NUM_CLASSES,
        ).to(self._device)

        weights_dict = _compute_class_weights(y_train)
        weight_tensor = torch.tensor(
            [weights_dict[i] for i in range(NUM_CLASSES)],
            dtype=torch.float32,
            device=self._device,
        )
        criterion = nn.CrossEntropyLoss(
            weight=weight_tensor, label_smoothing=0.04, reduction="none"
        )
        val_criterion = nn.CrossEntropyLoss(weight=weight_tensor)
        optimizer = torch.optim.AdamW(
            net.parameters(),
            lr=self._learning_rate,
            weight_decay=self._weight_decay,
        )
        scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(
            optimizer, T_max=max(self._epochs, 1)
        )

        sw_arr = (
            sample_weight_extra.astype(np.float32)
            if sample_weight_extra is not None
            else np.ones((len(y_train),), dtype=np.float32)
        )
        has_aux = aux_targets_a is not None and aux_targets_b is not None
        aux_a_arr = (
            aux_targets_a.astype(np.float32)
            if aux_targets_a is not None
            else np.zeros((len(y_train), NUM_CLASSES), dtype=np.float32)
        )
        aux_b_arr = (
            aux_targets_b.astype(np.float32)
            if aux_targets_b is not None
            else np.zeros((len(y_train), NUM_CLASSES), dtype=np.float32)
        )

        eff_batch = (
            min(self._batch_size, max(32, len(y_train) // 4))
            if len(y_train) >= 128
            else max(1, len(y_train))
        )
        dataset = TensorDataset(
            torch.from_numpy(a_tr),
            torch.from_numpy(b_tr),
            torch.from_numpy(s_tr),
            torch.from_numpy(y_train.astype(np.int64)),
            torch.from_numpy(sw_arr),
            torch.from_numpy(aux_a_arr),
            torch.from_numpy(aux_b_arr),
        )
        loader = DataLoader(dataset, batch_size=eff_batch, shuffle=True)

        a_va_t = torch.from_numpy(a_va).to(self._device)
        b_va_t = torch.from_numpy(b_va).to(self._device)
        s_va_t = torch.from_numpy(s_va).to(self._device)
        y_va_t = torch.from_numpy(y_val.astype(np.int64)).to(self._device)

        best_val_loss = float("inf")
        best_state: dict[str, torch.Tensor] | None = None
        best_epoch = 0
        no_improve = 0

        for epoch in range(1, self._epochs + 1):
            net.train()
            for ma, mb, sm, yb, wb, ta, tb in loader:
                ma = ma.to(self._device)
                mb = mb.to(self._device)
                sm = sm.to(self._device)
                yb = yb.to(self._device)
                wb = wb.to(self._device)
                optimizer.zero_grad()
                logits, aux_a_logits, aux_b_logits = net(ma, mb, sm)
                main_loss = torch.mean(criterion(logits, yb) * wb)
                if has_aux and self._aux_loss_weight > 0.0:
                    ta = ta.to(self._device)
                    tb = tb.to(self._device)
                    aux_loss_a = -torch.mean(
                        torch.sum(ta * F.log_softmax(aux_a_logits, dim=-1), dim=-1)
                    )
                    aux_loss_b = -torch.mean(
                        torch.sum(tb * F.log_softmax(aux_b_logits, dim=-1), dim=-1)
                    )
                    loss = main_loss + (0.5 * self._aux_loss_weight * (aux_loss_a + aux_loss_b))
                else:
                    loss = main_loss
                loss.backward()  # type: ignore[no-untyped-call]
                nn.utils.clip_grad_norm_(net.parameters(), max_norm=2.0)
                optimizer.step()
            scheduler.step()

            net.eval()
            with torch.no_grad():
                val_logits_list: list[torch.Tensor] = []
                for start in range(0, len(a_va_t), 2048):
                    v_log, _, _ = net(
                        a_va_t[start : start + 2048],
                        b_va_t[start : start + 2048],
                        s_va_t[start : start + 2048],
                    )
                    val_logits_list.append(v_log)
                val_logits = torch.cat(val_logits_list, dim=0)
                val_loss = float(val_criterion(val_logits, y_va_t).item())

            if val_loss < best_val_loss - 1e-4:
                best_val_loss = val_loss
                best_epoch = epoch
                best_state = {k: v.detach().cpu().clone() for k, v in net.state_dict().items()}
                no_improve = 0
            else:
                no_improve += 1
                if no_improve >= self._patience:
                    break

        if best_state is not None:
            net.load_state_dict(best_state)
        net.eval()
        self._net = net
        raw_val_probs = self._predict_raw_molecule_pairs(mol_a_val, mol_b_val, sim_val)
        self._temperature, self._calib_bias = _fit_temperature_calibration(raw_val_probs, y_val)
        return {
            "embed_dim": self._embed_dim,
            "dropout": self._dropout,
            "fp_dropout": self._fp_dropout,
            "learning_rate": self._learning_rate,
            "weight_decay": self._weight_decay,
            "aux_loss_weight": self._aux_loss_weight,
            "epochs_configured": self._epochs,
            "best_epoch": best_epoch,
            "best_val_loss": round(best_val_loss, 6),
            "calib_temperature": self._temperature,
        }

    def _predict_raw_molecule_pairs(
        self,
        mol_a: FloatArray,
        mol_b: FloatArray,
        sim: FloatArray,
    ) -> FloatArray:
        if self._net is None:
            raise RuntimeError("SiameseDdiModel has not been fitted or loaded.")
        a_sc, b_sc, s_sc = self._transform_mols(mol_a, mol_b, sim, fit_scaler=False)
        self._net.eval()
        chunks: list[FloatArray] = []
        with torch.no_grad():
            for start in range(0, len(a_sc), 2048):
                ma = torch.from_numpy(a_sc[start : start + 2048]).to(self._device)
                mb = torch.from_numpy(b_sc[start : start + 2048]).to(self._device)
                sm = torch.from_numpy(s_sc[start : start + 2048]).to(self._device)
                logits, _, _ = self._net(ma, mb, sm)
                probs = torch.softmax(logits, dim=-1).cpu().numpy()
                chunks.append(np.asarray(probs, dtype=np.float32))
        return (
            np.concatenate(chunks, axis=0)
            if chunks
            else np.empty((0, NUM_CLASSES), dtype=np.float32)
        )

    def predict_proba_molecule_pairs(
        self,
        mol_a: FloatArray,
        mol_b: FloatArray,
        sim: FloatArray,
    ) -> FloatArray:
        raw_probs = self._predict_raw_molecule_pairs(mol_a, mol_b, sim)
        return _apply_calibration(raw_probs, self._temperature, self._calib_bias)

    def predict_proba(self, x: FloatArray) -> FloatArray:
        raise NotImplementedError("SiameseDdiModel requires predict_proba_molecule_pairs.")

    def to_payload(self) -> dict[str, Any]:
        if self._net is None or self._desc_dim is None or self._sim_dim is None:
            raise RuntimeError("Cannot serialize unfitted SiameseDdiModel.")
        state_numpy = {k: v.detach().cpu().numpy() for k, v in self._net.state_dict().items()}
        return {
            "fp_dim": self._fp_dim,
            "desc_dim": self._desc_dim,
            "sim_dim": self._sim_dim,
            "embed_dim": self._embed_dim,
            "dropout": self._dropout,
            "fp_dropout": self._fp_dropout,
            "desc_scaler_mean": self._desc_scaler.mean_.tolist(),
            "desc_scaler_scale": self._desc_scaler.scale_.tolist(),
            "desc_scaler_var": self._desc_scaler.var_.tolist(),
            "sim_scaler_mean": self._sim_scaler.mean_.tolist(),
            "sim_scaler_scale": self._sim_scaler.scale_.tolist(),
            "sim_scaler_var": self._sim_scaler.var_.tolist(),
            "state_dict_numpy": state_numpy,
            "temperature": self._temperature,
            "calib_bias": self._calib_bias,
        }

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "SiameseDdiModel":
        instance = cls(
            single_mol_continuous_start=int(payload["fp_dim"]),
            embed_dim=int(payload["embed_dim"]),
            dropout=float(payload["dropout"]),
            fp_dropout=float(payload.get("fp_dropout", 0.35)),
        )
        instance._desc_dim = int(payload["desc_dim"])
        instance._sim_dim = int(payload["sim_dim"])

        instance._desc_scaler.mean_ = np.asarray(payload["desc_scaler_mean"], dtype=np.float64)
        instance._desc_scaler.scale_ = np.asarray(payload["desc_scaler_scale"], dtype=np.float64)
        instance._desc_scaler.var_ = np.asarray(payload["desc_scaler_var"], dtype=np.float64)
        instance._desc_scaler.n_features_in_ = len(instance._desc_scaler.mean_)

        instance._sim_scaler.mean_ = np.asarray(payload["sim_scaler_mean"], dtype=np.float64)
        instance._sim_scaler.scale_ = np.asarray(payload["sim_scaler_scale"], dtype=np.float64)
        instance._sim_scaler.var_ = np.asarray(payload["sim_scaler_var"], dtype=np.float64)
        instance._sim_scaler.n_features_in_ = len(instance._sim_scaler.mean_)

        net = _SiameseDdiNet(
            fp_dim=instance._fp_dim,
            desc_dim=instance._desc_dim,
            sim_dim=instance._sim_dim,
            embed_dim=instance._embed_dim,
            dropout=instance._dropout,
            fp_dropout=instance._fp_dropout,
            num_classes=NUM_CLASSES,
        ).to(instance._device)
        state_tensors = {
            k: torch.from_numpy(np.asarray(v)) for k, v in payload["state_dict_numpy"].items()
        }
        net.load_state_dict(state_tensors)
        net.eval()
        instance._net = net
        instance._temperature = float(payload.get("temperature", 1.0))
        instance._calib_bias = [float(v) for v in payload.get("calib_bias", [0.0] * NUM_CLASSES)]
        return instance


class OrdinalLightGbmDdiModel:
    """Ordinal cumulative LightGBM decomposing NONE < MINOR < MODERATE < MAJOR into 3 tasks."""

    model_name = "ordinal_kernel_lgbm"
    accepts_molecule_pairs = False
    uses_kernel_features = True

    def __init__(
        self,
        *,
        n_estimators: int = 900,
        learning_rate: float = 0.025,
        num_leaves: int = 23,
        max_depth: int = 6,
        min_child_samples: int = 120,
        subsample: float = 0.80,
        colsample_bytree: float = 0.45,
        extra_trees: bool = True,
        seed: int = 42,
    ) -> None:
        self._params: dict[str, Any] = {
            "n_estimators": n_estimators,
            "learning_rate": learning_rate,
            "num_leaves": num_leaves,
            "max_depth": max_depth,
            "min_child_samples": min_child_samples,
            "subsample": subsample,
            "subsample_freq": 1,
            "colsample_bytree": colsample_bytree,
            "extra_trees": extra_trees,
            "reg_alpha": 4.0,
            "reg_lambda": 20.0,
            "random_state": seed,
            "n_jobs": -1,
            "verbose": -1,
        }
        self._boosters: list[lgb.Booster | None] = [None, None, None]
        self._const_probs: list[float] = [0.5, 0.5, 0.15]
        self._temperature: float = 1.0
        self._calib_bias: list[float] = [0.0] * NUM_CLASSES

    def fit(
        self,
        x_train: FloatArray,
        y_train: IntArray,
        x_val: FloatArray,
        y_val: IntArray,
        sample_weight_extra: FloatArray | None = None,
    ) -> dict[str, Any]:
        adaptive_mcs = (
            max(self._params["min_child_samples"], len(y_train) // 700)
            if len(y_train) >= 2000
            else min(self._params["min_child_samples"], max(2, len(y_train) // 10))
        )
        best_iters: list[int] = []
        self._boosters = []
        self._const_probs = []
        for idx, thr in enumerate((1, 2, 3)):
            yb_tr = (y_train >= thr).astype(np.int64)
            yb_va = (y_val >= thr).astype(np.int64)
            pos_rate = float(np.mean(yb_tr)) if len(yb_tr) else 0.5
            self._const_probs.append(pos_rate)
            if len(np.unique(yb_tr)) < 2:
                self._boosters.append(None)
                best_iters.append(0)
                continue

            clf_params: dict[str, Any] = {
                **self._params,
                "objective": "binary",
                "metric": "auc",
                "min_child_samples": int(adaptive_mcs),
                "random_state": int(self._params["random_state"]) + idx,
            }
            clf = lgb.LGBMClassifier(**clf_params)
            if len(np.unique(yb_va)) >= 2:
                clf.fit(
                    x_train,
                    yb_tr,
                    sample_weight=sample_weight_extra,
                    eval_X=x_val,
                    eval_y=yb_va,
                    eval_metric="auc",
                    callbacks=[lgb.early_stopping(stopping_rounds=60, verbose=False)],
                )
            else:
                clf.fit(x_train, yb_tr, sample_weight=sample_weight_extra)
            self._boosters.append(clf.booster_)
            best_iters.append(int(clf.best_iteration_ or self._params["n_estimators"]))

        raw_val_probs = self._predict_raw_proba(x_val)
        self._temperature, self._calib_bias = _fit_temperature_calibration(raw_val_probs, y_val)
        return {
            **self._params,
            "effective_min_child_samples": int(adaptive_mcs),
            "best_iterations": best_iters,
            "calib_temperature": self._temperature,
        }

    def _predict_raw_proba(self, x: FloatArray) -> FloatArray:
        if len(self._boosters) != 3:
            raise RuntimeError("OrdinalLightGbmDdiModel has not been fitted or loaded.")
        n = x.shape[0]
        cum = np.zeros((n, 3), dtype=np.float64)
        for idx, booster in enumerate(self._boosters):
            if booster is None:
                cum[:, idx] = self._const_probs[idx]
            else:
                pred = np.asarray(booster.predict(x), dtype=np.float64)
                if pred.ndim == 2:
                    pred = pred[:, 1]
                cum[:, idx] = np.clip(pred, 1e-6, 1.0 - 1e-6)
        p1 = cum[:, 0]
        p2 = np.minimum(p1, cum[:, 1])
        p3 = np.minimum(p2, cum[:, 2])
        probs = np.stack([1.0 - p1, p1 - p2, p2 - p3, p3], axis=1)
        probs = np.clip(probs, 1e-6, 1.0)
        probs = probs / np.sum(probs, axis=1, keepdims=True)
        return np.asarray(probs, dtype=np.float32)

    def predict_proba(self, x: FloatArray) -> FloatArray:
        return _apply_calibration(self._predict_raw_proba(x), self._temperature, self._calib_bias)

    def to_payload(self) -> dict[str, Any]:
        return {
            "booster_strs": [
                b.model_to_string() if b is not None else None for b in self._boosters
            ],
            "const_probs": self._const_probs,
            "params": self._params,
            "temperature": self._temperature,
            "calib_bias": self._calib_bias,
        }

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "OrdinalLightGbmDdiModel":
        params = payload["params"]
        inst = cls(
            n_estimators=int(params["n_estimators"]),
            learning_rate=float(params["learning_rate"]),
            num_leaves=int(params["num_leaves"]),
            max_depth=int(params.get("max_depth", 6)),
            min_child_samples=int(params["min_child_samples"]),
            subsample=float(params["subsample"]),
            colsample_bytree=float(params["colsample_bytree"]),
            extra_trees=bool(params.get("extra_trees", True)),
            seed=int(params["random_state"]),
        )
        inst._boosters = [
            lgb.Booster(model_str=str(s)) if s is not None else None
            for s in payload["booster_strs"]
        ]
        inst._const_probs = [float(v) for v in payload["const_probs"]]
        inst._temperature = float(payload.get("temperature", 1.0))
        inst._calib_bias = [float(v) for v in payload.get("calib_bias", [0.0] * NUM_CLASSES)]
        return inst


BaseDdiModel = (
    LightGbmDdiModel
    | SymmetrizedLightGbmDdiModel
    | TorchMlpDdiModel
    | SiameseDdiModel
    | OrdinalLightGbmDdiModel
)


class EnsembleDdiModel:
    """Validation-weighted calibrated ensemble across GBDT, Ordinal, Kernel, and Neural models."""

    model_name = "ensemble"
    accepts_molecule_pairs = True

    def __init__(
        self,
        members: list[tuple[str, BaseDdiModel, float, str]],
        *,
        temperature: float = 1.0,
        calib_bias: list[float] | None = None,
    ) -> None:
        if not members:
            raise ValueError("EnsembleDdiModel requires at least one base model.")
        total_w = sum(max(w, 0.0) for _, _, w, _ in members)
        if total_w <= 0:
            norm_w = 1.0 / len(members)
            self._members = [(name, m, norm_w, space) for name, m, _, space in members]
        else:
            self._members = [
                (name, m, max(w, 0.0) / total_w, space) for name, m, w, space in members
            ]
        self._temperature = float(temperature)
        self._calib_bias = (
            [float(v) for v in calib_bias] if calib_bias is not None else [0.0] * NUM_CLASSES
        )

    @property
    def member_weights(self) -> dict[str, float]:
        return {name: round(w, 4) for name, _, w, _ in self._members}

    @classmethod
    def fit_from_val_predictions(
        cls,
        members: Sequence[
            tuple[str, BaseDdiModel, FloatArray, str] | tuple[str, BaseDdiModel, FloatArray]
        ],
        y_val: IntArray,
    ) -> "EnsembleDdiModel":
        normalized: list[tuple[str, BaseDdiModel, FloatArray, str]] = []
        for item in members:
            if len(item) == 4:
                normalized.append(item)
            else:
                name, model, val_p = item
                space = (
                    "mol_pair"
                    if isinstance(model, (SymmetrizedLightGbmDdiModel, SiameseDdiModel))
                    else ("kernel" if isinstance(model, OrdinalLightGbmDdiModel) else "pair")
                )
                normalized.append((name, model, val_p, space))

        n_models = len(normalized)
        if n_models == 1:
            name, model, val_p, space = normalized[0]
            temp, bias = _fit_temperature_calibration(val_p, y_val)
            return cls([(name, model, 1.0, space)], temperature=temp, calib_bias=bias)

        prob_stack = [p.astype(np.float64) for _, _, p, _ in normalized]
        class_w = _compute_class_weights(y_val, power=0.35, major_boost=1.20)
        sample_w = np.asarray([class_w[int(v)] for v in y_val], dtype=np.float64)
        sample_w = sample_w / max(float(np.mean(sample_w)), 1e-9)

        def blend_nll(raw_w: NDArray[np.float64]) -> float:
            exps = np.exp(raw_w - np.max(raw_w))
            weights = exps / np.sum(exps)
            blended = np.zeros_like(prob_stack[0])
            for w, p in zip(weights, prob_stack, strict=True):
                blended += float(w) * p
            clipped = np.clip(blended, 1e-6, 1.0)
            clipped = clipped / np.sum(clipped, axis=1, keepdims=True)
            row_nll = -np.log(clipped[np.arange(len(y_val)), y_val])
            nll = 0.65 * float(np.mean(row_nll)) + 0.35 * float(np.mean(row_nll * sample_w))
            reg = 0.004 * float(np.sum((weights - (1.0 / n_models)) ** 2))
            return nll + reg

        res = minimize(
            blend_nll,
            x0=np.zeros(n_models, dtype=np.float64),
            method="BFGS",
        )
        if res.success:
            exps = np.exp(res.x - np.max(res.x))
            opt_w = (exps / np.sum(exps)).tolist()
        else:
            opt_w = [1.0 / n_models] * n_models

        blended_val = np.zeros_like(prob_stack[0], dtype=np.float32)
        for w, p in zip(opt_w, prob_stack, strict=True):
            blended_val += float(w) * p.astype(np.float32)
        temp, bias = _fit_temperature_calibration(blended_val, y_val)
        weighted_members = [
            (name, model, float(w), space)
            for (name, model, _, space), w in zip(normalized, opt_w, strict=True)
            if float(w) >= 0.02
        ]
        return cls(weighted_members, temperature=temp, calib_bias=bias)

    def predict_proba_full(
        self,
        pair_features: FloatArray,
        mol_a: FloatArray,
        mol_b: FloatArray,
        sim: FloatArray,
        kernel_features: FloatArray | None = None,
    ) -> FloatArray:
        blended: FloatArray | None = None
        for _, model, weight, space in self._members:
            if space == "mol_pair" and isinstance(
                model, (SymmetrizedLightGbmDdiModel, SiameseDdiModel)
            ):
                probs = model.predict_proba_molecule_pairs(mol_a, mol_b, sim)
            elif space == "kernel":
                if kernel_features is None:
                    raise RuntimeError("EnsembleDdiModel member requires kernel_features.")
                probs = model.predict_proba(kernel_features)
            else:
                probs = model.predict_proba(pair_features)
            if blended is None:
                blended = (weight * probs).astype(np.float32)
            else:
                blended = (blended + (weight * probs)).astype(np.float32)
        assert blended is not None
        row_sums = blended.sum(axis=1, keepdims=True)
        blended = (blended / np.where(row_sums > 0, row_sums, 1.0)).astype(np.float32)
        return _apply_calibration(blended, self._temperature, self._calib_bias)

    def predict_proba(self, x: FloatArray) -> FloatArray:
        blended: FloatArray | None = None
        pair_only_weight = 0.0
        for _, model, weight, space in self._members:
            if space == "pair" and isinstance(model, (LightGbmDdiModel, TorchMlpDdiModel)):
                probs = model.predict_proba(x)
                pair_only_weight += weight
                if blended is None:
                    blended = (weight * probs).astype(np.float32)
                else:
                    blended = (blended + (weight * probs)).astype(np.float32)
        if blended is None or pair_only_weight <= 0:
            raise RuntimeError(
                "EnsembleDdiModel requires predict_proba_full for molecule-pair/kernel members."
            )
        blended = (blended / pair_only_weight).astype(np.float32)
        return _apply_calibration(blended, self._temperature, self._calib_bias)

    def to_payload(self) -> dict[str, Any]:
        return {
            "members": [
                {
                    "name": name,
                    "model_type": model.model_name,
                    "weight": weight,
                    "feature_space": space,
                    "payload": model.to_payload(),
                }
                for name, model, weight, space in self._members
            ],
            "temperature": self._temperature,
            "calib_bias": self._calib_bias,
        }

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "EnsembleDdiModel":
        deserializers: dict[str, type[BaseDdiModel]] = {
            "lightgbm": LightGbmDdiModel,
            "sym_lightgbm": SymmetrizedLightGbmDdiModel,
            "torch_mlp": TorchMlpDdiModel,
            "siamese_nn": SiameseDdiModel,
            "ordinal_kernel_lgbm": OrdinalLightGbmDdiModel,
        }
        members: list[tuple[str, BaseDdiModel, float, str]] = []
        for entry in payload["members"]:
            mtype = str(entry["model_type"])
            model_cls = deserializers.get(mtype)
            if model_cls is None:
                raise ValueError(f"Unsupported ensemble member model_type: {mtype}")
            space = str(entry.get("feature_space", "pair"))
            members.append(
                (
                    str(entry["name"]),
                    model_cls.from_payload(entry["payload"]),
                    float(entry["weight"]),
                    space,
                )
            )
        return cls(
            members=members,
            temperature=float(payload.get("temperature", 1.0)),
            calib_bias=[float(v) for v in payload.get("calib_bias", [0.0] * NUM_CLASSES)],
        )
