import os
from functools import lru_cache

import joblib
from django.conf import settings


MODEL_DIR = os.path.join(settings.BASE_DIR, "core", "ml_models")
DEFAULT_DISTILBERT_MODEL_DIR = os.path.join(MODEL_DIR, "distilbert")
LEGACY_DISTILBERT_MODEL_DIR = os.path.join(MODEL_DIR, "distilbert_sentiment")
DISTILBERT_MODEL_DIR = os.environ.get("DISTILBERT_SENTIMENT_MODEL_DIR", DEFAULT_DISTILBERT_MODEL_DIR)


def _normalize_label(label):
    normalized = str(label or "").strip().lower()
    if normalized in {"pos", "positive", "label_1", "1"}:
        return "positive"
    if normalized in {"neg", "negative", "label_0", "0"}:
        return "negative"
    return normalized or "other"


@lru_cache(maxsize=1)
def _load_distilbert_pipeline():
    model_dir = DISTILBERT_MODEL_DIR
    if not os.path.isdir(model_dir) and os.path.isdir(LEGACY_DISTILBERT_MODEL_DIR):
        model_dir = LEGACY_DISTILBERT_MODEL_DIR
    if not os.path.isdir(model_dir):
        return None
    try:
        from transformers import pipeline
    except ImportError:
        return None

    return pipeline(
        "text-classification",
        model=model_dir,
        tokenizer=model_dir,
        top_k=None,
        truncation=True,
    )


@lru_cache(maxsize=1)
def _load_legacy_model():
    tfidf = joblib.load(os.path.join(MODEL_DIR, "tfidf_vectorizer.joblib"))
    model = joblib.load(os.path.join(MODEL_DIR, "naive_bayes_model.joblib"))
    return tfidf, model


def sentiment_backend_name():
    if _load_distilbert_pipeline() is not None:
        return "DistilBERT"
    return "TF-IDF Naive Bayes"


def configured_sentiment_backend_name():
    if os.path.isdir(DISTILBERT_MODEL_DIR) or os.path.isdir(LEGACY_DISTILBERT_MODEL_DIR):
        return "DistilBERT"
    return "TF-IDF Naive Bayes"


def predict_sentiment(text):
    cleaned_text = (text or "").strip()
    distilbert = _load_distilbert_pipeline()
    if distilbert is not None:
        result = distilbert(cleaned_text[:4000])
        scores = result[0] if result and isinstance(result[0], list) else result
        best = max(scores, key=lambda item: float(item.get("score") or 0.0))
        return _normalize_label(best.get("label")), float(best.get("score") or 0.0)

    tfidf, model = _load_legacy_model()
    transformed = tfidf.transform([cleaned_text.lower()])
    prediction = model.predict(transformed)[0]
    probabilities = model.predict_proba(transformed)[0]
    classes = list(model.classes_)
    confidence = float(probabilities[classes.index(prediction)])
    return _normalize_label(prediction), confidence
