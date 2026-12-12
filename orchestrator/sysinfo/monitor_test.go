package sysinfo

import (
	"context"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

type fakeClock struct {
	mu  sync.Mutex
	now time.Time
}

func (c *fakeClock) Now() time.Time {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.now
}

func (c *fakeClock) Advance(d time.Duration) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.now = c.now.Add(d)
}

func TestGpuMonitorDeterministicClockAndStaleness(t *testing.T) {
	start := time.Date(2026, 12, 13, 2, 30, 0, 0, time.UTC)
	clk := &fakeClock{now: start}
	gm := NewGpuMonitor(clk, nil)

	sample := &GpuMetrics{
		UtilizationPercent:           35.0,
		UtilizationValid:             true,
		UtilizationKnown:             true,
		DedicatedTotalBytes:          16 * 1024 * 1024 * 1024,
		DedicatedUsedBytes:           4 * 1024 * 1024 * 1024,
		AvailableVramBytes:           12 * 1024 * 1024 * 1024,
		DedicatedCapacityValid:       true,
		DedicatedUsageValid:          true,
		DedicatedAvailableValid:      true,
		AvailableVramValid:           true,
		AvailableVramKnown:           true,
		DedicatedAvailableProvenance: ProvenanceCalculated,
		CollectedAt:                  start,
	}
	gm.Store(sample)

	fresh := gm.GetLatest()
	if !fresh.IsDedicatedAvailable() || fresh.AvailableVramBytes != 12*1024*1024*1024 {
		t.Fatalf("expected fresh metrics to be valid, got %+v", fresh)
	}

	clk.Advance(DefaultGpuStaleThreshold + time.Second)
	stale := gm.GetLatest()
	if stale.IsDedicatedAvailable() || stale.AvailableVramBytes != 0 || stale.UtilizationValid {
		t.Fatalf("expected stale metrics to downgrade to unknown, got %+v", stale)
	}
}

func TestGpuMonitorRestartableAfterContextCancel(t *testing.T) {
	var calls atomic.Int32
	clk := &fakeClock{now: time.Now()}
	fetcher := func(overrideBytes uint64) (*GpuMetrics, error) {
		calls.Add(1)
		return &GpuMetrics{
			DedicatedTotalBytes: overrideBytes,
			CollectedAt:         clk.Now(),
		}, nil
	}
	gm := NewGpuMonitor(clk, fetcher)
	gm.SetDedicatedVramTotalGB(16)

	ctx1, cancel1 := context.WithCancel(context.Background())
	gm.Start(ctx1, time.Hour)
	// Duplicate Start while running must be a no-op.
	gm.Start(ctx1, time.Hour)
	if got := calls.Load(); got != 1 {
		t.Fatalf("expected 1 synchronous initial fetch, got %d", got)
	}
	cancel1()

	// Wait briefly for goroutine exit so Start can restart cleanly.
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		gm.startMu.Lock()
		running := gm.running
		gm.startMu.Unlock()
		if !running {
			break
		}
		time.Sleep(10 * time.Millisecond)
	}

	ctx2, cancel2 := context.WithCancel(context.Background())
	defer cancel2()
	gm.Start(ctx2, time.Hour)
	if got := calls.Load(); got != 2 {
		t.Fatalf("expected restarted monitor to fetch again (count=2), got %d", got)
	}
	if got := gm.GetLatest().DedicatedTotalBytes; got != 16*1024*1024*1024 {
		t.Fatalf("expected override bytes propagated to fetcher, got %d", got)
	}
}

func TestLoadDedicatedVramOverrideFromEnv(t *testing.T) {
	const sixteenGB = uint64(16 * 1024 * 1024 * 1024)
	if got := LoadDedicatedVramOverrideFromEnv(func(k string) string {
		if k == "FLAC_ANALYZER_DEDICATED_VRAM_GB" {
			return "16"
		}
		return ""
	}); got != sixteenGB {
		t.Fatalf("GB override = %d, want %d", got, sixteenGB)
	}

	if got := LoadDedicatedVramOverrideFromEnv(func(k string) string {
		if k == "FLAC_DEDICATED_VRAM_BYTES" {
			return "8589934592"
		}
		return ""
	}); got != 8*1024*1024*1024 {
		t.Fatalf("bytes override = %d, want 8GB", got)
	}

	if got := LoadDedicatedVramOverrideFromEnv(func(string) string { return "not-a-number" }); got != 0 {
		t.Fatalf("invalid env value should yield 0, got %d", got)
	}
}
