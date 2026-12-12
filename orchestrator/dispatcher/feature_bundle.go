package dispatcher

import (
	"encoding/json"
	"fmt"
)

// TrackFeatureBundle holds the structured in-memory feature maps produced by the
// CPU/GPU/Demucs stages before a single serialization into FeatureOutputs.
// Merging stereo fields directly into Librosa avoids decode -> merge -> re-encode cycles.
type TrackFeatureBundle struct {
	Librosa      map[string]interface{}
	Tensor       map[string]interface{}
	Essentia     map[string]interface{}
	HarmonicsRaw string
}

// JoinFeatureBundle merges CPU/GPU daemon responses with optional Demucs stereo
// metadata directly in structured memory before serializing once.
func JoinFeatureBundle(
	cpuResp *DaemonResponse,
	gpuResp *DaemonResponse,
	stereo map[string]map[string]interface{},
	harmonicsOut string,
) (*TrackFeatureBundle, error) {
	if cpuResp == nil || gpuResp == nil {
		return nil, fmt.Errorf("both CPU and GPU feature responses are required")
	}
	librosa := cloneFeatureMap(cpuResp.Librosa)
	if len(stereo) > 0 {
		mergeStereoIntoMap(librosa, stereo)
	}
	return &TrackFeatureBundle{
		Librosa:      librosa,
		Tensor:       gpuResp.Tensor,
		Essentia:     cpuResp.Essentia,
		HarmonicsRaw: harmonicsOut,
	}, nil
}

// ToFeatureOutputs serializes the structured bundle once into the established
// FeatureOutputs contract for tagging and PostgreSQL ingestion.
func (b *TrackFeatureBundle) ToFeatureOutputs() (*FeatureOutputs, error) {
	if b == nil {
		return nil, fmt.Errorf("feature bundle is nil")
	}
	libOut, err := json.Marshal(b.Librosa)
	if err != nil {
		return nil, fmt.Errorf("marshal Librosa features: %w", err)
	}
	tensorOut, err := json.Marshal(b.Tensor)
	if err != nil {
		return nil, fmt.Errorf("marshal Tensor features: %w", err)
	}
	essOut, err := json.Marshal(b.Essentia)
	if err != nil {
		return nil, fmt.Errorf("marshal Essentia features: %w", err)
	}
	return &FeatureOutputs{
		LibOut:       string(libOut),
		TensorOut:    string(tensorOut),
		EssOut:       string(essOut),
		HarmonicsOut: b.HarmonicsRaw,
	}, nil
}

func cloneFeatureMap(src map[string]interface{}) map[string]interface{} {
	dst := make(map[string]interface{}, len(src))
	for k, v := range src {
		dst[k] = v
	}
	return dst
}

func mergeStereoIntoMap(librosa map[string]interface{}, stereo map[string]map[string]interface{}) {
	for stemName, stereoMetrics := range stereo {
		if len(stereoMetrics) == 0 {
			continue
		}
		if stemName == "mix" {
			mixMap, ok := librosa["mix"].(map[string]interface{})
			if !ok {
				mixMap = make(map[string]interface{})
			} else {
				mixMap = cloneFeatureMap(mixMap)
			}
			mixMap["stereo"] = stereoMetrics
			librosa["mix"] = mixMap
			continue
		}
		demucsMap, ok := librosa["demucs"].(map[string]interface{})
		if !ok {
			demucsMap = make(map[string]interface{})
		} else {
			demucsMap = cloneFeatureMap(demucsMap)
		}
		stemMap, ok := demucsMap[stemName].(map[string]interface{})
		if !ok {
			stemMap = make(map[string]interface{})
		} else {
			stemMap = cloneFeatureMap(stemMap)
		}
		stemMap["stereo"] = stereoMetrics
		demucsMap[stemName] = stemMap
		librosa["demucs"] = demucsMap
	}
}
