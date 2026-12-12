// Package dispatcher provides actors, worker pool coordination, and IO monad execution.
// SideEffectFn: Python Process Execution & Subprocess IO Monad
package dispatcher

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"

	"flac_analyzer/orchestrator/logger"
	"flac_analyzer/orchestrator/metrics"
)

// findProjectRoot discovers the root directory containing config.toml or worker/worker_cue.py.
func findProjectRoot() string {
	if exePath, err := os.Executable(); err == nil {
		dir := filepath.Dir(exePath)
		for i := 0; i < 4; i++ {
			if _, err := os.Stat(filepath.Join(dir, "config.toml")); err == nil {
				return dir
			}
			if _, err := os.Stat(filepath.Join(dir, "worker", "worker_cue.py")); err == nil {
				return dir
			}
			parent := filepath.Dir(dir)
			if parent == dir {
				break
			}
			dir = parent
		}
	}
	if wd, err := os.Getwd(); err == nil {
		dir := wd
		for i := 0; i < 4; i++ {
			if _, err := os.Stat(filepath.Join(dir, "config.toml")); err == nil {
				return dir
			}
			if _, err := os.Stat(filepath.Join(dir, "worker", "worker_cue.py")); err == nil {
				return dir
			}
			parent := filepath.Dir(dir)
			if parent == dir {
				break
			}
			dir = parent
		}
		return wd
	}
	return "."
}

// ResolvePythonRuntime returns the project virtualenv Python binary when present,
// falling back to python.exe on PATH.
func ResolvePythonRuntime(projectRoot string) string {
	venvPython := filepath.Join(projectRoot, ".venv", "Scripts", "python.exe")
	if _, err := os.Stat(venvPython); err == nil {
		return venvPython
	}
	venvPythonUnix := filepath.Join(projectRoot, ".venv", "bin", "python")
	if _, err := os.Stat(venvPythonUnix); err == nil {
		return venvPythonUnix
	}
	return "python.exe"
}

// ScriptRunRequest describes one short-lived Python subprocess invocation.
type ScriptRunRequest struct {
	ScriptName    string
	Args          []string
	WorkerID      int
	Role          string
	Color         string
	CaptureStdout bool
	Timeout       time.Duration
}

// PythonScriptRunner executes short-lived Python scripts without requiring a full Dispatcher.
type PythonScriptRunner struct {
	projectRoot string
	pythonPath  string
	envVars     []string
	logLevel    LogLevel
	eventLog    EventLogger
	onError     func(string)
	warnFn      func(format string, v ...interface{})
}

// NewPythonScriptRunner constructs a standalone PythonScriptRunner from Config.
func NewPythonScriptRunner(cfg Config, onError func(string), warnFn func(string, ...interface{})) *PythonScriptRunner {
	root := findProjectRoot()
	var envVars []string
	for k, v := range cfg.PythonEnv {
		envVars = append(envVars, fmt.Sprintf("%s=%s", strings.ToUpper(k), v))
	}
	if onError == nil {
		onError = func(string) { metrics.AnalyzerErrorsTotal.Inc() }
	}
	return &PythonScriptRunner{
		projectRoot: root,
		pythonPath:  ResolvePythonRuntime(root),
		envVars:     envVars,
		logLevel:    cfg.LogLevel,
		eventLog:    cfg.EventLog,
		onError:     onError,
		warnFn:      warnFn,
	}
}

// Run launches a Python script inside the configured virtualenv and JobObject.
func (r *PythonScriptRunner) Run(ctx context.Context, req ScriptRunRequest) (string, error) {
	if ctx == nil {
		ctx = context.Background()
	}
	timeout := req.Timeout
	if timeout <= 0 {
		timeout = 120 * time.Second
	}
	scriptPath := filepath.Join(r.projectRoot, req.ScriptName)
	if _, err := os.Stat(scriptPath); os.IsNotExist(err) {
		for _, subdir := range []string{"worker", "zig"} {
			candidate := filepath.Join(r.projectRoot, subdir, req.ScriptName)
			if _, err := os.Stat(candidate); err == nil {
				scriptPath = candidate
				break
			}
		}
	}
	cmdArgs := append([]string{scriptPath}, req.Args...)
	runCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()

	cmd := exec.CommandContext(runCtx, r.pythonPath, cmdArgs...)
	cmd.Dir = r.projectRoot
	cmd.Env = append(os.Environ(), r.envVars...)

	var outBuf bytes.Buffer
	if req.CaptureStdout {
		cmd.Stdout = &outBuf
	}

	stderrPipe, err := cmd.StderrPipe()
	if err != nil {
		return "", fmt.Errorf("failed to get stderr pipe for %s: %w", req.Role, err)
	}

	if err := cmd.Start(); err != nil {
		return "", fmt.Errorf("failed to start %s: %w", req.Role, err)
	}

	if cmd.Process != nil {
		if err := AssignPidToJob(cmd.Process.Pid); err != nil && r.warnFn != nil {
			r.warnFn("[W-%d] AssignPidToJob note: %v", req.WorkerID, err)
		}
	}

	logger.StreamColoredLog(stderrPipe, req.WorkerID, req.Role, req.Color, r.logLevel, r.eventLog, r.onError)

	if err := cmd.Wait(); err != nil {
		return "", fmt.Errorf("%s failed: %w", req.Role, err)
	}

	return outBuf.String(), nil
}

// runPythonScript launches an external Python script inside the configured virtualenv and JobObject.
// SideEffectFn: runPythonScript (IO Monad)
func (d *Dispatcher) runPythonScript(
	scriptName string,
	args []string,
	workerID int,
	role string,
	color string,
	captureStdout bool,
) (string, error) {
	cfg := d.GetConfig()
	cfg.LogLevel = d.getLogLevel()
	cfg.EventLog = d.eventLog
	runner := NewPythonScriptRunner(cfg, func(string) {
		d.telemetry().IncError()
	}, d.LogWarn)
	return runner.Run(d.currentExecutionContext(), ScriptRunRequest{
		ScriptName:    scriptName,
		Args:          args,
		WorkerID:      workerID,
		Role:          role,
		Color:         color,
		CaptureStdout: captureStdout,
	})
}

type pythonProfileEnvelope struct {
	Profile map[string]float64 `json:"profile"`
}

// parseAndRecordPythonProfile parses Python execution step timings and records them in StatsTracker.
func parseAndRecordPythonProfile(st *StatsTracker, component, jsonStr string) {
	if st == nil || jsonStr == "" {
		return
	}
	var env pythonProfileEnvelope
	if err := json.Unmarshal([]byte(strings.TrimSpace(jsonStr)), &env); err == nil && env.Profile != nil {
		for step, durSec := range env.Profile {
			st.RecordPythonStepDuration(component, step, durSec)
		}
	}
}
