import contextlib
import math
from dataclasses import dataclass
from functools import lru_cache

import numpy as np
from numpy.typing import NDArray
from rdkit import Chem, DataStructs
from rdkit.Chem import (
    QED,
    AllChem,
    Descriptors,
    Fragments,
    Lipinski,
    MACCSkeys,
    rdFingerprintGenerator,
    rdMolDescriptors,
)

from ml.ddi.schemas import DESCRIPTOR_NAMES, MACCS_BITS, DdiFeatureConfig

FloatArray = NDArray[np.float32]


@dataclass(frozen=True, slots=True)
class MoleculeFeatures:
    canonical_smiles: str
    ecfp_vector: FloatArray
    ecfp_bitvect: DataStructs.ExplicitBitVect
    fcfp_vector: FloatArray | None
    fcfp_bitvect: DataStructs.ExplicitBitVect | None
    maccs_vector: FloatArray | None
    maccs_bitvect: DataStructs.ExplicitBitVect | None
    descriptors: FloatArray
    single_mol_vector: FloatArray


def _safe_float(val: object, *, clip: float = 1e4) -> float:
    try:
        fval = float(val)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(fval):
        return 0.0
    return float(max(-clip, min(clip, fval)))


def _compute_descriptors(mol: Chem.Mol) -> FloatArray:
    with contextlib.suppress(Exception):
        AllChem.ComputeGasteigerCharges(mol)

    values = [
        # Core physicochemical (12)
        _safe_float(Descriptors.MolWt(mol)),
        _safe_float(Descriptors.MolLogP(mol)),
        _safe_float(Descriptors.TPSA(mol)),
        _safe_float(Lipinski.NumHDonors(mol)),
        _safe_float(Lipinski.NumHAcceptors(mol)),
        _safe_float(Lipinski.NumRotatableBonds(mol)),
        _safe_float(Lipinski.NumAromaticRings(mol)),
        _safe_float(Lipinski.NumAliphaticRings(mol)),
        _safe_float(Lipinski.FractionCSP3(mol)),
        _safe_float(mol.GetNumHeavyAtoms()),
        _safe_float(Lipinski.RingCount(mol)),
        _safe_float(QED.qed(mol)),
        # Extended ADMET / topological / electronic (29)
        _safe_float(Descriptors.MolMR(mol)),
        _safe_float(Descriptors.LabuteASA(mol)),
        _safe_float(Descriptors.BalabanJ(mol)),
        _safe_float(Descriptors.BertzCT(mol)),
        _safe_float(Descriptors.Chi0v(mol)),
        _safe_float(Descriptors.Chi1v(mol)),
        _safe_float(Descriptors.Chi2v(mol)),
        _safe_float(Descriptors.HallKierAlpha(mol)),
        _safe_float(Descriptors.Kappa1(mol)),
        _safe_float(Descriptors.Kappa2(mol)),
        _safe_float(Descriptors.Kappa3(mol)),
        _safe_float(Lipinski.NumHeteroatoms(mol)),
        _safe_float(Descriptors.NumValenceElectrons(mol)),
        _safe_float(Lipinski.NumSaturatedRings(mol)),
        _safe_float(Lipinski.NumAromaticHeterocycles(mol)),
        _safe_float(Lipinski.NumAliphaticHeterocycles(mol)),
        _safe_float(Lipinski.NumSaturatedHeterocycles(mol)),
        _safe_float(Lipinski.NumAromaticCarbocycles(mol)),
        _safe_float(Lipinski.NumAliphaticCarbocycles(mol)),
        _safe_float(Lipinski.NHOHCount(mol)),
        _safe_float(Lipinski.NOCount(mol)),
        _safe_float(Chem.GetFormalCharge(mol)),
        _safe_float(Descriptors.MaxPartialCharge(mol), clip=10.0),
        _safe_float(Descriptors.MinPartialCharge(mol), clip=10.0),
        _safe_float(Descriptors.MaxAbsPartialCharge(mol), clip=10.0),
        _safe_float(rdMolDescriptors.CalcNumAmideBonds(mol)),
        _safe_float(rdMolDescriptors.CalcNumSpiroAtoms(mol)),
        _safe_float(rdMolDescriptors.CalcNumBridgeheadAtoms(mol)),
        _safe_float(rdMolDescriptors.CalcNumAtomStereoCenters(mol)),
        # Functional groups relevant to CYP450, transporters & QT/CNS pharmacology (19)
        _safe_float(Fragments.fr_halogen(mol)),
        _safe_float(Fragments.fr_NH0(mol)),
        _safe_float(Fragments.fr_NH1(mol)),
        _safe_float(Fragments.fr_NH2(mol)),
        _safe_float(Fragments.fr_Ar_N(mol)),
        _safe_float(Fragments.fr_COO(mol)),
        _safe_float(Fragments.fr_sulfonamd(mol)),
        _safe_float(Fragments.fr_amide(mol)),
        _safe_float(Fragments.fr_ether(mol)),
        _safe_float(Fragments.fr_phenol(mol)),
        _safe_float(Fragments.fr_ketone(mol)),
        _safe_float(Fragments.fr_nitro(mol)),
        _safe_float(Fragments.fr_piperzine(mol)),
        _safe_float(Fragments.fr_pyridine(mol)),
        _safe_float(Fragments.fr_imidazole(mol)),
        _safe_float(Fragments.fr_bicyclic(mol)),
        _safe_float(Fragments.fr_benzene(mol)),
        _safe_float(Fragments.fr_ester(mol)),
        _safe_float(Fragments.fr_methoxy(mol)),
    ]
    return np.asarray(values, dtype=np.float32)


class DdiPairFeatureExtractor:
    def __init__(self, config: DdiFeatureConfig | None = None) -> None:
        self._config = config or DdiFeatureConfig()
        self._ecfp_gen = rdFingerprintGenerator.GetMorganGenerator(
            radius=self._config.fp_radius,
            fpSize=self._config.fp_bits,
            includeChirality=self._config.use_chirality,
        )
        self._fcfp_gen = (
            rdFingerprintGenerator.GetMorganGenerator(
                radius=self._config.fp_radius,
                fpSize=self._config.fcfp_bits,
                atomInvariantsGenerator=rdFingerprintGenerator.GetMorganFeatureAtomInvGen(),
            )
            if self._config.fcfp_bits > 0
            else None
        )
        self._featurize_cached = lru_cache(maxsize=8192)(self._featurize_smiles)

    @property
    def config(self) -> DdiFeatureConfig:
        return self._config

    @property
    def feature_dim(self) -> int:
        return self._config.total_features

    @property
    def single_mol_dim(self) -> int:
        return self._config.single_mol_dim

    @property
    def single_mol_continuous_start(self) -> int:
        return self._config.single_mol_fp_dim

    @property
    def continuous_feature_start(self) -> int:
        return self._config.pair_fp_dim

    def _featurize_smiles(self, raw_smiles: str) -> MoleculeFeatures:
        mol = Chem.MolFromSmiles(raw_smiles.strip())
        if mol is None:
            raise ValueError(f"RDKit failed to parse SMILES: {raw_smiles!r}")

        canonical = str(Chem.MolToSmiles(mol, canonical=True))
        ecfp_bv = self._ecfp_gen.GetFingerprint(mol)
        ecfp_arr = np.zeros((self._config.fp_bits,), dtype=np.float32)
        DataStructs.ConvertToNumpyArray(ecfp_bv, ecfp_arr)

        mol_parts: list[FloatArray] = [ecfp_arr]

        fcfp_bv: DataStructs.ExplicitBitVect | None = None
        fcfp_arr: FloatArray | None = None
        if self._fcfp_gen is not None:
            fcfp_bv = self._fcfp_gen.GetFingerprint(mol)
            fcfp_arr = np.zeros((self._config.fcfp_bits,), dtype=np.float32)
            DataStructs.ConvertToNumpyArray(fcfp_bv, fcfp_arr)
            mol_parts.append(fcfp_arr)

        maccs_bv: DataStructs.ExplicitBitVect | None = None
        maccs_arr: FloatArray | None = None
        if self._config.use_maccs:
            maccs_bv = MACCSkeys.GenMACCSKeys(mol)
            maccs_arr = np.zeros((MACCS_BITS,), dtype=np.float32)
            DataStructs.ConvertToNumpyArray(maccs_bv, maccs_arr)
            mol_parts.append(maccs_arr)

        descriptors = _compute_descriptors(mol)[: len(self._config.descriptor_names)]
        mol_parts.append(descriptors)
        single_vec = np.concatenate(mol_parts).astype(np.float32, copy=False)

        return MoleculeFeatures(
            canonical_smiles=canonical,
            ecfp_vector=ecfp_arr,
            ecfp_bitvect=ecfp_bv,
            fcfp_vector=fcfp_arr,
            fcfp_bitvect=fcfp_bv,
            maccs_vector=maccs_arr,
            maccs_bitvect=maccs_bv,
            descriptors=descriptors,
            single_mol_vector=single_vec,
        )

    def featurize_molecule(self, smiles: str) -> MoleculeFeatures:
        return self._featurize_cached(smiles)

    def _compute_sim_vector(
        self,
        feat_a: MoleculeFeatures,
        feat_b: MoleculeFeatures,
    ) -> tuple[FloatArray, float]:
        ecfp_tan = float(DataStructs.TanimotoSimilarity(feat_a.ecfp_bitvect, feat_b.ecfp_bitvect))
        ecfp_dice = float(DataStructs.DiceSimilarity(feat_a.ecfp_bitvect, feat_b.ecfp_bitvect))
        sims: list[float] = [ecfp_tan, ecfp_dice]
        if feat_a.fcfp_bitvect is not None and feat_b.fcfp_bitvect is not None:
            sims.append(
                float(DataStructs.TanimotoSimilarity(feat_a.fcfp_bitvect, feat_b.fcfp_bitvect))
            )
            sims.append(float(DataStructs.DiceSimilarity(feat_a.fcfp_bitvect, feat_b.fcfp_bitvect)))
        if feat_a.maccs_bitvect is not None and feat_b.maccs_bitvect is not None:
            sims.append(
                float(DataStructs.TanimotoSimilarity(feat_a.maccs_bitvect, feat_b.maccs_bitvect))
            )
            sims.append(
                float(DataStructs.DiceSimilarity(feat_a.maccs_bitvect, feat_b.maccs_bitvect))
            )
        return np.asarray(sims, dtype=np.float32), ecfp_tan

    def extract_pair(self, smiles_a: str, smiles_b: str) -> tuple[FloatArray, float]:
        feat_a = self.featurize_molecule(smiles_a)
        feat_b = self.featurize_molecule(smiles_b)

        parts: list[FloatArray] = [
            feat_a.ecfp_vector + feat_b.ecfp_vector,
            feat_a.ecfp_vector * feat_b.ecfp_vector,
        ]
        if feat_a.fcfp_vector is not None and feat_b.fcfp_vector is not None:
            parts.append(feat_a.fcfp_vector + feat_b.fcfp_vector)
            parts.append(feat_a.fcfp_vector * feat_b.fcfp_vector)
        if feat_a.maccs_vector is not None and feat_b.maccs_vector is not None:
            parts.append(feat_a.maccs_vector + feat_b.maccs_vector)
            parts.append(feat_a.maccs_vector * feat_b.maccs_vector)
            parts.append(np.abs(feat_a.maccs_vector - feat_b.maccs_vector))

        desc_mean = 0.5 * (feat_a.descriptors + feat_b.descriptors)
        desc_abs_diff = np.abs(feat_a.descriptors - feat_b.descriptors)
        desc_min = np.minimum(feat_a.descriptors, feat_b.descriptors)
        desc_max = np.maximum(feat_a.descriptors, feat_b.descriptors)

        sim_vec, tanimoto = self._compute_sim_vector(feat_a, feat_b)
        parts.extend([desc_mean, desc_abs_diff, desc_min, desc_max, sim_vec])
        pair_vector = np.concatenate(parts).astype(np.float32, copy=False)
        return pair_vector, tanimoto

    def extract_batch(self, smiles_pairs: list[tuple[str, str]]) -> tuple[FloatArray, list[float]]:
        if not smiles_pairs:
            return np.empty((0, self.feature_dim), dtype=np.float32), []

        matrix = np.empty((len(smiles_pairs), self.feature_dim), dtype=np.float32)
        tanimotos: list[float] = []
        for idx, (smiles_a, smiles_b) in enumerate(smiles_pairs):
            vec, tanimoto = self.extract_pair(smiles_a, smiles_b)
            matrix[idx] = vec
            tanimotos.append(tanimoto)
        return matrix, tanimotos

    def extract_molecule_pairs_batch(
        self,
        smiles_pairs: list[tuple[str, str]],
    ) -> tuple[FloatArray, FloatArray, FloatArray, list[float]]:
        n = len(smiles_pairs)
        sim_dim = self._config.sim_feature_count
        if n == 0:
            return (
                np.empty((0, self.single_mol_dim), dtype=np.float32),
                np.empty((0, self.single_mol_dim), dtype=np.float32),
                np.empty((0, sim_dim), dtype=np.float32),
                [],
            )

        mol_a_mat = np.empty((n, self.single_mol_dim), dtype=np.float32)
        mol_b_mat = np.empty((n, self.single_mol_dim), dtype=np.float32)
        sim_mat = np.empty((n, sim_dim), dtype=np.float32)
        tanimotos: list[float] = []
        for idx, (smiles_a, smiles_b) in enumerate(smiles_pairs):
            feat_a = self.featurize_molecule(smiles_a)
            feat_b = self.featurize_molecule(smiles_b)
            sim_vec, tanimoto = self._compute_sim_vector(feat_a, feat_b)
            mol_a_mat[idx] = feat_a.single_mol_vector
            mol_b_mat[idx] = feat_b.single_mol_vector
            sim_mat[idx] = sim_vec
            tanimotos.append(tanimoto)
        return mol_a_mat, mol_b_mat, sim_mat, tanimotos

    def feature_names(self) -> list[str]:
        bits = self._config.fp_bits
        names = [f"ecfp_sum_{i}" for i in range(bits)]
        names.extend(f"ecfp_and_{i}" for i in range(bits))
        if self._config.fcfp_bits > 0:
            names.extend(f"fcfp_sum_{i}" for i in range(self._config.fcfp_bits))
            names.extend(f"fcfp_and_{i}" for i in range(self._config.fcfp_bits))
        if self._config.use_maccs:
            names.extend(f"maccs_sum_{i}" for i in range(MACCS_BITS))
            names.extend(f"maccs_and_{i}" for i in range(MACCS_BITS))
            names.extend(f"maccs_diff_{i}" for i in range(MACCS_BITS))
        desc_names = self._config.descriptor_names or DESCRIPTOR_NAMES
        for prefix in ("desc_mean", "desc_diff", "desc_min", "desc_max"):
            names.extend(f"{prefix}_{desc}" for desc in desc_names)
        names.extend(["tanimoto_similarity", "dice_similarity"])
        if self._config.fcfp_bits > 0:
            names.extend(["fcfp_tanimoto_similarity", "fcfp_dice_similarity"])
        if self._config.use_maccs:
            names.extend(["maccs_tanimoto_similarity", "maccs_dice_similarity"])
        return names
