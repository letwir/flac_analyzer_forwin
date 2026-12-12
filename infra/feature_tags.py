"""Pure projection from PostgreSQL raw.library_flac JSONB columns to flac_tagger inputs."""

from __future__ import annotations

from typing import Any

_NON_TENSOR_STEM_KEYS = frozenset({"source", "scalars", "sequences", "predictions", "stereo", "harmonics"})


def extract_tag_inputs_from_db_features(
    features: Any,
    predictions: Any,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Split PostgreSQL (features, predictions) JSONB objects into
    (librosa_data, essentia_data, tensor_feats) preserving both mix and demucs stems.
    """
    essentia_data: dict[str, Any] = {}
    if isinstance(predictions, dict) and predictions:
        essentia_data = {"predictions": predictions}

    librosa_data: dict[str, Any] = {}
    tensor_feats: dict[str, Any] = {}
    if not isinstance(features, dict):
        return librosa_data, essentia_data, tensor_feats

    mix_feat = features.get("mix", {})
    if isinstance(mix_feat, dict):
        if not essentia_data and "predictions" in mix_feat:
            essentia_data = {"predictions": mix_feat["predictions"]}
        mix_lib: dict[str, Any] = {"scalars": mix_feat.get("scalars", {})}
        if isinstance(mix_feat.get("stereo"), dict):
            mix_lib["stereo"] = mix_feat["stereo"]
        librosa_data["mix"] = mix_lib
        tensor_feats["mix"] = {
            k: v for k, v in mix_feat.items() if k not in _NON_TENSOR_STEM_KEYS
        }

    demucs_feat = features.get("demucs", {})
    if isinstance(demucs_feat, dict) and demucs_feat:
        demucs_lib: dict[str, Any] = {}
        demucs_ten: dict[str, Any] = {}
        for stem_name, stem_obj in demucs_feat.items():
            if not isinstance(stem_obj, dict):
                continue
            s_lib: dict[str, Any] = {"scalars": stem_obj.get("scalars", {})}
            if isinstance(stem_obj.get("stereo"), dict):
                s_lib["stereo"] = stem_obj["stereo"]
            demucs_lib[stem_name] = s_lib
            demucs_ten[stem_name] = {
                k: v for k, v in stem_obj.items() if k not in _NON_TENSOR_STEM_KEYS
            }
        librosa_data["demucs"] = demucs_lib
        tensor_feats["demucs"] = demucs_ten

    return librosa_data, essentia_data, tensor_feats
