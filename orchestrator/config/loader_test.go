package config

import (
	"encoding/json"
	"math"
	"strings"
	"testing"
)

func TestComputeDynamicWorkers(t *testing.T) {
	raw := &RawConfig{
		Orchestrator: OrchestratorConfig{
			MaxRamRatio:          0.625,
			CpuWorkerRatio:       0.80,
			EstimatedWorkerRamGB: 1.75,
		},
	}

	// 64GB RAM, 16 Cores
	workers, ratio := ComputeDynamicWorkers(raw, 64.0, 16)
	if ratio != 0.625 {
		t.Errorf("Expected ratio 0.625, got %v", ratio)
	}
	// 64 * 0.625 = 40GB -> 40 / 1.75 = 22.8 -> 22 workers
	// 16 * 0.80 = 12 workers
	// min(22, 12) = 12
	if workers != 12 {
		t.Errorf("Expected 12 workers based on CPU limit, got %d", workers)
	}
}

func TestResolvePythonEnv(t *testing.T) {
	raw := map[string]string{
		"OMP_NUM_THREADS": "0",
		"STATIC_VAR":      "custom_val",
	}

	resolved := ResolvePythonEnv(raw, 16, 4)
	if resolved["OMP_NUM_THREADS"] != "4" {
		t.Errorf("Expected OMP_NUM_THREADS = 4 (16/4), got %s", resolved["OMP_NUM_THREADS"])
	}
	if resolved["STATIC_VAR"] != "custom_val" {
		t.Errorf("Expected STATIC_VAR = custom_val, got %s", resolved["STATIC_VAR"])
	}
}

func TestNormalizeConfig_Timeouts(t *testing.T) {
	// Case 1: Default fallback when zero or missing
	rawDefault := &RawConfig{}
	cfgDefault := NormalizeConfig(rawDefault, 32.0, 8, "", nil)
	if cfgDefault.FeatureExtractTimeoutSec != 300 {
		t.Errorf("Expected FeatureExtractTimeoutSec = 300, got %d", cfgDefault.FeatureExtractTimeoutSec)
	}
	if cfgDefault.DemucsTimeoutSec != 300 {
		t.Errorf("Expected DemucsTimeoutSec = 300, got %d", cfgDefault.DemucsTimeoutSec)
	}
	if cfgDefault.AdaptiveTimeoutRatio != 1.5 {
		t.Errorf("Expected AdaptiveTimeoutRatio = 1.5, got %v", cfgDefault.AdaptiveTimeoutRatio)
	}
	if cfgDefault.MaxAdaptiveTimeoutSec != 7200 {
		t.Errorf("Expected MaxAdaptiveTimeoutSec = 7200, got %d", cfgDefault.MaxAdaptiveTimeoutSec)
	}

	// Case 2: Custom values parsed correctly
	rawCustom := &RawConfig{
		Orchestrator: OrchestratorConfig{
			FeatureExtractTimeoutSec: 600,
			DemucsTimeoutSec:         450,
			AdaptiveTimeoutRatio:     2.0,
			MaxAdaptiveTimeoutSec:    10800,
		},
	}
	cfgCustom := NormalizeConfig(rawCustom, 32.0, 8, "", nil)
	if cfgCustom.FeatureExtractTimeoutSec != 600 {
		t.Errorf("Expected FeatureExtractTimeoutSec = 600, got %d", cfgCustom.FeatureExtractTimeoutSec)
	}
	if cfgCustom.DemucsTimeoutSec != 450 {
		t.Errorf("Expected DemucsTimeoutSec = 450, got %d", cfgCustom.DemucsTimeoutSec)
	}
	if cfgCustom.AdaptiveTimeoutRatio != 2.0 {
		t.Errorf("Expected AdaptiveTimeoutRatio = 2.0, got %v", cfgCustom.AdaptiveTimeoutRatio)
	}
	if cfgCustom.MaxAdaptiveTimeoutSec != 10800 {
		t.Errorf("Expected MaxAdaptiveTimeoutSec = 10800, got %d", cfgCustom.MaxAdaptiveTimeoutSec)
	}
}

func TestNormalizeConfig_DedicatedVramTotalGB(t *testing.T) {
	cases := []struct {
		name     string
		input    float64
		expected float64
	}{
		{"valid_16gb", 16.0, 16.0},
		{"valid_lower_bound", 0.5, 0.5},
		{"valid_upper_bound", 512.0, 512.0},
		{"zero_default", 0.0, 0.0},
		{"negative", -4.0, 0.0},
		{"nan", math.NaN(), 0.0},
		{"pos_inf", math.Inf(1), 0.0},
		{"neg_inf", math.Inf(-1), 0.0},
		{"exceeds_bound", 512.1, 0.0},
		{"huge_exceeds_bound", 1024.0, 0.0},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			raw := &RawConfig{
				Orchestrator: OrchestratorConfig{
					DedicatedVramTotalGB: tc.input,
				},
			}
			cfg := NormalizeConfig(raw, 32.0, 8, "", nil)
			if cfg.DedicatedVramTotalGB != tc.expected {
				t.Errorf("For input %v, expected %v, got %v", tc.input, tc.expected, cfg.DedicatedVramTotalGB)
			}
		})
	}
}

func TestNormalizeConfigPinsDemucsToOneDedicatedSlot(t *testing.T) {
	raw := &RawConfig{Orchestrator: OrchestratorConfig{DemucsConcurrentLimit: 4, DemucsDaemonCapacity: 4}}
	cfg := NormalizeConfig(raw, 32.0, 8, "", nil)
	if cfg.DemucsConcurrentLimit != 1 || cfg.DemucsDaemonCapacity != 1 {
		t.Fatalf("Demucs config = concurrent:%d daemon:%d, want 1:1", cfg.DemucsConcurrentLimit, cfg.DemucsDaemonCapacity)
	}
}

func TestNormalizeConfigMaxDownstreamTracks(t *testing.T) {
	// Default (0) auto-scales up to 4 bounded by effective workers.
	cfgAuto := NormalizeConfig(&RawConfig{}, 128.0, 32, "", nil)
	if cfgAuto.MaxDownstreamTracks != 4 {
		t.Fatalf("default MaxDownstreamTracks = %d, want 4", cfgAuto.MaxDownstreamTracks)
	}

	// Explicit value within worker count is preserved.
	cfgExplicit := NormalizeConfig(&RawConfig{Orchestrator: OrchestratorConfig{MaxDownstreamTracks: 6}}, 128.0, 32, "", nil)
	if cfgExplicit.MaxDownstreamTracks != 6 {
		t.Fatalf("explicit MaxDownstreamTracks = %d, want 6", cfgExplicit.MaxDownstreamTracks)
	}

	// Explicit value exceeding worker count is clamped to effective workers.
	cfgClamped := NormalizeConfig(&RawConfig{Orchestrator: OrchestratorConfig{NumWorkers: 2, MaxDownstreamTracks: 10}}, 32.0, 8, "", nil)
	if cfgClamped.MaxDownstreamTracks != 2 {
		t.Fatalf("clamped MaxDownstreamTracks = %d, want 2", cfgClamped.MaxDownstreamTracks)
	}
}

func TestNormalizeConfigDoesNotMutateRawInput(t *testing.T) {
	raw := &RawConfig{
		Orchestrator: OrchestratorConfig{
			DemucsConcurrentLimit: 4,
			MaxRamRatio:           0,
			CpuWorkerRatio:        0,
			ShmExpansionRatio:     0,
		},
	}
	_ = NormalizeConfig(raw, 64.0, 16, "", nil)

	if raw.Orchestrator.DemucsConcurrentLimit != 4 {
		t.Fatalf("NormalizeConfig mutated DemucsConcurrentLimit: got %d want 4", raw.Orchestrator.DemucsConcurrentLimit)
	}
	if raw.Orchestrator.MaxRamRatio != 0 || raw.Orchestrator.CpuWorkerRatio != 0 || raw.Orchestrator.ShmExpansionRatio != 0 {
		t.Fatalf("NormalizeConfig mutated zero default fields on RawConfig: %+v", raw.Orchestrator)
	}
}

func TestConfigPublicViewRedactsSecrets(t *testing.T) {
	cfg := Config{
		NumWorkers:  4,
		DatabaseURL: "postgres://u:secret_pw@localhost/db",
		PythonEnv: map[string]string{
			"OMP_NUM_THREADS": "2",
			"DB_PASSWORD":     "hunter2",
		},
	}
	rawJSON, err := json.Marshal(cfg.PublicView())
	if err != nil {
		t.Fatalf("marshal PublicView: %v", err)
	}
	s := string(rawJSON)
	for _, forbidden := range []string{"secret_pw", "hunter2", "DatabaseURL", "EventLog"} {
		if strings.Contains(s, forbidden) {
			t.Fatalf("PublicView JSON leaked %q: %s", forbidden, s)
		}
	}
	if !strings.Contains(s, `"OMP_NUM_THREADS":"2"`) {
		t.Fatalf("PublicView dropped non-sensitive env var: %s", s)
	}
}
