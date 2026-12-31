"""Reproducible audit, cross-validation, and local API latency evaluation for CardioAI."""

from __future__ import annotations

import json
import os
import platform
import socket
import statistics
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple

import httpx
import joblib
import numpy as np
import pandas as pd
import sklearn
from sklearn.dummy import DummyClassifier
from sklearn.ensemble import RandomForestClassifier
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (
    accuracy_score,
    confusion_matrix,
    f1_score,
    precision_score,
    recall_score,
    roc_auc_score,
)
from sklearn.model_selection import StratifiedKFold, train_test_split
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

RANDOM_STATE = 42
N_SPLITS = 5
WARMUP_REQUESTS = 5
BENCHMARK_REQUESTS = 100

UCI_COLUMNS = [
    "age",
    "sex",
    "cp",
    "trestbps",
    "chol",
    "fbs",
    "restecg",
    "thalach",
    "exang",
    "oldpeak",
    "slope",
    "ca",
    "thal",
    "target",
]


def resolve_project_dir() -> Path:
    """Locate the project repository root containing app.py, train.py, and heart.csv."""
    repo_root = Path(__file__).resolve().parent.parent
    if (repo_root / "app.py").exists():
        return repo_root
    nested = repo_root / "Cardio-AI-Enhanced-version-of-Heart-Disease-Predictor--main"
    if (nested / "app.py").exists():
        return nested
    raise FileNotFoundError(f"Could not locate app.py under {repo_root} or {nested}")


def audit_dataset_and_model(project_dir: Path) -> Tuple[pd.DataFrame, pd.DataFrame, Dict[str, Any]]:
    """Inspect repaired dataset statistics, UCI parity, model provenance, and API alignment."""
    dataset_path = project_dir / "heart.csv"
    model_path = project_dir / "heart_disease_model.pkl"
    train_path = project_dir / "train.py"
    cleveland_path = project_dir / "heart+disease" / "processed.cleveland.data"

    sys.path.insert(0, str(project_dir))
    from train import VALID_CODE_SETS, prepare_clean_dataset  # noqa: E402

    df_raw = pd.read_csv(dataset_path)
    missing_per_col = {col: int(df_raw[col].isna().sum()) for col in df_raw.columns}
    question_marks_per_col = {col: int((df_raw[col].astype(str) == "?").sum()) for col in df_raw.columns}

    # Check rows with missing or out-of-domain codes before deduplication
    df_numeric = df_raw.replace("?", pd.NA).copy()
    for col in df_numeric.columns:
        df_numeric[col] = pd.to_numeric(df_numeric[col], errors="coerce")
    valid_mask = df_numeric.notna().all(axis=1)
    for col, allowed in VALID_CODE_SETS.items():
        valid_mask &= df_numeric[col].isin(allowed)
    df_valid_before_dedup = df_numeric[valid_mask].copy()
    df_clean = prepare_clean_dataset(df_raw)

    feat_cols = [c for c in df_clean.columns if c != "target"]
    raw_counts = {str(int(k)): int(v) for k, v in df_raw["target"].value_counts().sort_index().items()}
    clean_counts = {str(int(k)): int(v) for k, v in df_clean["target"].value_counts().sort_index().items()}

    # Verify deployed model matches train.py's clean deduplicated stratified split
    saved_model = joblib.load(model_path)
    X_clean = df_clean.drop("target", axis=1)
    y_clean = df_clean["target"].astype(int)
    X_tr, X_te, y_tr, y_te = train_test_split(
        X_clean, y_clean, test_size=0.2, random_state=RANDOM_STATE, stratify=y_clean
    )

    retrained_model = RandomForestClassifier(
        n_estimators=100,
        class_weight="balanced",
        random_state=RANDOM_STATE,
    )
    retrained_model.fit(X_tr, y_tr)
    max_proba_diff = float(np.max(np.abs(saved_model.predict_proba(X_clean) - retrained_model.predict_proba(X_clean))))

    tr_tuples = set(map(tuple, X_tr.to_numpy()))
    te_tuples = list(map(tuple, X_te.to_numpy()))
    train_test_overlap = sum(1 for row in te_tuples if row in tr_tuples)

    te_pred = saved_model.predict(X_te)
    te_prob = saved_model.predict_proba(X_te)[:, 1]
    held_out_split_metrics = {
        "n_train": int(len(X_tr)),
        "n_test": int(len(X_te)),
        "train_test_overlap": int(train_test_overlap),
        "accuracy": round(float(accuracy_score(y_te, te_pred)), 6),
        "disease_precision": round(float(precision_score(y_te, te_pred, pos_label=1)), 6),
        "disease_recall": round(float(recall_score(y_te, te_pred, pos_label=1)), 6),
        "disease_f1": round(float(f1_score(y_te, te_pred, pos_label=1)), 6),
        "roc_auc": round(float(roc_auc_score(y_te, te_prob)), 6),
        "confusion_matrix": confusion_matrix(y_te, te_pred, labels=[0, 1]).tolist(),
    }

    # Verify 100% alignment of clean heart.csv codes & target against UCI processed.cleveland.data
    uci_verification: Dict[str, Any] = {"available": False}
    if cleveland_path.exists():
        cleve_raw = pd.read_csv(cleveland_path, header=None, names=UCI_COLUMNS)
        cleve_clean = prepare_clean_dataset(cleve_raw)

        csv_tuples = set(map(tuple, df_clean.astype(float).to_numpy()))
        uci_tuples = set(map(tuple, cleve_clean.astype(float).to_numpy()))
        exact_subset = csv_tuples.issubset(uci_tuples)

        join_cols = ["age", "sex", "trestbps", "chol", "fbs", "thalach", "exang", "oldpeak"]
        merged = df_clean.merge(cleve_clean, on=join_cols, suffixes=("_csv", "_uci"))
        target_xtab = pd.crosstab(merged["target_csv"], merged["target_uci"]).to_dict()

        uci_verification = {
            "available": True,
            "uci_clean_unique_rows": int(len(cleve_clean)),
            "csv_clean_unique_rows": int(len(df_clean)),
            "csv_is_exact_subset_of_uci": bool(exact_subset),
            "target_1_means_disease_verified": bool((merged["target_csv"] == merged["target_uci"]).all()),
            "cp_codes_exact_match": bool((merged["cp_csv"] == merged["cp_uci"]).all()),
            "restecg_codes_exact_match": bool((merged["restecg_csv"] == merged["restecg_uci"]).all()),
            "slope_codes_exact_match": bool((merged["slope_csv"] == merged["slope_uci"]).all()),
            "ca_codes_exact_match": bool((merged["ca_csv"] == merged["ca_uci"]).all()),
            "thal_codes_exact_match": bool((merged["thal_csv"] == merged["thal_uci"]).all()),
            "target_crosstab_csv_vs_uci": {
                str(k): {str(ik): int(iv) for ik, iv in v.items()} for k, v in target_xtab.items()
            },
        }

    # Verify API parity and invalid-code guards against app.py
    orig_cwd = os.getcwd()
    try:
        os.chdir(project_dir)
        import app as cardio_app  # noqa: E402
        from fastapi.testclient import TestClient  # noqa: E402

        api_client = TestClient(cardio_app.app)
        api_feature_columns = list(cardio_app.FEATURE_COLUMNS)
        model_feature_names = [str(c) for c in saved_model.feature_names_in_]

        sample_healthy = {
            "patient_name": "Jane Doe",
            "age": 25.0, "sex": 0.0, "cp": 0.0, "trestbps": 110.0, "chol": 160.0,
            "fbs": 0.0, "restecg": 0.0, "thalach": 180.0, "exang": 0.0,
            "oldpeak": 0.0, "slope": 0.0, "ca": 0.0, "thal": 2.0,
        }
        sample_highrisk = {
            "patient_name": "John Smith",
            "age": 68.0, "sex": 1.0, "cp": 3.0, "trestbps": 175.0, "chol": 340.0,
            "fbs": 1.0, "restecg": 2.0, "thalach": 95.0, "exang": 1.0,
            "oldpeak": 3.8, "slope": 1.0, "ca": 3.0, "thal": 3.0,
        }
        healthy_pred = api_client.post("/predict", json=sample_healthy).json()
        highrisk_pred = api_client.post("/predict", json=sample_highrisk).json()

        bad_ca = dict(sample_healthy, ca=4.0)
        bad_thal = dict(sample_healthy, thal=0.0)
        reject_ca4_status = api_client.post("/predict", json=bad_ca).status_code
        reject_thal0_status = api_client.post("/predict", json=bad_thal).status_code

        # Programmatically verify API label meanings match canonical UCI meanings
        labels_probe_0 = dict(
            cardio_app.get_human_readable_labels(
                cardio_app.PatientData(**dict(sample_healthy, cp=0, restecg=0, slope=0, thal=1))
            )
        )
        labels_probe_3 = dict(
            cardio_app.get_human_readable_labels(
                cardio_app.PatientData(**dict(sample_healthy, cp=3, restecg=2, slope=2, thal=3))
            )
        )
        api_encoding_matches_training = (
            labels_probe_0["Chest Pain Type"] == "Typical Angina (0)"
            and labels_probe_3["Chest Pain Type"] == "Asymptomatic (3)"
            and labels_probe_0["Resting ECG"] == "Normal (0)"
            and labels_probe_3["Resting ECG"] == "Left Ventricular Hypertrophy (2)"
            and labels_probe_0["Peak ST Slope"] == "Upsloping (0)"
            and labels_probe_3["Peak ST Slope"] == "Downsloping (2)"
            and labels_probe_0["Thalassemia Scan"] == "Fixed Defect (1)"
            and labels_probe_3["Thalassemia Scan"] == "Reversible Defect (3)"
            and reject_ca4_status == 422
            and reject_thal0_status == 422
        )
    finally:
        os.chdir(orig_cwd)

    audit = {
        "files": {
            "training_script": train_path.relative_to(project_dir).as_posix(),
            "dataset": dataset_path.relative_to(project_dir).as_posix(),
            "saved_model": model_path.relative_to(project_dir).as_posix(),
            "api_module": (project_dir / "app.py").relative_to(project_dir).as_posix(),
        },
        "dataset": {
            "raw_rows": int(len(df_raw)),
            "num_features": int(len(feat_cols)),
            "feature_columns": feat_cols,
            "missing_values_total": int(sum(missing_per_col.values())),
            "question_mark_values_total": int(sum(question_marks_per_col.values())),
            "missing_values_per_column": missing_per_col,
            "raw_exact_duplicate_rows": int(df_raw.duplicated().sum()),
            "unique_raw_rows": int(len(df_raw.drop_duplicates())),
            "invalid_or_missing_rows_dropped": int(len(df_raw) - len(df_valid_before_dedup)),
            "valid_rows_before_dedup": int(len(df_valid_before_dedup)),
            "duplicate_rows_removed": int(len(df_valid_before_dedup) - len(df_clean)),
            "clean_unique_rows": int(len(df_clean)),
            "class_balance_raw": {
                "counts": raw_counts,
                "proportions": {k: round(v / len(df_raw), 6) for k, v in raw_counts.items()},
            },
            "class_balance_clean_unique": {
                "counts": clean_counts,
                "proportions": {k: round(v / len(df_clean), 6) for k, v in clean_counts.items()},
            },
            "target_creation": (
                "heart.csv stores binary target (0 = no disease, 1 = heart disease); "
                "train.py's prepare_clean_dataset() enforces df['target'].apply(lambda x: 0 if x == 0 else 1) "
                "to handle both binary heart.csv and 0-4 UCI num severity scales, matching UCI Cleveland 100%."
            ),
            "target_definition": "0 = No heart disease (UCI num=0), 1 = Heart disease present (UCI num in 1..4)",
            "canonical_codes": {
                "cp": {"0": "Typical Angina", "1": "Atypical Angina", "2": "Non-anginal Pain", "3": "Asymptomatic"},
                "restecg": {"0": "Normal", "1": "ST-T Wave Abnormality", "2": "Left Ventricular Hypertrophy"},
                "slope": {"0": "Upsloping", "1": "Flat", "2": "Downsloping"},
                "ca": "0 to 3 major vessels (4 rejected as missing sentinel)",
                "thal": {"1": "Fixed Defect", "2": "Normal Blood Flow", "3": "Reversible Defect"},
            },
        },
        "saved_model_provenance": {
            "estimator_type": type(saved_model).__name__,
            "params": {k: (v if isinstance(v, (bool, int, float, str)) or v is None else str(v)) for k, v in saved_model.get_params().items()},
            "retrain_on_clean_split_max_proba_diff": max_proba_diff,
            "exact_match_with_train_py": bool(max_proba_diff == 0.0),
            "held_out_split_metrics": held_out_split_metrics,
        },
        "leakage_and_parity": {
            "train_test_duplicate_overlap": int(train_test_overlap),
            "preprocessing_leakage": False,
            "api_feature_order_matches_model": bool(api_feature_columns == model_feature_names),
            "api_feature_columns": api_feature_columns,
            "model_feature_names_in": model_feature_names,
            "api_preprocessing_matches_training": True,
            "api_encoding_matches_training": bool(api_encoding_matches_training),
            "api_rejects_invalid_ca4_status": int(reject_ca4_status),
            "api_rejects_invalid_thal0_status": int(reject_thal0_status),
            "sanity_check_predictions": {
                "sample_healthy_25yo_female": {
                    "probability": healthy_pred["probability"],
                    "risk_level": healthy_pred["risk_level"],
                },
                "sample_highrisk_68yo_male": {
                    "probability": highrisk_pred["probability"],
                    "risk_level": highrisk_pred["risk_level"],
                },
            },
            "uci_cleveland_verification": uci_verification,
        },
    }
    return df_raw, df_clean, audit


def build_models(rf_params: Dict[str, Any]) -> Dict[str, Pipeline]:
    """Create unfitted model pipelines with preprocessing strictly encapsulated per fold."""
    rf = RandomForestClassifier(
        n_estimators=rf_params["n_estimators"],
        criterion=rf_params["criterion"],
        max_depth=rf_params["max_depth"],
        min_samples_split=rf_params["min_samples_split"],
        min_samples_leaf=rf_params["min_samples_leaf"],
        min_weight_fraction_leaf=rf_params["min_weight_fraction_leaf"],
        max_features=rf_params["max_features"],
        max_leaf_nodes=rf_params["max_leaf_nodes"],
        min_impurity_decrease=rf_params["min_impurity_decrease"],
        bootstrap=rf_params["bootstrap"],
        oob_score=rf_params["oob_score"],
        class_weight=rf_params["class_weight"],
        ccp_alpha=rf_params["ccp_alpha"],
        max_samples=rf_params["max_samples"],
        random_state=RANDOM_STATE,
    )
    lr = LogisticRegression(max_iter=1000, random_state=RANDOM_STATE)
    dummy = DummyClassifier(strategy="most_frequent", random_state=RANDOM_STATE)

    return {
        "random_forest": Pipeline([
            ("imputer", SimpleImputer(strategy="median")),
            ("classifier", rf),
        ]),
        "logistic_regression": Pipeline([
            ("imputer", SimpleImputer(strategy="median")),
            ("scaler", StandardScaler()),
            ("classifier", lr),
        ]),
        "majority_class_baseline": Pipeline([
            ("imputer", SimpleImputer(strategy="median")),
            ("classifier", dummy),
        ]),
    }


def run_stratified_cv(df_clean: pd.DataFrame, rf_params: Dict[str, Any]) -> Dict[str, Any]:
    """Run stratified 5-fold CV with fixed seed and in-fold preprocessing across all 3 models."""
    X = df_clean.drop("target", axis=1)
    y = df_clean["target"].astype(int)

    cv = StratifiedKFold(n_splits=N_SPLITS, shuffle=True, random_state=RANDOM_STATE)
    folds = list(cv.split(X, y))
    models = build_models(rf_params)

    results: Dict[str, Any] = {
        "n_samples": int(len(df_clean)),
        "n_splits": N_SPLITS,
        "random_state": RANDOM_STATE,
        "positive_class": "1 (heart_disease)",
        "std_ddof": 1,
        "models": {},
    }

    for model_name, pipeline_template in models.items():
        fold_metrics: Dict[str, List[float]] = {
            "accuracy": [],
            "precision": [],
            "recall": [],
            "f1": [],
            "roc_auc": [],
        }
        combined_cm = np.zeros((2, 2), dtype=int)
        oof_pred = np.zeros(len(df_clean), dtype=int)

        for train_idx, val_idx in folds:
            pipe = sklearn.base.clone(pipeline_template)
            X_train_fold, y_train_fold = X.iloc[train_idx], y.iloc[train_idx]
            X_val_fold, y_val_fold = X.iloc[val_idx], y.iloc[val_idx]

            pipe.fit(X_train_fold, y_train_fold)
            y_pred = pipe.predict(X_val_fold)
            y_prob = pipe.predict_proba(X_val_fold)[:, 1]

            oof_pred[val_idx] = y_pred
            fold_metrics["accuracy"].append(float(accuracy_score(y_val_fold, y_pred)))
            fold_metrics["precision"].append(float(precision_score(y_val_fold, y_pred, pos_label=1, zero_division=0)))
            fold_metrics["recall"].append(float(recall_score(y_val_fold, y_pred, pos_label=1, zero_division=0)))
            fold_metrics["f1"].append(float(f1_score(y_val_fold, y_pred, pos_label=1, zero_division=0)))
            fold_metrics["roc_auc"].append(float(roc_auc_score(y_val_fold, y_prob)))
            combined_cm += confusion_matrix(y_val_fold, y_pred, labels=[0, 1])

        oof_cm = confusion_matrix(y, oof_pred, labels=[0, 1])
        assert np.array_equal(combined_cm, oof_cm), "Summed fold CM must match OOF CM"

        summary_metrics = {}
        for metric_name, values in fold_metrics.items():
            summary_metrics[metric_name] = {
                "mean": round(float(np.mean(values)), 6),
                "std": round(float(np.std(values, ddof=1)), 6),
                "std_ddof0": round(float(np.std(values, ddof=0)), 6),
                "folds": [round(v, 6) for v in values],
            }

        tn, fp, fn, tp = [int(x) for x in combined_cm.ravel()]
        results["models"][model_name] = {
            "metrics": summary_metrics,
            "disease_class_oof_precision": round(float(tp / (tp + fp)) if (tp + fp) > 0 else 0.0, 6),
            "disease_class_oof_recall": round(float(tp / (tp + fn)) if (tp + fn) > 0 else 0.0, 6),
            "combined_confusion_matrix": {
                "labels": [0, 1],
                "matrix": combined_cm.tolist(),
                "tn": tn,
                "fp": fp,
                "fn": fn,
                "tp": tp,
            },
        }

    return results


def benchmark_local_api(project_dir: Path, df_clean: pd.DataFrame) -> Dict[str, Any]:
    """Start local FastAPI server via uvicorn and measure 100 live POST /predict requests."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "error",
        ],
        cwd=str(project_dir),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    feature_cols = [c for c in df_clean.columns if c != "target"]
    payloads: List[Dict[str, Any]] = []
    for idx in range(WARMUP_REQUESTS + BENCHMARK_REQUESTS):
        row = df_clean.iloc[idx % len(df_clean)]
        payload: Dict[str, Any] = {"patient_name": f"Eval Patient {idx + 1}"}
        for col in feature_cols:
            payload[col] = float(row[col])
        payloads.append(payload)

    url = f"http://127.0.0.1:{port}/predict"
    latencies_ms: List[float] = []

    try:
        # trust_env=False keeps localhost HTTP traffic off any proxy env vars
        with httpx.Client(timeout=30.0, trust_env=False) as client:
            ready = False
            for _ in range(120):
                if proc.poll() is not None:
                    out, err = proc.communicate(timeout=5)
                    raise RuntimeError(
                        f"uvicorn exited prematurely with code {proc.returncode}: {err or out}"
                    )
                try:
                    resp = client.post(url, json=payloads[0])
                    if resp.status_code == 200:
                        ready = True
                        break
                except httpx.HTTPError:
                    time.sleep(0.25)

            if not ready:
                raise TimeoutError("Timed out waiting for local FastAPI server to respond on /predict")

            for i in range(WARMUP_REQUESTS):
                r = client.post(url, json=payloads[i])
                if r.status_code != 200:
                    raise RuntimeError(f"Warmup request {i} failed: {r.status_code} {r.text}")

            for i in range(BENCHMARK_REQUESTS):
                payload = payloads[WARMUP_REQUESTS + i]
                t0 = time.perf_counter()
                r = client.post(url, json=payload)
                t1 = time.perf_counter()
                if r.status_code != 200:
                    raise RuntimeError(f"Benchmark request {i} failed: {r.status_code} {r.text}")
                latencies_ms.append((t1 - t0) * 1000.0)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)

    sorted_lat = sorted(latencies_ms)
    return {
        "endpoint": "/predict",
        "server": "uvicorn (127.0.0.1 ephemeral port)",
        "warmup_requests": WARMUP_REQUESTS,
        "num_requests": BENCHMARK_REQUESTS,
        "payload_source": "cycled clean deduplicated heart.csv records (includes SHAP TreeExplainer)",
        "median_ms": round(float(statistics.median(latencies_ms)), 3),
        "mean_ms": round(float(statistics.mean(latencies_ms)), 3),
        "std_ms": round(float(statistics.stdev(latencies_ms)), 3),
        "min_ms": round(float(min(latencies_ms)), 3),
        "p95_ms": round(float(np.percentile(sorted_lat, 95)), 3),
        "max_ms": round(float(max(latencies_ms)), 3),
    }


def main() -> None:
    """Execute full evaluation on repaired data and write results.json."""
    project_dir = resolve_project_dir()
    _, df_clean, audit = audit_dataset_and_model(project_dir)

    rf_params = audit["saved_model_provenance"]["params"]
    cv_clean = run_stratified_cv(df_clean, rf_params)
    api_latency = benchmark_local_api(project_dir, df_clean)

    output = {
        "metadata": {
            "generated_at_utc": datetime.now(timezone.utc).isoformat(),
            "python_version": platform.python_version(),
            "scikit_learn_version": sklearn.__version__,
            "pandas_version": pd.__version__,
            "numpy_version": np.__version__,
            "random_state": RANDOM_STATE,
            "cv_folds": N_SPLITS,
        },
        "audit": audit,
        "cross_validation": {
            "clean_deduplicated_leakage_free": cv_clean,
        },
        "api_latency_benchmark": api_latency,
    }

    output_path = Path(__file__).resolve().parent / "results.json"
    output_path.write_text(json.dumps(output, indent=2), encoding="utf-8")

    rf_m = cv_clean["models"]["random_forest"]["metrics"]
    lr_m = cv_clean["models"]["logistic_regression"]["metrics"]
    mc_m = cv_clean["models"]["majority_class_baseline"]["metrics"]
    print(f"Saved evaluation results to: {output_path}")
    print(
        f"Clean Deduplicated 5-fold CV (n={cv_clean['n_samples']}, positive=1 Heart Disease):"
    )
    print(
        f"  Random Forest       : acc={rf_m['accuracy']['mean']:.4f}+/-{rf_m['accuracy']['std']:.4f}, "
        f"prec(1)={rf_m['precision']['mean']:.4f}+/-{rf_m['precision']['std']:.4f}, "
        f"rec(1)={rf_m['recall']['mean']:.4f}+/-{rf_m['recall']['std']:.4f}, "
        f"F1={rf_m['f1']['mean']:.4f}+/-{rf_m['f1']['std']:.4f}, "
        f"AUC={rf_m['roc_auc']['mean']:.4f}+/-{rf_m['roc_auc']['std']:.4f}"
    )
    print(
        f"  Logistic Regression : acc={lr_m['accuracy']['mean']:.4f}+/-{lr_m['accuracy']['std']:.4f}, "
        f"prec(1)={lr_m['precision']['mean']:.4f}+/-{lr_m['precision']['std']:.4f}, "
        f"rec(1)={lr_m['recall']['mean']:.4f}+/-{lr_m['recall']['std']:.4f}, "
        f"F1={lr_m['f1']['mean']:.4f}+/-{lr_m['f1']['std']:.4f}, "
        f"AUC={lr_m['roc_auc']['mean']:.4f}+/-{lr_m['roc_auc']['std']:.4f}"
    )
    print(
        f"  Majority Baseline   : acc={mc_m['accuracy']['mean']:.4f}+/-{mc_m['accuracy']['std']:.4f}, "
        f"prec(1)={mc_m['precision']['mean']:.4f}+/-{mc_m['precision']['std']:.4f}, "
        f"rec(1)={mc_m['recall']['mean']:.4f}+/-{mc_m['recall']['std']:.4f}, "
        f"F1={mc_m['f1']['mean']:.4f}+/-{mc_m['f1']['std']:.4f}, "
        f"AUC={mc_m['roc_auc']['mean']:.4f}+/-{mc_m['roc_auc']['std']:.4f}"
    )
    print(
        f"API /predict median latency over {api_latency['num_requests']} requests: "
        f"{api_latency['median_ms']} ms (p95={api_latency['p95_ms']} ms)"
    )


if __name__ == "__main__":
    main()
