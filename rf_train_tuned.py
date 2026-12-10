import json
import warnings

import joblib
import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestClassifier
from sklearn.impute import SimpleImputer
from sklearn.metrics import (
    accuracy_score, confusion_matrix, f1_score,
    precision_score, recall_score, roc_auc_score,
)
from sklearn.model_selection import GridSearchCV, StratifiedKFold
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

warnings.filterwarnings("ignore")

RANDOM_STATE = 42
np.random.seed(RANDOM_STATE)

# -------------------- CONFIG --------------------
TRAIN_PATH = "train_dataset.csv"        # use the SAME train file as in the SVM script
TEST_PATH = "test_dataset.csv"
SELECTED_FEATURES_PATH = "selected_features.pkl"

MODEL_OUT = "@rf_model_tuned.pkl"
SCALER_OUT = "@rf_scaler_tuned.pkl"
METRICS_XLSX = "@rf_tuned_results.xlsx"
BEST_PARAMS_JSON = "@rf_best_params.json"

PARAM_GRID = {
    "rf__n_estimators": [200, 500],
    "rf__max_depth": [None, 10, 20],
    "rf__min_samples_leaf": [1, 2, 4],
    "rf__max_features": ["sqrt", "log2"],
}   # 2 x 3 x 3 x 2 = 36 combinations


# -------------------- HELPERS --------------------
def compute_metrics(y_true, y_pred, y_prob):
    return {
        "accuracy": accuracy_score(y_true, y_pred),
        "auc": roc_auc_score(y_true, y_prob),
        "f1": f1_score(y_true, y_pred),
        "precision": precision_score(y_true, y_pred),
        "recall": recall_score(y_true, y_pred),
        "conf_matrix": str(confusion_matrix(y_true, y_pred).tolist()),
    }


def make_search(inner_cv):
    # Imputer + scaler inside the pipeline: fitted on the training part of every
    # CV split only. (RF is scale-invariant, the scaler is kept only so that the
    # saved model/scaler pair stays compatible with the other models' downstream code.)
    # RF n_jobs=1 because the grid search itself is parallel (n_jobs=-1).
    pipe = Pipeline([
        ("imp", SimpleImputer(strategy="median")),
        ("sc", StandardScaler()),
        ("rf", RandomForestClassifier(random_state=RANDOM_STATE, n_jobs=1)),
    ])
    return GridSearchCV(pipe, PARAM_GRID, cv=inner_cv, scoring="roc_auc",
                        n_jobs=-1, refit=True)


# -------------------- 1. LOAD DATA --------------------
print("\nLoading datasets...")
df_train = pd.read_csv(TRAIN_PATH)
df_test = pd.read_csv(TEST_PATH)
selected_features = joblib.load(SELECTED_FEATURES_PATH)

assert "Label" not in selected_features, "Label is inside selected_features (target leakage)"

y_train = df_train["Label"]
y_test = df_test["Label"]
# inf -> NaN first, so medians are computed on finite values only
X_train = df_train[selected_features].replace([np.inf, -np.inf], np.nan)
X_test = df_test[selected_features].replace([np.inf, -np.inf], np.nan)

print("Train:", X_train.shape, "| Test:", X_test.shape)
print("Train labels:", y_train.value_counts().to_dict(),
      "| Test labels:", y_test.value_counts().to_dict())

# -------------------- 2. NESTED CV (honest CV estimate) --------------------
inner_cv = StratifiedKFold(n_splits=5, shuffle=True, random_state=RANDOM_STATE)
outer_cv = StratifiedKFold(n_splits=5, shuffle=True, random_state=RANDOM_STATE + 1)

fold_results = []
print("\nNested 5x5 CV (36-combination grid in every inner loop)...")
for fold, (tr, va) in enumerate(outer_cv.split(X_train, y_train), start=1):
    gs_fold = make_search(inner_cv)
    gs_fold.fit(X_train.iloc[tr], y_train.iloc[tr])
    pred = gs_fold.predict(X_train.iloc[va])
    prob = gs_fold.predict_proba(X_train.iloc[va])[:, 1]
    m = compute_metrics(y_train.iloc[va], pred, prob)
    m["best_params"] = str(gs_fold.best_params_)
    fold_results.append(pd.Series(m, name=f"Fold_{fold}"))
    print(f"  fold {fold}: AUC={m['auc']:.4f}  params={gs_fold.best_params_}")

nested_auc = np.array([float(s["auc"]) for s in fold_results])
print(f"Nested CV AUC: {nested_auc.mean():.4f} +/- {nested_auc.std():.4f}")

# -------------------- 3. FINAL TUNING ON FULL TRAIN --------------------
print("\nGridSearchCV on full training set...")
gs = make_search(inner_cv)
gs.fit(X_train, y_train)
best = {k.replace("rf__", ""): v for k, v in gs.best_params_.items()}
print("Best parameters:", best)
print("Inner-CV AUC (optimistic, used for selection):", round(gs.best_score_, 4))

with open(BEST_PARAMS_JSON, "w") as fh:
    json.dump({
        "best_params": best,
        "inner_cv_roc_auc": float(gs.best_score_),
        "nested_cv_roc_auc_mean": float(nested_auc.mean()),
        "nested_cv_roc_auc_std": float(nested_auc.std()),
    }, fh, indent=2)

# -------------------- 4. FINAL MODEL (same file format as before) --------------------
# Medians and scaler come from the FULL TRAINING set only; test never touches them.
medians = X_train.median()
X_train_f = X_train.fillna(medians)
X_test_f = X_test.fillna(medians)

scaler = StandardScaler().fit(X_train_f)
X_train_s = scaler.transform(X_train_f)
X_test_s = scaler.transform(X_test_f)
joblib.dump(scaler, SCALER_OUT)

final_model = RandomForestClassifier(random_state=RANDOM_STATE, n_jobs=-1, **best)
final_model.fit(X_train_s, y_train)
joblib.dump(final_model, MODEL_OUT)

# In-sample numbers (RF will be ~1.0 here by construction; do not report as performance)
train_metrics = pd.Series(
    compute_metrics(y_train, final_model.predict(X_train_s),
                    final_model.predict_proba(X_train_s)[:, 1]),
    name="Train (in-sample)")

# -------------------- 5. TEST (evaluated once, at the very end) --------------------
test_metrics = pd.Series(
    compute_metrics(y_test, final_model.predict(X_test_s),
                    final_model.predict_proba(X_test_s)[:, 1]),
    name="Test")
print("Test confusion matrix:", test_metrics["conf_matrix"])

# -------------------- 6. SAVE --------------------
result_df = pd.concat(fold_results + [train_metrics, test_metrics], axis=1)
result_df.to_excel(METRICS_XLSX)
print("\nRandom Forest tuning complete.")
print("Metrics:", METRICS_XLSX, "| Model:", MODEL_OUT, "| Scaler:", SCALER_OUT)
