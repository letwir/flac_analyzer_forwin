package dispatcher

import (
	"encoding/json"
	"testing"
)

func TestTrackFeatureBundleMergesStereoBeforeSingleSerialize(t *testing.T) {
	cpu := &DaemonResponse{
		Librosa: map[string]interface{}{
			"mix": map[string]interface{}{"bpm": 124.0},
			"demucs": map[string]interface{}{
				"vocals": map[string]interface{}{"rms": 0.4},
			},
		},
		Essentia: map[string]interface{}{
			"mix": map[string]interface{}{"key": "A minor"},
		},
	}
	gpu := &DaemonResponse{
		Tensor: map[string]interface{}{
			"mix": map[string]interface{}{"mood": 0.8},
		},
	}
	stereo := map[string]map[string]interface{}{
		"mix":    {"ms_width": 0.65},
		"vocals": {"lr_corr": 0.91},
	}

	bundle, err := JoinFeatureBundle(cpu, gpu, stereo, `{"schema_version":"2.0","summary":{}}`)
	if err != nil {
		t.Fatalf("JoinFeatureBundle: %v", err)
	}
	outs, err := bundle.ToFeatureOutputs()
	if err != nil {
		t.Fatalf("ToFeatureOutputs: %v", err)
	}

	var libDecoded map[string]interface{}
	if err := json.Unmarshal([]byte(outs.LibOut), &libDecoded); err != nil {
		t.Fatalf("unmarshal LibOut: %v", err)
	}
	mix := libDecoded["mix"].(map[string]interface{})
	if mix["stereo"].(map[string]interface{})["ms_width"] != 0.65 {
		t.Fatalf("expected mix.stereo.ms_width=0.65, got %+v", mix)
	}
	vocals := libDecoded["demucs"].(map[string]interface{})["vocals"].(map[string]interface{})
	if vocals["stereo"].(map[string]interface{})["lr_corr"] != 0.91 {
		t.Fatalf("expected demucs.vocals.stereo.lr_corr=0.91, got %+v", vocals)
	}
	if outs.HarmonicsOut != `{"schema_version":"2.0","summary":{}}` {
		t.Fatalf("unexpected HarmonicsOut: %s", outs.HarmonicsOut)
	}
	// Original cpu.Librosa["mix"] must not have been mutated in place.
	if _, mutated := cpu.Librosa["mix"].(map[string]interface{})["stereo"]; mutated {
		t.Fatal("JoinFeatureBundle mutated caller's cpu.Librosa map in place")
	}
}
