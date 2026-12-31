import re
import zlib
import pytest
from fastapi.testclient import TestClient
from sklearn.metrics import accuracy_score, precision_score, recall_score, roc_auc_score
from sklearn.model_selection import train_test_split

from app import FEATURE_COLUMNS, app
from train import load_data, prepare_clean_dataset

client = TestClient(app)

SAMPLE_HEALTHY = {
    "patient_name": "Jane Doe",
    "age": 25.0,
    "sex": 0.0,
    "cp": 0.0,
    "trestbps": 110.0,
    "chol": 160.0,
    "fbs": 0.0,
    "restecg": 0.0,
    "thalach": 180.0,
    "exang": 0.0,
    "oldpeak": 0.0,
    "slope": 0.0,  # Upsloping (canonical UCI code)
    "ca": 0.0,
    "thal": 2.0,   # Normal Blood Flow
}

SAMPLE_HIGHRISK = {
    "patient_name": "John Smith",
    "age": 68.0,
    "sex": 1.0,
    "cp": 3.0,     # Asymptomatic (canonical UCI code)
    "trestbps": 175.0,
    "chol": 340.0,
    "fbs": 1.0,
    "restecg": 2.0,  # Left Ventricular Hypertrophy
    "thalach": 95.0,
    "exang": 1.0,
    "oldpeak": 3.8,
    "slope": 1.0,  # Flat
    "ca": 3.0,
    "thal": 3.0,   # Reversible Defect
}

# Real held-out records from the 20% stratified test split (excluded from training)
HELD_OUT_EXAMPLES = [
    {
        "expected_target": 0,  # No heart disease
        "payload": {
            "patient_name": "HeldOut Healthy 1",
            "age": 51.0, "sex": 0.0, "cp": 2.0, "trestbps": 130.0, "chol": 256.0,
            "fbs": 0.0, "restecg": 2.0, "thalach": 149.0, "exang": 0.0,
            "oldpeak": 0.5, "slope": 0.0, "ca": 0.0, "thal": 2.0,
        },
    },
    {
        "expected_target": 0,  # No heart disease
        "payload": {
            "patient_name": "HeldOut Healthy 2",
            "age": 44.0, "sex": 1.0, "cp": 1.0, "trestbps": 130.0, "chol": 219.0,
            "fbs": 0.0, "restecg": 2.0, "thalach": 188.0, "exang": 0.0,
            "oldpeak": 0.0, "slope": 0.0, "ca": 0.0, "thal": 2.0,
        },
    },
    {
        "expected_target": 1,  # Heart disease present
        "payload": {
            "patient_name": "HeldOut Disease 1",
            "age": 58.0, "sex": 1.0, "cp": 3.0, "trestbps": 128.0, "chol": 216.0,
            "fbs": 0.0, "restecg": 2.0, "thalach": 131.0, "exang": 1.0,
            "oldpeak": 2.2, "slope": 1.0, "ca": 3.0, "thal": 3.0,
        },
    },
    {
        "expected_target": 1,  # Heart disease present
        "payload": {
            "patient_name": "HeldOut Disease 2",
            "age": 62.0, "sex": 1.0, "cp": 3.0, "trestbps": 120.0, "chol": 267.0,
            "fbs": 0.0, "restecg": 0.0, "thalach": 99.0, "exang": 1.0,
            "oldpeak": 1.8, "slope": 1.0, "ca": 2.0, "thal": 3.0,
        },
    },
]


def _extract_pdf_text(pdf_bytes: bytes) -> str:
    """Decompress FlateDecode PDF streams using stdlib zlib to inspect visible text."""
    chunks = [pdf_bytes.decode("latin-1", errors="ignore")]
    for match in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", pdf_bytes, re.DOTALL):
        try:
            chunks.append(zlib.decompress(match.group(1)).decode("latin-1", errors="ignore"))
        except zlib.error:
            pass
    return "\n".join(chunks)


def test_validation_error_on_out_of_range_field():
    invalid_data = dict(SAMPLE_HEALTHY)
    invalid_data["chol"] = 750.0  # > 600

    response = client.post("/predict", json=invalid_data)
    assert response.status_code == 422
    body = response.json()
    assert "detail" in body
    assert "chol (serum cholesterol) must be between 100 and 600 mg/dl" in body["detail"]


def test_validation_error_on_age_and_bp():
    invalid_data = dict(SAMPLE_HEALTHY)
    invalid_data["age"] = 15.0       # < 18
    invalid_data["trestbps"] = 250.0  # > 220

    response = client.post("/predict", json=invalid_data)
    assert response.status_code == 422
    body = response.json()
    assert "age must be between 18 and 100 years" in body["detail"]
    assert "trestbps (resting blood pressure) must be between 80 and 220 mmHg" in body["detail"]


def test_invalid_legacy_sentinel_codes_rejected():
    # ca=4 and thal=0 were missing-value sentinels in legacy heart.csv, not valid clinical codes
    bad_ca = dict(SAMPLE_HEALTHY)
    bad_ca["ca"] = 4.0
    res_ca = client.post("/predict", json=bad_ca)
    assert res_ca.status_code == 422
    assert "ca (number of major vessels) must be between 0 and 3" in res_ca.json()["detail"]

    bad_thal = dict(SAMPLE_HEALTHY)
    bad_thal["thal"] = 0.0
    res_thal = client.post("/predict", json=bad_thal)
    assert res_thal.status_code == 422
    assert "thal (thalassemia) must be between 1 and 3" in res_thal.json()["detail"]

    non_int_cp = dict(SAMPLE_HEALTHY)
    non_int_cp["cp"] = 1.5
    res_cp = client.post("/predict", json=non_int_cp)
    assert res_cp.status_code == 422


def test_valid_prediction():
    response = client.post("/predict", json=SAMPLE_HEALTHY)
    assert response.status_code == 200
    data = response.json()
    assert "probability" in data
    assert "risk_level" in data
    assert data["risk_level"] in ["Low", "Moderate", "High"]
    assert 0.0 <= data["probability"] <= 1.0


def test_healthy_and_highrisk_samples_align_with_risk_direction():
    res_h = client.post("/predict", json=SAMPLE_HEALTHY).json()
    res_r = client.post("/predict", json=SAMPLE_HIGHRISK).json()

    assert res_h["risk_level"] == "Low"
    assert res_h["probability"] < 0.3
    assert res_r["risk_level"] == "High"
    assert res_r["probability"] > 0.7


def test_contributions_field():
    response = client.post("/predict", json=SAMPLE_HEALTHY)
    assert response.status_code == 200
    data = response.json()
    contributions = data["contributions"]
    assert len(contributions) == 13

    for item in contributions:
        assert "feature" in item
        assert "label" in item
        assert "value" in item
        assert "impact" in item
        assert isinstance(item["impact"], float)

    abs_impacts = [abs(c["impact"]) for c in contributions]
    assert abs_impacts == sorted(abs_impacts, reverse=True)


def test_two_different_patients_produce_different_contributions():
    res_h = client.post("/predict", json=SAMPLE_HEALTHY).json()
    res_r = client.post("/predict", json=SAMPLE_HIGHRISK).json()

    assert res_h["risk_level"] != res_r["risk_level"] or res_h["probability"] != res_r["probability"]
    assert res_h["contributions"] != res_r["contributions"]


def test_real_held_out_records_known_diagnoses():
    df = prepare_clean_dataset(load_data())
    X = df[FEATURE_COLUMNS]
    y = df["target"].astype(int)
    X_train, X_test, _, y_test = train_test_split(
        X, y, test_size=0.2, random_state=42, stratify=y
    )

    train_rows = set(map(tuple, X_train.astype(float).to_numpy()))

    # Verify the specific held-out examples were never in training and match known diagnoses
    for case in HELD_OUT_EXAMPLES:
        row_tuple = tuple(float(case["payload"][col]) for col in FEATURE_COLUMNS)
        assert row_tuple not in train_rows, "Held-out test example leaked into training data"

        resp = client.post("/predict", json=case["payload"])
        assert resp.status_code == 200
        prob = resp.json()["probability"]
        if case["expected_target"] == 1:
            assert prob >= 0.5, f"Expected disease probability >= 0.5, got {prob}"
        else:
            assert prob < 0.5, f"Expected non-disease probability < 0.5, got {prob}"

    # Evaluate the full 20% held-out split through the live API
    y_probs = []
    y_preds = []
    for idx in range(len(X_test)):
        row = X_test.iloc[idx]
        payload = {"patient_name": f"HeldOut {idx}"}
        for col in FEATURE_COLUMNS:
            payload[col] = float(row[col])
        res = client.post("/predict", json=payload)
        assert res.status_code == 200
        prob = res.json()["probability"]
        y_probs.append(prob)
        y_preds.append(1 if prob >= 0.5 else 0)

    assert accuracy_score(y_test, y_preds) >= 0.75
    assert precision_score(y_test, y_preds) >= 0.75
    assert recall_score(y_test, y_preds) >= 0.70
    assert roc_auc_score(y_test, y_probs) >= 0.80


def test_generate_report_valid_pdf():
    pred_res = client.post("/predict", json=SAMPLE_HEALTHY)
    pred_data = pred_res.json()

    report_payload = {
        "patient_name": "Jane Doe",
        "patient": SAMPLE_HEALTHY,
        "probability": pred_data["probability"],
        "risk_level": pred_data["risk_level"],
        "contributions": pred_data["contributions"],
    }

    response = client.post("/generate-report", json=report_payload)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/pdf"
    assert "CardioAI_Report_Jane_Doe" in response.headers["content-disposition"]
    assert response.content.startswith(b"%PDF-")
    assert len(response.content) > 1000

    extracted_text = _extract_pdf_text(response.content)
    assert "Learning project, not for medical diagnosis." in extracted_text
