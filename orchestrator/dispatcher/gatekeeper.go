// Package dispatcher provides actors, worker pool coordination, and IO monad execution.
// PureMorph: GatekeeperInput -> GatekeeperDecision
package dispatcher

import (
	"fmt"
	"time"
)

// GatekeeperInput encapsulates all parameters required for pure pre-flight dispatch decisions.
type GatekeeperInput struct {
	StorageMode         StorageMode
	EstimatedTaskDisk   uint64
	AvailPhys           uint64
	InFlightRam         uint64
	EstimatedTaskRam    uint64
	MinAvailRam         uint64
	MemoryLoad          uint32
	AvailDisk           uint64
	MinAvailDisk        uint64
	GpuUtilization      float64
	AvailVram           uint64
	MinAvailVram        uint64
	EstimatedTaskVram   uint64
	GPURequired         bool
	DedicatedVramKnown  bool
	DedicatedVramStatus string
	MaxGpuUtilization   float64
	EnableGpuThrottle   bool
	AllowHighMemoryDisk bool
	RetryDelay          time.Duration
}

// GatekeeperDecision encapsulates the decision result of EvaluateGoNoGoPure.
type GatekeeperDecision struct {
	IsGo                bool
	WaitDuration        time.Duration
	Reason              string
	StorageMode         StorageMode
	EstimatedRamBytes   uint64
	EffectiveAvailBytes uint64
	RequiredBytes       uint64
	MemoryLoad          uint32
	AvailDiskBytes      uint64
	MinAvailDiskBytes   uint64
	GpuUtilization      float64
	AvailVramBytes      uint64
	RequiredVramBytes   uint64
	IsGpuBlock          bool
}

func admissionKey(task TaskPayload) string {
	return fmt.Sprintf("%s\x00%d", task.FlacPath, task.TrackNumber)
}

func canReserveRamPure(reserved, request, totalPhys uint64, maxRamRatio float64) bool {
	if totalPhys == 0 || maxRamRatio <= 0 || maxRamRatio > 1 {
		return false
	}
	budget := ramBudget(totalPhys, maxRamRatio)
	return request <= budget && reserved <= budget-request
}

// EvaluateGoNoGoPure evaluates whether a task can be dispatched without side-effects (Pure Domain Morphism).
// PureMorph: EvaluateGoNoGoPure
func EvaluateGoNoGoPure(in GatekeeperInput) GatekeeperDecision {
	retryDelay := in.RetryDelay
	if retryDelay <= 0 {
		retryDelay = 20 * time.Second
	}

	// 1. Disk Space Check (Storage Defense)
	requiredDisk := in.MinAvailDisk
	if in.StorageMode == StorageModeDisk {
		var ok bool
		requiredDisk, ok = checkedAddUint64(requiredDisk, in.EstimatedTaskDisk)
		if !ok {
			return GatekeeperDecision{Reason: "required disk estimate overflow", StorageMode: in.StorageMode}
		}
	}
	if requiredDisk > 0 && in.AvailDisk < requiredDisk {
		return GatekeeperDecision{
			IsGo:              false,
			WaitDuration:      retryDelay,
			Reason:            fmt.Sprintf("Available Disk Space (%.2f GB) < Required (%.2f GB = Task %.2f GB + MinAvail %.2f GB)", float64(in.AvailDisk)/(1024*1024*1024), float64(requiredDisk)/(1024*1024*1024), float64(in.EstimatedTaskDisk)/(1024*1024*1024), float64(in.MinAvailDisk)/(1024*1024*1024)),
			StorageMode:       in.StorageMode,
			EstimatedRamBytes: in.EstimatedTaskRam,
			MemoryLoad:        in.MemoryLoad,
			AvailDiskBytes:    in.AvailDisk,
			MinAvailDiskBytes: in.MinAvailDisk,
		}
	}

	// 2. RAM Capacity & MemoryLoad Check
	var effectiveAvailBytes uint64
	if in.AvailPhys > in.InFlightRam {
		effectiveAvailBytes = in.AvailPhys - in.InFlightRam
	} else {
		effectiveAvailBytes = 0
	}

	// Disk Mode intentionally separates the task's working-set reservation
	// from the SHM safety floor: audio stems are spooled to disk, so requiring
	// the full SHM reserve here would defeat the fallback and starve the queue.
	requiredBytes, ok := checkedAddUint64(in.EstimatedTaskRam, in.MinAvailRam)
	if !ok {
		return GatekeeperDecision{Reason: "required RAM estimate overflow", StorageMode: in.StorageMode}
	}
	if in.StorageMode == StorageModeDisk {
		requiredBytes = in.EstimatedTaskRam
	}
	if effectiveAvailBytes < requiredBytes {
		return GatekeeperDecision{
			IsGo:                false,
			WaitDuration:        retryDelay,
			Reason:              fmt.Sprintf("Effective Avail RAM (%d MB = Avail %d MB - InFlight %d MB) < Required (%d MB = Task %d MB + MinAvail %d MB)", effectiveAvailBytes/1024/1024, in.AvailPhys/1024/1024, in.InFlightRam/1024/1024, requiredBytes/1024/1024, in.EstimatedTaskRam/1024/1024, in.MinAvailRam/1024/1024),
			StorageMode:         in.StorageMode,
			EstimatedRamBytes:   in.EstimatedTaskRam,
			EffectiveAvailBytes: effectiveAvailBytes,
			RequiredBytes:       requiredBytes,
			MemoryLoad:          in.MemoryLoad,
			AvailDiskBytes:      in.AvailDisk,
			MinAvailDiskBytes:   in.MinAvailDisk,
		}
	}

	if in.MemoryLoad >= 90 && !(in.AllowHighMemoryDisk && in.StorageMode == StorageModeDisk) {
		return GatekeeperDecision{
			IsGo:                false,
			WaitDuration:        retryDelay,
			Reason:              fmt.Sprintf("System MemoryLoad too high (%d%% >= 90%%)", in.MemoryLoad),
			StorageMode:         in.StorageMode,
			EstimatedRamBytes:   in.EstimatedTaskRam,
			EffectiveAvailBytes: effectiveAvailBytes,
			RequiredBytes:       requiredBytes,
			MemoryLoad:          in.MemoryLoad,
			AvailDiskBytes:      in.AvailDisk,
			MinAvailDiskBytes:   in.MinAvailDisk,
		}
	}

	// GPU-required work is never admitted on an unknown dedicated-VRAM sample.
	// This is intentionally independent of the utilization throttle switch.
	if in.GPURequired && !in.DedicatedVramKnown {
		reason := "Dedicated VRAM availability is unknown"
		if in.DedicatedVramStatus != "" {
			reason += ": " + in.DedicatedVramStatus
		}
		return GatekeeperDecision{
			IsGo: false, WaitDuration: retryDelay, Reason: reason, StorageMode: in.StorageMode,
			EstimatedRamBytes: in.EstimatedTaskRam, EffectiveAvailBytes: effectiveAvailBytes, RequiredBytes: requiredBytes,
			MemoryLoad: in.MemoryLoad, AvailDiskBytes: in.AvailDisk, MinAvailDiskBytes: in.MinAvailDisk,
			GpuUtilization: in.GpuUtilization, AvailVramBytes: in.AvailVram, IsGpuBlock: true,
		}
	}

	// 3. GPU & VRAM Throttle Defense (Only evaluated if enabled)
	if in.EnableGpuThrottle {
		// GPU 負荷率判定 (例: Max 85%)
		if in.MaxGpuUtilization > 0 && in.GpuUtilization >= (in.MaxGpuUtilization*100) {
			return GatekeeperDecision{
				IsGo:                false,
				WaitDuration:        retryDelay,
				Reason:              fmt.Sprintf("GPU Utilization too high (%.1f%% >= %.1f%% threshold)", in.GpuUtilization, in.MaxGpuUtilization*100),
				StorageMode:         in.StorageMode,
				EstimatedRamBytes:   in.EstimatedTaskRam,
				EffectiveAvailBytes: effectiveAvailBytes,
				RequiredBytes:       requiredBytes,
				MemoryLoad:          in.MemoryLoad,
				AvailDiskBytes:      in.AvailDisk,
				MinAvailDiskBytes:   in.MinAvailDisk,
				GpuUtilization:      in.GpuUtilization,
				AvailVramBytes:      in.AvailVram,
				IsGpuBlock:          true,
			}
		}

		// VRAM 空き容量判定
		if in.MinAvailVram > 0 && (!in.GPURequired || in.DedicatedVramKnown) {
			requiredVram, ok := checkedAddUint64(in.EstimatedTaskVram, in.MinAvailVram)
			if !ok {
				return GatekeeperDecision{Reason: "required VRAM estimate overflow", StorageMode: in.StorageMode}
			}
			if in.AvailVram < requiredVram {
				return GatekeeperDecision{
					IsGo:                false,
					WaitDuration:        retryDelay,
					Reason:              fmt.Sprintf("Available VRAM (%.2f GB) < Required (%.2f GB = Task %.2f GB + MinAvail %.2f GB)", float64(in.AvailVram)/(1024*1024*1024), float64(requiredVram)/(1024*1024*1024), float64(in.EstimatedTaskVram)/(1024*1024*1024), float64(in.MinAvailVram)/(1024*1024*1024)),
					StorageMode:         in.StorageMode,
					EstimatedRamBytes:   in.EstimatedTaskRam,
					EffectiveAvailBytes: effectiveAvailBytes,
					RequiredBytes:       requiredBytes,
					MemoryLoad:          in.MemoryLoad,
					AvailDiskBytes:      in.AvailDisk,
					MinAvailDiskBytes:   in.MinAvailDisk,
					GpuUtilization:      in.GpuUtilization,
					AvailVramBytes:      in.AvailVram,
					RequiredVramBytes:   requiredVram,
					IsGpuBlock:          true,
				}
			}
		}
	}

	return GatekeeperDecision{
		IsGo:                true,
		WaitDuration:        0,
		Reason:              "Approved",
		StorageMode:         in.StorageMode,
		EstimatedRamBytes:   in.EstimatedTaskRam,
		EffectiveAvailBytes: effectiveAvailBytes,
		RequiredBytes:       requiredBytes,
		MemoryLoad:          in.MemoryLoad,
		AvailDiskBytes:      in.AvailDisk,
		MinAvailDiskBytes:   in.MinAvailDisk,
		GpuUtilization:      in.GpuUtilization,
		AvailVramBytes:      in.AvailVram,
	}
}
