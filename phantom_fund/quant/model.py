"""Purged walk-forward setup classifier with optional LightGBM backend."""
from __future__ import annotations
from typing import Mapping, Sequence
import pickle
from pathlib import Path

class SetupEdgeModel:
    def __init__(self):
        self.model = None
        self.return_model = None
        self.features: list[str] = []
        self.calibration = (1.0, 0.0)
        self.expected_r = 0.0

    def fit(self, rows: Sequence[Mapping], *, label_key: str = "win", r_key: str = "realized_r", folds: int = 5, purge: int = 2):
        if len(rows) < max(30, folds * 5):
            raise ValueError("insufficient labeled setups for purged walk-forward training")
        keys = sorted(k for k, v in rows[0].items() if isinstance(v, (float, int)) and k not in (label_key, r_key))
        if not keys: raise ValueError("no numeric features")
        self.features = keys
        x = [[float(row.get(k, 0)) for k in keys] for row in rows]
        y = [int(bool(row[label_key])) for row in rows]
        try:
            from lightgbm import LGBMClassifier
            estimator = LGBMClassifier(n_estimators=120, max_depth=3, learning_rate=.03, verbosity=-1, random_state=7)
        except ImportError:
            from sklearn.ensemble import HistGradientBoostingClassifier
            estimator = HistGradientBoostingClassifier(max_iter=120, max_leaf_nodes=7, learning_rate=.04, random_state=7)
        # Evaluate forward folds with a purge gap; retain only out-of-fold predictions for calibration.
        step = max(1, len(rows) // folds)
        oof = []
        for fold in range(1, folds):
            end = fold * step
            test_end = min(len(rows), end + step)
            train_idx = list(range(max(0, end - purge)))
            if len(train_idx) < 15 or len({y[i] for i in train_idx}) < 2: continue
            estimator.fit([x[i] for i in train_idx], [y[i] for i in train_idx])
            probs = estimator.predict_proba([x[i] for i in range(end, test_end)])[:, 1]
            oof.extend((float(p), y[i]) for p, i in zip(probs, range(end, test_end)))
        if len({y[i] for i in range(len(y))}) < 2: raise ValueError("training labels must contain wins and losses")
        estimator.fit(x, y); self.model = estimator
        realized = [float(row.get(r_key, 0)) for row in rows]
        from sklearn.ensemble import HistGradientBoostingRegressor
        self.return_model = HistGradientBoostingRegressor(max_iter=100, max_leaf_nodes=7, learning_rate=.04, random_state=7)
        self.return_model.fit(x, realized)
        self.expected_r = sum(realized) / len(realized)
        # Calibration uses bounded affine least-squares on out-of-fold predictions.
        if len(oof) >= 10:
            mp = sum(p for p, _ in oof)/len(oof); my = sum(v for _,v in oof)/len(oof)
            var = sum((p-mp)**2 for p,_ in oof)
            slope = sum((p-mp)*(v-my) for p,v in oof)/var if var else 1.0
            self.calibration = (max(0.1, min(3.0, slope)), max(-0.5, min(0.5, my-slope*mp)))
        return self

    def save(self, path: str | Path) -> None:
        if self.model is None: raise ValueError("cannot save an untrained setup model")
        with Path(path).open("wb") as f: pickle.dump(self, f)

    @classmethod
    def load(cls, path: str | Path) -> "SetupEdgeModel":
        with Path(path).open("rb") as f: model = pickle.load(f)
        if not isinstance(model, cls) or model.model is None: raise ValueError("invalid setup model artifact")
        return model

    def predict_setup_edge(self, features: Mapping) -> dict[str, float]:
        if self.model is None: return {"win_prob": 0.5, "expected_r": 0.0}
        raw = float(self.model.predict_proba([[float(features.get(k, 0)) for k in self.features]])[0][1])
        slope, intercept = self.calibration
        prob = max(0.0, min(1.0, slope * raw + intercept))
        predicted_r = float(self.return_model.predict([[float(features.get(k, 0)) for k in self.features]])[0]) if self.return_model else self.expected_r
        return {"win_prob": prob, "expected_r": predicted_r}


_default_model = SetupEdgeModel()
def predict_setup_edge(features: Mapping) -> dict[str, float]:
    return _default_model.predict_setup_edge(features)
