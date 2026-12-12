package main

import (
	"context"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"flac_analyzer/orchestrator/config"
	"flac_analyzer/orchestrator/dispatcher"
	"flac_analyzer/orchestrator/state"
)

func TestConfigReload_DynamicUpdate(t *testing.T) {
	tmpDir := t.TempDir()
	configPath := filepath.Join(tmpDir, "config.toml")
	dbPath := filepath.Join(tmpDir, "test.db")

	initialConfig := `
[orchestrator]
num_workers = 2
demucs_concurrent_limit = 1
max_ram_ratio = 0.50
estimated_worker_ram_gb = 2.0
min_avail_ram_gb = 2.0
shm_allocation_delay_sec = 2
shm_expansion_ratio = 3.5
shm_retry_count = 5
shm_retry_delay_sec = 8
queue_dir = "./queue"
log_level = "info"
skip_dup_by_hash = true
enable_virtual_lock = false

[python_env]
omp_num_threads = "1"
`
	if err := os.WriteFile(configPath, []byte(initialConfig), 0644); err != nil {
		t.Fatalf("failed to write initial config: %v", err)
	}

	totalRamGB := 32.0
	numCPU := 8

	_, dispConfig, err := config.LoadFromFile(configPath, totalRamGB, numCPU, "", nil)
	if err != nil {
		t.Fatalf("LoadFromFile failed: %v", err)
	}

	stateDB, err := state.InitDB(dbPath)
	if err != nil {
		t.Fatalf("failed to init state db: %v", err)
	}
	defer stateDB.Close()

	disp := dispatcher.NewDispatcher(*dispConfig, stateDB)

	currentCfg := disp.GetConfig()
	if currentCfg.DemucsConcurrentLimit != 1 {
		t.Fatalf("expected demucs limit 1, got %d", currentCfg.DemucsConcurrentLimit)
	}
	if currentCfg.LogLevel != dispatcher.LevelInfo {
		t.Fatalf("expected log level info, got %v", currentCfg.LogLevel)
	}

	// 1. Update config file: demucs_concurrent_limit -> 3, log_level -> "debug", skip_dup_by_hash -> false, max_gpu_utilization_ratio -> 0.90
	updatedConfig := `
[orchestrator]
num_workers = 2
demucs_concurrent_limit = 3
demucs_daemon_capacity = 2
demucs_dual_gpu_util_threshold = 0.40
demucs_dual_min_vram_gb = 6.0
max_ram_ratio = 0.60
estimated_worker_ram_gb = 2.5
min_avail_ram_gb = 3.0
shm_allocation_delay_sec = 1
shm_expansion_ratio = 4.0
shm_retry_count = 3
shm_retry_delay_sec = 5
queue_dir = "./custom_queue"
log_level = "debug"
skip_dup_by_hash = false
enable_virtual_lock = false
max_gpu_utilization_ratio = 0.90
min_avail_vram_gb = 1.0
estimated_demucs_vram_gb = 1.5
enable_gpu_throttle = false

[python_env]
omp_num_threads = "2"
`
	if err := os.WriteFile(configPath, []byte(updatedConfig), 0644); err != nil {
		t.Fatalf("failed to write updated config: %v", err)
	}

	// 2. Perform reload via ConfigReloader
	reloader := NewConfigReloader(disp, configPath, totalRamGB, numCPU, "", nil)
	diff, err := reloader.Reload()
	if err != nil {
		t.Fatalf("reloader.Reload failed: %v", err)
	}

	if _, changed := diff["demucs_concurrent_limit"]; changed {
		t.Errorf("single-resident Demucs limit must stay clamped at 1, got diff %q", diff["demucs_concurrent_limit"])
	}
	if diff["demucs_dual_gpu_util_threshold"] != "0.50 -> 0.40" {
		t.Errorf("expected diff demucs_dual_gpu_util_threshold '0.50 -> 0.40', got %q", diff["demucs_dual_gpu_util_threshold"])
	}
	if diff["demucs_dual_min_vram_gb"] != "4.00 -> 6.00" {
		t.Errorf("expected diff demucs_dual_min_vram_gb '4.00 -> 6.00', got %q", diff["demucs_dual_min_vram_gb"])
	}
	if diff["log_level"] != "info -> debug" {
		t.Errorf("expected diff log_level 'info -> debug', got %q", diff["log_level"])
	}
	if diff["skip_dup_by_hash"] != "true -> false" {
		t.Errorf("expected diff skip_dup_by_hash 'true -> false', got %q", diff["skip_dup_by_hash"])
	}
	if diff["max_gpu_utilization_ratio"] != "0.85 -> 0.90" {
		t.Errorf("expected diff max_gpu_utilization_ratio '0.85 -> 0.90', got %q", diff["max_gpu_utilization_ratio"])
	}
	if diff["min_avail_vram_gb"] != "0.50 -> 1.00" {
		t.Errorf("expected diff min_avail_vram_gb '0.50 -> 1.00', got %q", diff["min_avail_vram_gb"])
	}
	if diff["estimated_demucs_vram_gb"] != "1.00 -> 1.50" {
		t.Errorf("expected diff estimated_demucs_vram_gb '1.00 -> 1.50', got %q", diff["estimated_demucs_vram_gb"])
	}
	if diff["enable_gpu_throttle"] != "true -> false" {
		t.Errorf("expected diff enable_gpu_throttle 'true -> false', got %q", diff["enable_gpu_throttle"])
	}

	// Verify dispatcher state after reload
	reloadedCfg := disp.GetConfig()
	if reloadedCfg.DemucsConcurrentLimit != 1 {
		t.Errorf("expected reloaded Demucs limit clamped to 1, got %d", reloadedCfg.DemucsConcurrentLimit)
	}
	if reloadedCfg.LogLevel != dispatcher.LevelDebug {
		t.Errorf("expected reloaded log level debug, got %v", reloadedCfg.LogLevel)
	}
	if reloadedCfg.SkipDupByHash != false {
		t.Errorf("expected reloaded skip_dup_by_hash false, got true")
	}
	if reloadedCfg.MaxGpuUtilizationRatio != 0.90 {
		t.Errorf("expected reloaded max_gpu_utilization_ratio 0.90, got %f", reloadedCfg.MaxGpuUtilizationRatio)
	}
	if reloadedCfg.EnableGpuThrottle != false {
		t.Errorf("expected reloaded enable_gpu_throttle false, got true")
	}
	if reloadedCfg.QueueDir != "./custom_queue" {
		t.Errorf("expected queue_dir './custom_queue', got %q", reloadedCfg.QueueDir)
	}
	if reloadedCfg.PythonEnv["omp_num_threads"] != "2" {
		t.Errorf("expected python_env omp_num_threads '2', got %q", reloadedCfg.PythonEnv["omp_num_threads"])
	}
}

func TestConfigReload_FileWatcher(t *testing.T) {
	tmpDir := t.TempDir()
	configPath := filepath.Join(tmpDir, "config.toml")
	dbPath := filepath.Join(tmpDir, "test_watcher.db")

	initialConfig := `
[orchestrator]
num_workers = 2
demucs_concurrent_limit = 1
log_level = "info"
`
	if err := os.WriteFile(configPath, []byte(initialConfig), 0644); err != nil {
		t.Fatalf("failed to write initial config: %v", err)
	}

	totalRamGB := 32.0
	numCPU := 8

	_, dispConfig, err := config.LoadFromFile(configPath, totalRamGB, numCPU, "", nil)
	if err != nil {
		t.Fatalf("LoadFromFile failed: %v", err)
	}

	stateDB, err := state.InitDB(dbPath)
	if err != nil {
		t.Fatalf("failed to init state db: %v", err)
	}
	defer stateDB.Close()

	disp := dispatcher.NewDispatcher(*dispConfig, stateDB)

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	reloader := NewConfigReloader(disp, configPath, totalRamGB, numCPU, "", nil)
	reloader.StartFileWatcher(ctx, 1)

	// Modify config file
	time.Sleep(500 * time.Millisecond)
	updatedConfig := `
[orchestrator]
num_workers = 2
demucs_concurrent_limit = 2
log_level = "warn"
`
	if err := os.WriteFile(configPath, []byte(updatedConfig), 0644); err != nil {
		t.Fatalf("failed to write updated config: %v", err)
	}

	// Wait for FileWatcher ticker (2s) + debounce (300ms)
	deadline := time.Now().Add(5 * time.Second)
	var matched bool
	for time.Now().Before(deadline) {
		cfg := disp.GetConfig()
		if cfg.DemucsConcurrentLimit == 1 && cfg.LogLevel == dispatcher.LevelWarn {
			matched = true
			break
		}
		time.Sleep(200 * time.Millisecond)
	}

	if !matched {
		t.Fatalf("FileWatcher did not reload config within deadline, current limit=%d", disp.GetConfig().DemucsConcurrentLimit)
	}
}

func TestHTTPConfigAndReloadRedactDatabaseURL(t *testing.T) {
	tmpDir := t.TempDir()
	configPath := filepath.Join(tmpDir, "config.toml")
	dbPath := filepath.Join(tmpDir, "test_http_redact.db")
	secretDSN := "postgres://audio_user:super_secret_pw_999@db.internal:5432/music"

	cfgTOML := `
[database]
url = "` + secretDSN + `"

[orchestrator]
num_workers = 2
log_level = "info"

[python_env]
omp_num_threads = "2"
api_secret_token = "tok_live_987654"
`
	if err := os.WriteFile(configPath, []byte(cfgTOML), 0644); err != nil {
		t.Fatalf("write config: %v", err)
	}

	_, dispConfig, err := config.LoadFromFile(configPath, 32.0, 8, "", nil)
	if err != nil {
		t.Fatalf("LoadFromFile: %v", err)
	}
	if dispConfig.DatabaseURL != secretDSN {
		t.Fatalf("expected internal config to preserve DatabaseURL")
	}

	stateDB, err := state.InitDB(dbPath)
	if err != nil {
		t.Fatalf("InitDB: %v", err)
	}
	defer stateDB.Close()

	disp := dispatcher.NewDispatcher(*dispConfig, stateDB)
	defer disp.Stop()

	reloader := NewConfigReloader(disp, configPath, 32.0, 8, "", nil)
	srv := setupTaskServer(disp, reloader)

	// GET /config must not leak DatabaseURL or secret python_env values.
	getRec := httptest.NewRecorder()
	srv.Handler.ServeHTTP(getRec, httptest.NewRequest(http.MethodGet, "/config", nil))
	if getRec.Code != http.StatusOK {
		t.Fatalf("GET /config status=%d want=200", getRec.Code)
	}
	getBody := getRec.Body.String()
	for _, forbidden := range []string{secretDSN, "super_secret_pw_999", "DatabaseURL", "tok_live_987654"} {
		if strings.Contains(getBody, forbidden) {
			t.Fatalf("GET /config leaked %q in response: %s", forbidden, getBody)
		}
	}
	if !strings.Contains(getBody, "[REDACTED]") {
		t.Fatalf("GET /config expected [REDACTED] marker for sensitive python_env key: %s", getBody)
	}

	// POST /reload must also return redacted current_config.
	postRec := httptest.NewRecorder()
	srv.Handler.ServeHTTP(postRec, httptest.NewRequest(http.MethodPost, "/reload", nil))
	if postRec.Code != http.StatusOK {
		t.Fatalf("POST /reload status=%d want=200 body=%s", postRec.Code, postRec.Body.String())
	}
	postBody := postRec.Body.String()
	for _, forbidden := range []string{secretDSN, "super_secret_pw_999", "DatabaseURL", "tok_live_987654"} {
		if strings.Contains(postBody, forbidden) {
			t.Fatalf("POST /reload leaked %q in response: %s", forbidden, postBody)
		}
	}
}
