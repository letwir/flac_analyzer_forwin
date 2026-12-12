package dispatcher

import (
	"context"
	"sync"
	"sync/atomic"
	"testing"
)

type fakePooledClient struct {
	mu        sync.Mutex
	id        int
	alive     bool
	taskCount int
	closedCnt int
}

func (f *fakePooledClient) IsAlive() bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.alive
}

func (f *fakePooledClient) TaskCount() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.taskCount
}

func (f *fakePooledClient) ForceClose() error {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.alive = false
	f.closedCnt++
	return nil
}

func TestProcessPoolLifecycleRecycleAndTrim(t *testing.T) {
	var spawned atomic.Int32
	var reportedSize atomic.Int32
	pool := NewProcessPool(ProcessPoolConfig[*fakePooledClient]{
		Name:             "TestPool",
		Capacity:         2,
		RecycleThreshold: 2,
		Factory: func(id int) (*fakePooledClient, error) {
			spawned.Add(1)
			return &fakePooledClient{id: id, alive: true}, nil
		},
		OnPoolSizeChanged: func(size int) {
			reportedSize.Store(int32(size))
		},
	})
	defer pool.Close()

	if err := pool.Prewarm(context.Background(), 2); err != nil {
		t.Fatalf("Prewarm: %v", err)
	}
	if pool.Size() != 2 || reportedSize.Load() != 2 {
		t.Fatalf("expected pool size 2, got size=%d reported=%d", pool.Size(), reportedSize.Load())
	}

	c1, err := pool.Acquire(context.Background())
	if err != nil {
		t.Fatalf("Acquire c1: %v", err)
	}
	c1.taskCount = 2 // hits recycle threshold
	pool.Release(c1)

	if c1.IsAlive() {
		t.Fatal("recycled client must be closed")
	}
	if pool.Size() != 1 {
		t.Fatalf("expected size 1 after recycling c1, got %d", pool.Size())
	}

	// TrimIdle(0) removes remaining idle client.
	evicted := pool.TrimIdle(0)
	if evicted != 1 || pool.Size() != 0 {
		t.Fatalf("TrimIdle(0) evicted=%d size=%d want 1/0", evicted, pool.Size())
	}

	// Next Acquire spawns a fresh client cleanly.
	c2, err := pool.Acquire(context.Background())
	if err != nil || !c2.IsAlive() {
		t.Fatalf("Acquire after trim failed: c2=%+v err=%v", c2, err)
	}
	pool.Release(c2)
	if err := pool.Close(); err != nil {
		t.Fatalf("Close: %v", err)
	}
	if c2.IsAlive() || pool.Size() != 0 {
		t.Fatal("Close must terminate all clients and zero pool size")
	}
}
