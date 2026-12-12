// Package dispatcher provides actors, worker pool coordination, and IO monad execution.
// Mor: FlacFilePath -> (CueInspectResult, Error)
package dispatcher

import (
	"context"
	"encoding/json"
	"fmt"
	"path/filepath"
	"strings"

	"flac_analyzer/orchestrator/logger"
)

// CueInspectTrack represents a single track entry within a parsed CUE sheet or embedded cuesheet.
type CueInspectTrack struct {
	TrackNumber int            `json:"track_number"`
	StartSample int64          `json:"start_sample"`
	EndSample   int64          `json:"end_sample"`
	Title       FlexibleString `json:"title"`
	Artist      FlexibleString `json:"artist"`
}

// CueInspectResult represents the full album metadata and track list extracted from CUE inspection.
type CueInspectResult struct {
	Status      string            `json:"status"`
	Filepath    string            `json:"filepath"`
	SampleRate  int               `json:"sample_rate"`
	Album       FlexibleString    `json:"album"`
	AlbumArtist FlexibleString    `json:"album_artist"`
	Tracks      []CueInspectTrack `json:"tracks"`
}

// CueExpander inspects and expands FLAC/CUE track boundaries without needing a full Dispatcher.
type CueExpander struct {
	runner *PythonScriptRunner
}

// NewCueExpander constructs a standalone CueExpander backed by runner.
func NewCueExpander(runner *PythonScriptRunner) *CueExpander {
	return &CueExpander{runner: runner}
}

// Inspect invokes worker_cue.py to extract track boundaries and metadata for flacPath.
func (e *CueExpander) Inspect(ctx context.Context, flacPath string) (*CueInspectResult, error) {
	if e == nil || e.runner == nil {
		return nil, fmt.Errorf("cue expander runner is unavailable")
	}
	out, err := e.runner.Run(ctx, ScriptRunRequest{
		ScriptName:    filepath.Join("worker", "worker_cue.py"),
		Args:          []string{"--flac-path", flacPath},
		WorkerID:      0,
		Role:          "CueInspect",
		Color:         logger.ColorCyan,
		CaptureStdout: true,
	})
	if err != nil {
		return nil, fmt.Errorf("failed to execute worker_cue.py: %w", err)
	}

	var res CueInspectResult
	if err := json.Unmarshal([]byte(strings.TrimSpace(out)), &res); err != nil {
		return nil, fmt.Errorf("failed to parse CueInspect JSON: %w (raw: %s)", err, out)
	}
	return &res, nil
}

// Expand inspects CUE metadata and projects payload into track-level tasks.
func (e *CueExpander) Expand(ctx context.Context, payload TaskPayload) ([]TaskPayload, error) {
	cue, err := e.Inspect(ctx, payload.FlacPath)
	if err != nil {
		return nil, fmt.Errorf("inspect CUE metadata: %w", err)
	}
	return ExpandCueTasks(payload, cue), nil
}

// InspectCue calls worker_cue.py to extract track boundaries and metadata for a given FLAC file.
// SideEffectFn: InspectCue (IO Monad)
func (d *Dispatcher) InspectCue(flacPath string) (*CueInspectResult, error) {
	cfg := d.GetConfig()
	cfg.LogLevel = d.getLogLevel()
	cfg.EventLog = d.eventLog
	expander := NewCueExpander(NewPythonScriptRunner(cfg, func(string) {
		d.telemetry().IncError()
	}, d.LogWarn))
	return expander.Inspect(d.currentExecutionContext(), flacPath)
}
