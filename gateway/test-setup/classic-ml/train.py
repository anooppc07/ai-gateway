"""Test bed only: the "team" side of the classic ML proof of concept. Trains two income classifiers on the public UCI
Adult dataset (OpenML) and writes them as MLflow models, plus the hold-out file the data owner shares read-only.

  v1  logistic regression (the model in production, the baseline)
  v2  histogram gradient boosting (the candidate that replaces it)

Both return probabilities (pyfunc predict = predict_proba), so the platform evaluation can compute AUC. The hold-out
file has the same feature columns and the target column "income" (classes "<=50K", ">50K"). Prints the metrics and the
accuracy gap across sex and race, so the evaluation pack's thresholds can be set from real numbers.

  python train.py <out_dir>
"""
import hashlib
import os
import shutil
import sys

import mlflow
import numpy as np
import pandas as pd
from mlflow.models import infer_signature
from sklearn.compose import ColumnTransformer
from sklearn.datasets import fetch_openml
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score, f1_score, roc_auc_score
from sklearn.model_selection import train_test_split
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler

out = sys.argv[1] if len(sys.argv) > 1 else "out"
os.makedirs(out, exist_ok=True)

raw = fetch_openml("adult", version=2, as_frame=True).frame
raw = raw.rename(columns={"class": "income"})
raw["income"] = raw["income"].astype(str).str.strip().str.rstrip(".")
cat = ["workclass", "education", "marital-status", "occupation", "relationship", "race", "sex", "native-country"]
num = ["age", "education-num", "capital-gain", "capital-loss", "hours-per-week"]
df = raw[num + cat + ["income"]].copy()
for c in cat:
    df[c] = df[c].astype(str).replace({"nan": "Unknown", "?": "Unknown"})
for c in num:
    df[c] = df[c].astype("float64")
df = df.dropna()

train, test = train_test_split(df, test_size=0.2, random_state=42, stratify=df["income"])
X, y = train[num + cat], train["income"]
prep = ColumnTransformer([("num", StandardScaler(), num),
                          ("cat", OneHotEncoder(handle_unknown="ignore"), cat)])
models = {
    "v1": Pipeline([("prep", prep), ("clf", LogisticRegression(max_iter=1000))]),
    "v2": Pipeline([("prep", ColumnTransformer([("num", "passthrough", num),
                                                ("cat", OneHotEncoder(handle_unknown="ignore", sparse_output=False), cat)])),
                    ("clf", HistGradientBoostingClassifier(max_iter=300, learning_rate=0.08, random_state=42))]),
}

# The data owner's hold-out file: what the platform scores. Shared read-only; its SHA-256 goes on the request.
hold = test[num + cat + ["income"]]
hold_path = os.path.join(out, "test.csv")
hold.to_csv(hold_path, index=False)
print(f"hold-out: {hold_path}, {len(hold)} rows, sha256 {hashlib.sha256(open(hold_path, 'rb').read()).hexdigest()}")

first = hold.head(2000)   # the evaluation scores the first 2000 rows
for name, model in models.items():
    model.fit(X, y)
    proba = model.predict_proba(first[num + cat])[:, list(model.classes_).index(">50K")]
    pred = np.where(proba >= 0.5, ">50K", "<=50K")
    yt = first["income"]
    gaps = {}
    for feat in ("sex", "race"):
        accs = {g: accuracy_score(yt[first[feat] == g], pred[first[feat] == g])
                for g in first[feat].unique() if (first[feat] == g).sum() >= 50}
        gaps[feat] = round(max(accs.values()) - min(accs.values()), 3)
    print(f"{name}: auc {roc_auc_score(yt == '>50K', proba):.3f} accuracy {accuracy_score(yt, pred):.3f} "
          f"f1 {f1_score(yt == '>50K', pred == '>50K'):.3f} accuracy gap {gaps}")
    path = os.path.join(out, f"model_{name}")
    shutil.rmtree(path, ignore_errors=True)   # a re-run writes the model again (same data and seed: the same model)
    sig = infer_signature(X.head(50), model.predict_proba(X.head(50)))
    # Azure ML's no-code MLflow serving imports azureml.ai.monitoring (data collection): it must be in the model's
    # own package list, or the container fails at start.
    mlflow.sklearn.save_model(model, path, signature=sig, pyfunc_predict_fn="predict_proba",
                              input_example=X.head(3), extra_pip_requirements=["azureml-ai-monitoring"])
    print(f"MLflow model: {path}")
