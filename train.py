import os
import pandas as pd
from sklearn.model_selection import train_test_split
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import (
    accuracy_score,
    classification_report,
    confusion_matrix,
    precision_score,
    recall_score,
)
import joblib

# Configuration (all paths resolved relative to this script's directory)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOCAL_DATA = os.path.join(BASE_DIR, "heart.csv")
LOCAL_UCI_DATA = os.path.join(BASE_DIR, "heart+disease", "processed.cleveland.data")
UCI_URL = "https://archive.ics.uci.edu/ml/machine-learning-databases/heart-disease/processed.cleveland.data"
MODEL_NAME = os.path.join(BASE_DIR, "heart_disease_model.pkl")

COLUMNS = [
    "age", "sex", "cp", "trestbps", "chol", "fbs", "restecg",
    "thalach", "exang", "oldpeak", "slope", "ca", "thal", "target",
]

# Canonical feature codes aligned with UCI Cleveland meanings, API (app.py), and UI form:
# - cp:      0 = Typical Angina, 1 = Atypical Angina, 2 = Non-anginal Pain, 3 = Asymptomatic
# - restecg: 0 = Normal, 1 = ST-T Wave Abnormality, 2 = Left Ventricular Hypertrophy
# - slope:   0 = Upsloping, 1 = Flat, 2 = Downsloping
# - ca:      0..3 major vessels (4 is an invalid missing sentinel in legacy CSV exports)
# - thal:    1 = Fixed Defect, 2 = Normal Blood Flow, 3 = Reversible Defect (0 is invalid missing sentinel)
# - target:  0 = No heart disease, 1 = Heart disease present
VALID_CODE_SETS = {
    "sex": {0, 1},
    "cp": {0, 1, 2, 3},
    "fbs": {0, 1},
    "restecg": {0, 1, 2},
    "exang": {0, 1},
    "slope": {0, 1, 2},
    "ca": {0, 1, 2, 3},
    "thal": {1, 2, 3},
    "target": {0, 1},
}

UCI_CP_MAP = {1: 0, 2: 1, 3: 2, 4: 3}
UCI_SLOPE_MAP = {1: 0, 2: 1, 3: 2}
UCI_THAL_MAP = {6: 1, 3: 2, 7: 3}


def load_data():
    if os.path.exists(LOCAL_DATA):
        print(f"Loading local dataset from {LOCAL_DATA}...")
        try:
            first_row = pd.read_csv(LOCAL_DATA, nrows=0)
            if "age" in first_row.columns:
                return pd.read_csv(LOCAL_DATA)
            return pd.read_csv(LOCAL_DATA, header=None, names=COLUMNS)
        except Exception as e:
            print(f"Error loading local file: {e}. Falling back to UCI Cleveland.")

    if os.path.exists(LOCAL_UCI_DATA):
        print(f"Loading local UCI Cleveland dataset from {LOCAL_UCI_DATA}...")
        return pd.read_csv(LOCAL_UCI_DATA, header=None, names=COLUMNS)

    print(f"Downloading dataset from UCI repository: {UCI_URL}")
    try:
        return pd.read_csv(UCI_URL, header=None, names=COLUMNS)
    except Exception as e:
        print(f"Failed to download dataset: {e}")
        return None


def prepare_clean_dataset(raw_df: pd.DataFrame) -> pd.DataFrame:
    """Clean missing/invalid values, normalize UCI codes if needed, and deduplicate."""
    df = raw_df.copy()
    df = df.replace("?", pd.NA)
    for col in COLUMNS:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna().copy()

    # Detect raw UCI Cleveland encoding (cp in 1..4 or thal in 3,6,7) and map to canonical codes
    is_uci_encoding = df["cp"].isin([4]).any() or df["thal"].isin([6, 7]).any() or df["slope"].isin([3]).any()
    if is_uci_encoding:
        print("Detected raw UCI Cleveland coding; mapping cp, slope, thal, and target to canonical codes...")
        df["cp"] = df["cp"].map(UCI_CP_MAP)
        df["slope"] = df["slope"].map(UCI_SLOPE_MAP)
        df["thal"] = df["thal"].map(UCI_THAL_MAP)
        df["target"] = df["target"].apply(lambda x: 0 if x == 0 else 1)
    else:
        df["target"] = df["target"].apply(lambda x: 0 if x == 0 else 1)

    df = df.dropna().copy()

    # Filter out invalid category/sentinel values (e.g., legacy ca=4 or thal=0)
    for col, allowed in VALID_CODE_SETS.items():
        df = df[df[col].isin(allowed)]

    # Remove duplicate rows BEFORE any train/test split to prevent data leakage
    before_dedup = len(df)
    df = df.drop_duplicates().reset_index(drop=True)
    removed_dups = before_dedup - len(df)
    print(f"Valid rows before deduplication: {before_dedup}; removed {removed_dups} duplicate rows -> {len(df)} unique records.")
    return df


def main():
    raw_df = load_data()
    if raw_df is None:
        print("Error: Could not obtain dataset. Please ensure heart.csv is present or internet connection is available.")
        return

    print("Preprocessing data...")
    df = prepare_clean_dataset(raw_df)

    X = df.drop("target", axis=1)
    y = df["target"].astype(int)

    print(f"Class balance (0=No Disease, 1=Heart Disease): {y.value_counts().sort_index().to_dict()}")
    print(f"Training stratified split (Total unique samples: {len(df)})...")
    X_train, X_test, y_train, y_test = train_test_split(
        X, y, test_size=0.2, random_state=42, stratify=y
    )

    print("Training Random Forest model...")
    model = RandomForestClassifier(n_estimators=100, class_weight="balanced", random_state=42)
    model.fit(X_train, y_train)

    y_pred = model.predict(X_test)
    print("\nHeld-Out Test Metrics (n={}):".format(len(y_test)))
    print(f"Accuracy:  {accuracy_score(y_test, y_pred):.4f}")
    print(f"Precision (disease=1): {precision_score(y_test, y_pred):.4f}")
    print(f"Recall (disease=1):    {recall_score(y_test, y_pred):.4f}")
    print("\nConfusion Matrix:\n", confusion_matrix(y_test, y_pred))
    print("\nClassification Report:\n", classification_report(y_test, y_pred))

    joblib.dump(model, MODEL_NAME)
    print(f"Model successfully trained and saved as '{MODEL_NAME}'!")


if __name__ == "__main__":
    main()
