package sysinfo

import (
	"context"
	"fmt"
	"os"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

// Clock abstracts wall-clock time so staleness checks and monitors are deterministic in tests.
type Clock interface {
	Now() time.Time
}

// SystemClock implements Clock via time.Now.
type SystemClock struct{}

// Now returns the current system wall-clock time.
func (SystemClock) Now() time.Time {
	return time.Now()
}

// SystemObserver is the read/control port for host RAM, disk, and GPU observations.
type SystemObserver interface {
	GetMemoryInfo() (*MemoryInfo, error)
	GetDiskFreeSpace(dirPath string) (*DiskInfo, error)
	GetLatestGpuMetrics() *GpuMetrics
	SetDedicatedVramTotalGB(gb float64)
	StartGpuCollector(ctx context.Context, interval time.Duration)
}

// GpuFetcher fetches a fresh GpuMetrics snapshot given the active dedicated VRAM override in bytes.
type GpuFetcher func(overrideBytes uint64) (*GpuMetrics, error)

// GpuMonitor encapsulates GPU telemetry state, dedicated VRAM override, and a
// restartable background collector without package-global sync.Once locks.
type GpuMonitor struct {
	latest         atomic.Pointer[GpuMetrics]
	override       atomic.Uint64
	clock          Clock
	staleThreshold time.Duration
	fetcher        GpuFetcher

	startMu sync.Mutex
	running bool
}

// NewGpuMonitor constructs a GpuMonitor using the provided clock and fetcher.
// Nil clock defaults to SystemClock; nil fetcher defaults to FetchGpuMetricsComplexWithOverride.
func NewGpuMonitor(clock Clock, fetcher GpuFetcher) *GpuMonitor {
	if clock == nil {
		clock = SystemClock{}
	}
	if fetcher == nil {
		fetcher = FetchGpuMetricsComplexWithOverride
	}
	m := &GpuMonitor{
		clock:          clock,
		staleThreshold: DefaultGpuStaleThreshold,
		fetcher:        fetcher,
	}
	m.latest.Store(NewUnknownGpuMetrics("initial uncollected state", time.Time{}))
	return m
}

// LoadDedicatedVramOverrideFromEnv parses optional dedicated VRAM override environment
// variables cleanly without side effects.
func LoadDedicatedVramOverrideFromEnv(getenv func(string) string) uint64 {
	if getenv == nil {
		return 0
	}
	envVal := getenv("FLAC_ANALYZER_DEDICATED_VRAM_BYTES")
	if envVal == "" {
		envVal = getenv("FLAC_DEDICATED_VRAM_BYTES")
	}
	if envVal != "" {
		if parsed, err := strconv.ParseUint(strings.TrimSpace(envVal), 10, 64); err == nil && parsed > 0 && parsed <= maxDedicatedVramOverrideBytes {
			return parsed
		}
		return 0
	}
	envValGB := getenv("FLAC_ANALYZER_DEDICATED_VRAM_GB")
	if envValGB == "" {
		envValGB = getenv("FLAC_DEDICATED_VRAM_GB")
	}
	if envValGB != "" {
		if parsedGB, err := strconv.ParseFloat(strings.TrimSpace(envValGB), 64); err == nil && IsValidDedicatedVramOverride(parsedGB) {
			return uint64(parsedGB * 1024 * 1024 * 1024)
		}
	}
	return 0
}

// SetDedicatedVramOverride configures an explicit total dedicated VRAM override in bytes.
func (gm *GpuMonitor) SetDedicatedVramOverride(bytes uint64) {
	if bytes > maxDedicatedVramOverrideBytes {
		bytes = 0
	}
	gm.override.Store(bytes)
	gm.latest.Store(NewUnknownGpuMetrics("dedicated VRAM override changed", gm.clock.Now()))
}

// GetDedicatedVramOverride returns the configured dedicated VRAM override in bytes.
func (gm *GpuMonitor) GetDedicatedVramOverride() uint64 {
	return gm.override.Load()
}

// ClearDedicatedVramOverride resets any configured dedicated VRAM override.
func (gm *GpuMonitor) ClearDedicatedVramOverride() {
	gm.SetDedicatedVramOverride(0)
}

// SetDedicatedVramTotalGB configures the dedicated VRAM override in gigabytes.
func (gm *GpuMonitor) SetDedicatedVramTotalGB(gb float64) {
	if !IsValidDedicatedVramOverride(gb) {
		gm.ClearDedicatedVramOverride()
		return
	}
	gm.SetDedicatedVramOverride(uint64(gb * 1024 * 1024 * 1024))
}

// GetDedicatedVramTotalGB returns the configured dedicated VRAM override in gigabytes.
func (gm *GpuMonitor) GetDedicatedVramTotalGB() float64 {
	overrideBytes := gm.GetDedicatedVramOverride()
	if overrideBytes == 0 {
		return 0
	}
	return float64(overrideBytes) / (1024 * 1024 * 1024)
}

// Store replaces the cached GPU metrics snapshot (primarily for tests/manual updates).
func (gm *GpuMonitor) Store(m *GpuMetrics) {
	if m == nil {
		m = NewUnknownGpuMetrics("metrics cleared", time.Time{})
	}
	gm.latest.Store(m)
}

// GetLatest returns the most recently collected GPU metrics, downgrading stale samples to unknown.
func (gm *GpuMonitor) GetLatest() *GpuMetrics {
	m := gm.latest.Load()
	if m == nil {
		return NewUnknownGpuMetrics("metrics uninitialized", time.Time{})
	}
	if m.CollectedAt.IsZero() {
		return m
	}
	now := gm.clock.Now()
	threshold := gm.staleThreshold
	if threshold <= 0 {
		threshold = DefaultGpuStaleThreshold
	}
	if m.IsStale(now, threshold) {
		staleCopy := *m
		staleCopy.UtilizationValid = false
		staleCopy.UtilizationKnown = false
		staleCopy.DedicatedAvailableValid = false
		staleCopy.AvailableVramValid = false
		staleCopy.AvailableVramKnown = false
		staleCopy.AvailableVramBytes = 0
		staleCopy.DedicatedAvailableProvenance = ProvenanceUnknown
		staleCopy.StatusDetail = fmt.Sprintf("stale metrics: collected at %v exceeds %v threshold", m.CollectedAt, threshold)
		staleCopy.CollectionError = fmt.Errorf("gpu metrics stale: last collected %v ago", now.Sub(m.CollectedAt))
		return &staleCopy
	}
	return m
}

// Start runs background periodic GPU metrics collection until ctx is cancelled.
// Unlike sync.Once, if a prior collector exits when its ctx is cancelled, a subsequent Start may run cleanly.
func (gm *GpuMonitor) Start(ctx context.Context, interval time.Duration) {
	if ctx == nil {
		ctx = context.Background()
	}
	if interval <= 0 {
		interval = 2 * time.Second
	}

	gm.startMu.Lock()
	if gm.running {
		gm.startMu.Unlock()
		return
	}
	gm.running = true
	gm.startMu.Unlock()

	// Synchronous first collection attempt
	if initialMetrics, err := gm.fetcher(gm.GetDedicatedVramOverride()); err == nil && initialMetrics != nil {
		gm.latest.Store(initialMetrics)
	} else if err != nil {
		gm.latest.Store(NewUnknownGpuMetrics(fmt.Sprintf("initial collection failed: %v", err), gm.clock.Now()))
	}

	go func() {
		defer func() {
			gm.startMu.Lock()
			gm.running = false
			gm.startMu.Unlock()
		}()

		ticker := time.NewTicker(interval)
		defer ticker.Stop()

		for {
			select {
			case <-ctx.Done():
				return
			case <-ticker.C:
				metrics, err := gm.fetcher(gm.GetDedicatedVramOverride())
				if err == nil && metrics != nil {
					gm.latest.Store(metrics)
				} else if err != nil {
					gm.latest.Store(NewUnknownGpuMetrics(fmt.Sprintf("periodic collection failed: %v", err), gm.clock.Now()))
				}
			}
		}
	}()
}

// DefaultSystemObserver implements SystemObserver backed by Win32 host queries and a GpuMonitor.
type DefaultSystemObserver struct {
	gpu *GpuMonitor
}

// NewDefaultSystemObserver constructs a SystemObserver backed by the given GpuMonitor
// (or the package default monitor if nil).
func NewDefaultSystemObserver(gpu *GpuMonitor) *DefaultSystemObserver {
	if gpu == nil {
		gpu = DefaultGpuMonitor()
	}
	return &DefaultSystemObserver{gpu: gpu}
}

func (o *DefaultSystemObserver) GetMemoryInfo() (*MemoryInfo, error) {
	return GetMemoryInfo()
}

func (o *DefaultSystemObserver) GetDiskFreeSpace(dirPath string) (*DiskInfo, error) {
	return GetDiskFreeSpace(dirPath)
}

func (o *DefaultSystemObserver) GetLatestGpuMetrics() *GpuMetrics {
	return o.gpu.GetLatest()
}

func (o *DefaultSystemObserver) SetDedicatedVramTotalGB(gb float64) {
	o.gpu.SetDedicatedVramTotalGB(gb)
}

func (o *DefaultSystemObserver) StartGpuCollector(ctx context.Context, interval time.Duration) {
	o.gpu.Start(ctx, interval)
}

var (
	defaultGpuMonitorOnce sync.Once
	defaultGpuMonitorInst *GpuMonitor
)

// DefaultGpuMonitor returns the shared default GpuMonitor initialized lazily on first access.
func DefaultGpuMonitor() *GpuMonitor {
	defaultGpuMonitorOnce.Do(func() {
		gm := NewGpuMonitor(SystemClock{}, FetchGpuMetricsComplexWithOverride)
		if envOverride := LoadDedicatedVramOverrideFromEnv(os.Getenv); envOverride > 0 {
			gm.override.Store(envOverride)
		}
		defaultGpuMonitorInst = gm
	})
	return defaultGpuMonitorInst
}
