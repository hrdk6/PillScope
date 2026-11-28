import csv
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from numpy.typing import NDArray
from rdkit import Chem, DataStructs
from rdkit.Chem import rdFingerprintGenerator
from sklearn.preprocessing import StandardScaler

from backend.app.services.drug_normalizer import normalize_canonical_salt
from ml.ddi.data_prep import parse_ddinter_csv_files
from ml.ddi.features import DdiPairFeatureExtractor
from ml.ddi.schemas import LABEL_TO_INDEX

FloatArray = NDArray[np.float32]
Uint8Array = NDArray[np.uint8]

_NUM_CLASSES = 4
_EXTRA_FP_BITS = 1024
_SVD_DIM = 24
_STR_TO_INDEX: dict[str, int] = {str(k): v for k, v in LABEL_TO_INDEX.items()}


def _pack_binary_matrix(mat: FloatArray) -> tuple[Uint8Array, int]:
    bits = (mat > 0.5).astype(np.uint8)
    packed = np.packbits(bits, axis=1)
    return packed, int(mat.shape[1])


def _unpack_binary_matrix(packed: Uint8Array, n_bits: int) -> FloatArray:
    unpacked = np.unpackbits(packed, axis=1)[:, :n_bits]
    return unpacked.astype(np.float32)


def _tanimoto_matrix(a: FloatArray, b: FloatArray) -> FloatArray:
    inter = a @ b.T
    na = a.sum(axis=1, keepdims=True)
    nb = b.sum(axis=1, keepdims=True).T
    return (inter / np.maximum(na + nb - inter, 1e-6)).astype(np.float32)


def _cosine_matrix(a: FloatArray, b: FloatArray) -> FloatArray:
    an = a / np.maximum(np.linalg.norm(a, axis=1, keepdims=True), 1e-6)
    bn = b / np.maximum(np.linalg.norm(b, axis=1, keepdims=True), 1e-6)
    return (an @ bn.T).astype(np.float32)


class ChemicalKernelFeaturizer:
    """Zero-leakage Bilinear Chemical-Similarity & Spectral Pharmacological Transfer featurizer.

    Fits strictly on training drugs & training edges (0 val/test/holdout overlap). During training
    transformation (`mask_same_scaffold=True`), masks every training drug sharing the query drug's
    Murcko scaffold so training features match the exact unseen-scaffold generalization regime.
    """

    def __init__(self, extractor: DdiPairFeatureExtractor | None = None) -> None:
        self._extractor = extractor or DdiPairFeatureExtractor()
        self._rdk_gen = rdFingerprintGenerator.GetRDKitFPGenerator(maxPath=5, fpSize=_EXTRA_FP_BITS)
        self._ap_gen = rdFingerprintGenerator.GetAtomPairGenerator(fpSize=_EXTRA_FP_BITS)
        self._tt_gen = rdFingerprintGenerator.GetTopologicalTorsionGenerator(fpSize=_EXTRA_FP_BITS)
        self._mol_cache: dict[str, tuple[FloatArray, ...]] = {}

        self._fitted = False
        self._n_train: int = 0
        self._train_scaffolds: list[str] = []
        self._tr_ecfp: FloatArray | None = None
        self._tr_fcfp: FloatArray | None = None
        self._tr_maccs: FloatArray | None = None
        self._tr_rdk: FloatArray | None = None
        self._tr_ap: FloatArray | None = None
        self._tr_tt: FloatArray | None = None
        self._tr_desc: FloatArray | None = None
        self._desc_scaler = StandardScaler()

        # Compact uint8 interaction code matrix on train drugs ONLY:
        # 0=NONE, 1=MINOR, 2=MODERATE, 3=MAJOR, 255=UNKNOWN/DIAGONAL (masked)
        self._adj_code: Uint8Array | None = None
        self._a_cls: list[FloatArray] = []
        self._a_obs: FloatArray | None = None
        self._drug_rates: FloatArray | None = None
        self._e_svd: FloatArray | None = None
        self._svd_dim: int = _SVD_DIM

        # Optional training-only ATC therapeutic class matrix (never read for val/test/inference)
        self._train_atc: FloatArray | None = None
        self._atc_pair_rates: FloatArray | None = None

    def _featurize_mol_views(self, smiles: str) -> tuple[FloatArray, ...]:
        cached = self._mol_cache.get(smiles)
        if cached is not None:
            return cached
        feat = self._extractor.featurize_molecule(smiles)
        mol = Chem.MolFromSmiles(smiles.strip())
        if mol is None:
            raise ValueError(f"RDKit failed to parse SMILES: {smiles!r}")
        rdk_v = np.zeros(_EXTRA_FP_BITS, dtype=np.float32)
        DataStructs.ConvertToNumpyArray(self._rdk_gen.GetFingerprint(mol), rdk_v)
        ap_v = np.zeros(_EXTRA_FP_BITS, dtype=np.float32)
        DataStructs.ConvertToNumpyArray(self._ap_gen.GetFingerprint(mol), ap_v)
        tt_v = np.zeros(_EXTRA_FP_BITS, dtype=np.float32)
        DataStructs.ConvertToNumpyArray(self._tt_gen.GetFingerprint(mol), tt_v)

        fcfp_v = feat.fcfp_vector if feat.fcfp_vector is not None else feat.ecfp_vector
        maccs_v = feat.maccs_vector if feat.maccs_vector is not None else feat.ecfp_vector[:167]
        views = (
            feat.ecfp_vector,
            fcfp_v,
            maccs_v,
            rdk_v,
            ap_v,
            tt_v,
            feat.descriptors,
        )
        if len(self._mol_cache) < 8192:
            self._mol_cache[smiles] = views
        return views

    def _stack_views(self, smiles_list: list[str]) -> list[FloatArray]:
        vs = [self._featurize_mol_views(s) for s in smiles_list]
        return [np.stack([v[k] for v in vs], axis=0).astype(np.float32) for k in range(7)]

    def _rebuild_derived_matrices(self) -> None:
        assert self._adj_code is not None
        code = self._adj_code
        self._a_cls = [(code == c).astype(np.float32) for c in range(_NUM_CLASSES)]
        self._a_obs = (code < _NUM_CLASSES).astype(np.float32)

        obs_deg = np.maximum(self._a_obs.sum(axis=1, keepdims=True), 1.0)
        self._drug_rates = (
            np.stack([self._a_cls[c].sum(axis=1) for c in range(_NUM_CLASSES)], axis=1) / obs_deg
        ).astype(np.float32)

        m_signed = (
            (3.0 * self._a_cls[3])
            + (1.5 * self._a_cls[2])
            + (0.5 * self._a_cls[1])
            - (0.5 * self._a_cls[0])
        ).astype(np.float32)
        u_mat, s_vals, _ = np.linalg.svd(m_signed, full_matrices=False)
        eff_dim = min(_SVD_DIM, u_mat.shape[1])
        e_svd = np.zeros((self._n_train, _SVD_DIM), dtype=np.float32)
        e_svd[:, :eff_dim] = (
            u_mat[:, :eff_dim] * np.sqrt(np.maximum(s_vals[:eff_dim], 1e-6))
        ).astype(np.float32)
        self._svd_dim = _SVD_DIM
        self._e_svd = e_svd

        if self._train_atc is not None and self._train_atc.shape[1] > 0:
            n_atc = self._train_atc.shape[1]
            atc_rates = np.zeros((n_atc, n_atc, _NUM_CLASSES), dtype=np.float32)
            den = (self._train_atc.T @ self._a_obs @ self._train_atc) + 10.0
            for c in range(_NUM_CLASSES):
                num = self._train_atc.T @ self._a_cls[c] @ self._train_atc
                atc_rates[:, :, c] = (num / den).astype(np.float32)
            self._atc_pair_rates = atc_rates
        else:
            self._atc_pair_rates = None

    def fit(
        self,
        train_df: pd.DataFrame,
        *,
        ddinter_raw_dir: Path | None = None,
    ) -> "ChemicalKernelFeaturizer":
        train_drugs = sorted(set(train_df["salt_a"]).union(set(train_df["salt_b"])))
        drug_to_idx = {d: i for i, d in enumerate(train_drugs)}
        n_tr = len(train_drugs)
        self._n_train = n_tr

        drug_smiles: dict[str, str] = {}
        drug_scaffold: dict[str, str] = {}
        for row in train_df.itertuples(index=False):
            drug_smiles[str(row.salt_a)] = str(row.smiles_a)
            drug_smiles[str(row.salt_b)] = str(row.smiles_b)
            drug_scaffold[str(row.salt_a)] = str(row.scaffold_a)
            drug_scaffold[str(row.salt_b)] = str(row.scaffold_b)

        self._train_scaffolds = [drug_scaffold[d] for d in train_drugs]
        tr_views = self._stack_views([drug_smiles[d] for d in train_drugs])
        self._tr_ecfp = tr_views[0]
        self._tr_fcfp = tr_views[1]
        self._tr_maccs = tr_views[2]
        self._tr_rdk = tr_views[3]
        self._tr_ap = tr_views[4]
        self._tr_tt = tr_views[5]

        desc_clean = np.nan_to_num(tr_views[6], nan=0.0, posinf=0.0, neginf=0.0)
        self._tr_desc = np.clip(self._desc_scaler.fit_transform(desc_clean), -5.0, 5.0).astype(
            np.float32
        )

        # Build complete training-only interaction matrix (strictly train_df drugs only!).
        # When raw DDInter CSVs are supplied, mask known UNKNOWN train-train pairs as 255 and
        # extract training-only ATC therapeutic system memberships (never touching val/test!).
        has_complete_graph = False
        unknown_train_pairs: set[tuple[str, str]] = set()
        raw_csvs: list[Path] = []
        if ddinter_raw_dir is not None and ddinter_raw_dir.exists():
            raw_csvs = sorted(ddinter_raw_dir.glob("ddinter_downloads_code_*.csv"))
            if raw_csvs:
                has_complete_graph = True
                all_raw, _ = parse_ddinter_csv_files(raw_csvs, drop_unknown=False)
                for rec in all_raw:
                    if rec["severity"] == "UNKNOWN":
                        sa, sb = str(rec["salt_a"]), str(rec["salt_b"])
                        if sa in drug_to_idx and sb in drug_to_idx:
                            unknown_train_pairs.add((sa, sb))

        # If we have the full DDInter graph, unobserved non-unknown train pairs are NONE (0);
        # otherwise (small offline fixture), unobserved pairs are masked (255).
        adj_code = np.full((n_tr, n_tr), 0 if has_complete_graph else 255, dtype=np.uint8)
        np.fill_diagonal(adj_code, 255)
        for sa, sb in unknown_train_pairs:
            i, j = drug_to_idx[sa], drug_to_idx[sb]
            adj_code[i, j] = 255
            adj_code[j, i] = 255
        for row in train_df.itertuples(index=False):
            i, j = drug_to_idx[str(row.salt_a)], drug_to_idx[str(row.salt_b)]
            c = _STR_TO_INDEX[str(row.severity).upper()]
            if c > 0 or not has_complete_graph:
                adj_code[i, j] = np.uint8(c)
                adj_code[j, i] = np.uint8(c)
        self._adj_code = adj_code

        if raw_csvs:
            atc_codes = sorted(p.stem.split("_")[-1] for p in raw_csvs)
            atc_to_col = {code: idx for idx, code in enumerate(atc_codes)}
            train_atc = np.zeros((n_tr, len(atc_codes)), dtype=np.float32)
            for csv_path in raw_csvs:
                col = atc_to_col[csv_path.stem.split("_")[-1]]
                with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
                    for csv_row in csv.DictReader(fh):
                        for field in ("Drug_A", "Drug_B"):
                            salt = normalize_canonical_salt(csv_row.get(field, ""))
                            idx = drug_to_idx.get(salt)
                            if idx is not None:
                                train_atc[idx, col] = 1.0
            self._train_atc = train_atc
        else:
            self._train_atc = None

        self._rebuild_derived_matrices()
        self._fitted = True
        return self

    def transform_pairs(
        self,
        smiles_pairs: list[tuple[str, str]],
        *,
        pair_scaffolds: list[tuple[str, str]] | None = None,
    ) -> FloatArray:
        if not self._fitted or self._tr_ecfp is None or self._a_obs is None:
            raise RuntimeError("ChemicalKernelFeaturizer must be fitted before transform_pairs.")
        if not smiles_pairs:
            return np.empty((0, self.feature_dim), dtype=np.float32)

        assert (
            self._tr_fcfp is not None
            and self._tr_maccs is not None
            and self._tr_rdk is not None
            and self._tr_ap is not None
            and self._tr_tt is not None
            and self._tr_desc is not None
            and self._drug_rates is not None
            and self._e_svd is not None
        )

        uniq_smis = sorted({s for pair in smiles_pairs for s in pair})
        smi_to_i = {s: idx for idx, s in enumerate(uniq_smis)}
        qv = self._stack_views(uniq_smis)
        q_desc_clean = np.nan_to_num(qv[6], nan=0.0, posinf=0.0, neginf=0.0)
        q_desc = np.clip(self._desc_scaler.transform(q_desc_clean), -5.0, 5.0).astype(np.float32)

        s_ecfp = _tanimoto_matrix(qv[0], self._tr_ecfp)
        s_fcfp = _tanimoto_matrix(qv[1], self._tr_fcfp)
        s_maccs = _tanimoto_matrix(qv[2], self._tr_maccs)
        s_rdk = _tanimoto_matrix(qv[3], self._tr_rdk)
        s_ap = _tanimoto_matrix(qv[4], self._tr_ap)
        s_tt = _tanimoto_matrix(qv[5], self._tr_tt)
        s_desc = (0.5 * (_cosine_matrix(q_desc, self._tr_desc) + 1.0)).astype(np.float32)

        s_comb = (
            (0.20 * s_ecfp)
            + (0.22 * s_fcfp)
            + (0.18 * s_maccs)
            + (0.14 * s_rdk)
            + (0.10 * s_ap)
            + (0.08 * s_tt)
            + (0.08 * s_desc)
        ).astype(np.float32)

        if pair_scaffolds is not None and self._train_scaffolds:
            smi_sc: dict[str, str] = {}
            for (sa, sb), (sca, scb) in zip(smiles_pairs, pair_scaffolds, strict=True):
                smi_sc[sa] = sca
                smi_sc[sb] = scb
            tr_sc_arr = np.asarray(self._train_scaffolds)
            mask = np.zeros_like(s_comb, dtype=bool)
            for idx_q, smi in enumerate(uniq_smis):
                sc_q = smi_sc.get(smi)
                if sc_q is not None:
                    row_mask = tr_sc_arr == sc_q
                    # Keep at least one neighbor if a tiny fixture has only 1 scaffold
                    if not np.all(row_mask):
                        mask[idx_q] = row_mask
            s_comb = np.where(mask, -1.0, s_comb)
            s_fcfp = np.where(mask, -1.0, s_fcfp)
            s_maccs = np.where(mask, -1.0, s_maccs)
            s_desc = np.where(mask, -1.0, s_desc)

        def topk_weights(s_mat: FloatArray, k: int, temp: float) -> FloatArray:
            k_eff = max(1, min(k, s_mat.shape[1] - 1 if s_mat.shape[1] > 1 else 1))
            w_mat = np.zeros_like(s_mat, dtype=np.float32)
            idx = np.argpartition(-s_mat, k_eff - 1, axis=1)[:, :k_eff]
            rows = np.arange(s_mat.shape[0])[:, None]
            vals = s_mat[rows, idx]
            valid = vals >= 0.0
            vmax = np.where(valid, vals, -1e9).max(axis=1, keepdims=True)
            exps = np.where(valid, np.exp(np.clip((vals - vmax) / temp, -40.0, 0.0)), 0.0)
            denom = np.maximum(exps.sum(axis=1, keepdims=True), 1e-6)
            w_mat[rows, idx] = (exps / denom).astype(np.float32)
            return w_mat

        ia = np.asarray([smi_to_i[a] for a, _ in smiles_pairs], dtype=np.int64)
        ib = np.asarray([smi_to_i[b] for _, b in smiles_pairs], dtype=np.int64)

        feats: list[FloatArray] = []
        configs: list[tuple[FloatArray, int, float]] = [
            (s_comb, 5, 0.03),
            (s_comb, 15, 0.05),
            (s_comb, 40, 0.08),
            (s_fcfp, 15, 0.05),
            (s_maccs, 15, 0.05),
            (s_desc, 20, 0.05),
        ]
        for s_mat, k, temp in configs:
            w_mat = topk_weights(s_mat, k, temp)
            w_obs = w_mat @ self._a_obs
            denom = np.sum(w_obs[ia] * w_mat[ib], axis=1, keepdims=True) + 1e-6
            probs_k = np.concatenate(
                [
                    (
                        np.sum((w_mat @ self._a_cls[c])[ia] * w_mat[ib], axis=1, keepdims=True)
                        / denom
                    )
                    for c in range(_NUM_CLASSES)
                ],
                axis=1,
            ).astype(np.float32)
            feats.append(probs_k)

            ind = w_mat @ self._drug_rates
            ind_a, ind_b = ind[ia], ind[ib]
            feats.extend(
                [
                    (0.5 * (ind_a + ind_b)).astype(np.float32),
                    np.abs(ind_a - ind_b).astype(np.float32),
                    np.minimum(ind_a, ind_b).astype(np.float32),
                    np.maximum(ind_a, ind_b).astype(np.float32),
                    (ind_a * ind_b).astype(np.float32),
                ]
            )
            if k == 15 and s_mat is s_comb:
                if self._train_atc is not None and self._atc_pair_rates is not None:
                    p_atc = w_mat @ self._train_atc
                    pa_a, pa_b = p_atc[ia], p_atc[ib]
                    atc_bilin = np.concatenate(
                        [
                            np.sum(
                                (pa_a @ self._atc_pair_rates[:, :, c]) * pa_b,
                                axis=1,
                                keepdims=True,
                            )
                            for c in range(_NUM_CLASSES)
                        ],
                        axis=1,
                    ).astype(np.float32)
                    feats.extend(
                        [
                            atc_bilin,
                            (0.5 * (pa_a + pa_b)).astype(np.float32),
                            np.abs(pa_a - pa_b).astype(np.float32),
                            (pa_a * pa_b).astype(np.float32),
                        ]
                    )

                z_emb = w_mat @ self._e_svd
                za, zb = z_emb[ia], z_emb[ib]
                dot_z = np.sum(za * zb, axis=1, keepdims=True).astype(np.float32)
                na = np.maximum(np.linalg.norm(za, axis=1, keepdims=True), 1e-6)
                nb = np.maximum(np.linalg.norm(zb, axis=1, keepdims=True), 1e-6)
                cos_z = (dot_z / (na * nb)).astype(np.float32)
                l2_z = np.linalg.norm(za - zb, axis=1, keepdims=True).astype(np.float32)
                feats.extend(
                    [
                        dot_z,
                        cos_z,
                        l2_z,
                        (za + zb).astype(np.float32),
                        np.abs(za - zb).astype(np.float32),
                        (za * zb).astype(np.float32),
                    ]
                )

        s_pos = np.maximum(s_comb, 0.0)
        top1 = np.max(s_pos, axis=1, keepdims=True).astype(np.float32)
        k5 = min(5, s_pos.shape[1])
        top5 = np.mean(np.sort(s_pos, axis=1)[:, -k5:], axis=1, keepdims=True).astype(np.float32)
        feats.append(
            np.concatenate(
                [
                    0.5 * (top1[ia] + top1[ib]),
                    np.minimum(top1[ia], top1[ib]),
                    np.maximum(top1[ia], top1[ib]),
                    0.5 * (top5[ia] + top5[ib]),
                    np.minimum(top5[ia], top5[ib]),
                ],
                axis=1,
            ).astype(np.float32)
        )

        da, db = q_desc[ia], q_desc[ib]
        feats.extend(
            [
                (0.5 * (da + db)).astype(np.float32),
                np.abs(da - db).astype(np.float32),
                np.minimum(da, db).astype(np.float32),
                np.maximum(da, db).astype(np.float32),
            ]
        )
        for view_idx in range(6):
            mv = qv[view_idx]
            inter = np.sum(mv[ia] * mv[ib], axis=1, keepdims=True)
            union = np.maximum(
                np.sum(mv[ia], axis=1, keepdims=True)
                + np.sum(mv[ib], axis=1, keepdims=True)
                - inter,
                1e-6,
            )
            feats.append((inter / union).astype(np.float32))

        out = np.concatenate(feats, axis=1).astype(np.float32, copy=False)
        return np.nan_to_num(out, nan=0.0, posinf=0.0, neginf=0.0).astype(np.float32, copy=False)

    @property
    def feature_dim(self) -> int:
        if not self._fitted or self._tr_desc is None:
            raise RuntimeError("ChemicalKernelFeaturizer is not fitted.")
        # 6 configs * (4 bilinear + 5*4 individual) = 144
        dim = 6 * (4 + 20)
        if self._train_atc is not None:
            dim += 4 + (3 * self._train_atc.shape[1])
        dim += 3 + (3 * self._svd_dim)
        dim += 5
        dim += 4 * int(self._tr_desc.shape[1])
        dim += 6
        return int(dim)

    def to_payload(self) -> dict[str, Any]:
        if not self._fitted or self._adj_code is None or self._tr_ecfp is None:
            raise RuntimeError("Cannot serialize unfitted ChemicalKernelFeaturizer.")
        assert (
            self._tr_fcfp is not None
            and self._tr_maccs is not None
            and self._tr_rdk is not None
            and self._tr_ap is not None
            and self._tr_tt is not None
            and self._tr_desc is not None
        )
        ecfp_p, ecfp_b = _pack_binary_matrix(self._tr_ecfp)
        fcfp_p, fcfp_b = _pack_binary_matrix(self._tr_fcfp)
        maccs_p, maccs_b = _pack_binary_matrix(self._tr_maccs)
        rdk_p, rdk_b = _pack_binary_matrix(self._tr_rdk)
        ap_p, ap_b = _pack_binary_matrix(self._tr_ap)
        tt_p, tt_b = _pack_binary_matrix(self._tr_tt)
        return {
            "n_train": self._n_train,
            "ecfp_packed": ecfp_p,
            "ecfp_bits": ecfp_b,
            "fcfp_packed": fcfp_p,
            "fcfp_bits": fcfp_b,
            "maccs_packed": maccs_p,
            "maccs_bits": maccs_b,
            "rdk_packed": rdk_p,
            "rdk_bits": rdk_b,
            "ap_packed": ap_p,
            "ap_bits": ap_b,
            "tt_packed": tt_p,
            "tt_bits": tt_b,
            "tr_desc": self._tr_desc.astype(np.float16),
            "desc_scaler_mean": self._desc_scaler.mean_.tolist(),
            "desc_scaler_scale": self._desc_scaler.scale_.tolist(),
            "desc_scaler_var": self._desc_scaler.var_.tolist(),
            "adj_code": self._adj_code,
            "train_atc": (
                self._train_atc.astype(np.uint8) if self._train_atc is not None else None
            ),
        }

    @classmethod
    def from_payload(
        cls,
        payload: dict[str, Any],
        extractor: DdiPairFeatureExtractor | None = None,
    ) -> "ChemicalKernelFeaturizer":
        inst = cls(extractor=extractor)
        inst._n_train = int(payload["n_train"])
        inst._tr_ecfp = _unpack_binary_matrix(payload["ecfp_packed"], int(payload["ecfp_bits"]))
        inst._tr_fcfp = _unpack_binary_matrix(payload["fcfp_packed"], int(payload["fcfp_bits"]))
        inst._tr_maccs = _unpack_binary_matrix(payload["maccs_packed"], int(payload["maccs_bits"]))
        inst._tr_rdk = _unpack_binary_matrix(payload["rdk_packed"], int(payload["rdk_bits"]))
        inst._tr_ap = _unpack_binary_matrix(payload["ap_packed"], int(payload["ap_bits"]))
        inst._tr_tt = _unpack_binary_matrix(payload["tt_packed"], int(payload["tt_bits"]))
        inst._tr_desc = np.asarray(payload["tr_desc"], dtype=np.float32)

        inst._desc_scaler.mean_ = np.asarray(payload["desc_scaler_mean"], dtype=np.float64)
        inst._desc_scaler.scale_ = np.asarray(payload["desc_scaler_scale"], dtype=np.float64)
        inst._desc_scaler.var_ = np.asarray(payload["desc_scaler_var"], dtype=np.float64)
        inst._desc_scaler.n_features_in_ = len(inst._desc_scaler.mean_)

        inst._adj_code = np.asarray(payload["adj_code"], dtype=np.uint8)
        raw_atc = payload.get("train_atc")
        inst._train_atc = np.asarray(raw_atc, dtype=np.float32) if raw_atc is not None else None
        inst._rebuild_derived_matrices()
        inst._fitted = True
        return inst
