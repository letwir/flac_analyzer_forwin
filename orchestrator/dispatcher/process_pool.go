package dispatcher

import (
	"context"
	"fmt"
	"sync"
)

// PooledProcess is the uniform lifecycle contract satisfied by resident Python
// daemon clients (DemucsDaemonClient, WorkerDaemonClient, and test fakes).
type PooledProcess interface {
	IsAlive() bool
	TaskCount() int
	ForceClose() error
}

// PooledProcessConstraint adds comparable for generic pool storage.
type PooledProcessConstraint interface {
	comparable
	PooledProcess
}

// ProcessPoolConfig configures a generic bounded pool of resident worker processes.
type ProcessPoolConfig[C PooledProcessConstraint] struct {
	Name              string
	Capacity          int
	RecycleThreshold  int
	Factory           func(id int) (C, error)
	OnPoolSizeChanged func(size int)
	Logger            func(format string, v ...interface{})
}

// ProcessPool manages bounded spawn reservation, idle reuse, recycling, trimming,
// and deadlock-free teardown for any PooledProcess implementation.
type ProcessPool[C PooledProcessConstraint] struct {
	mu               sync.Mutex
	cond             *sync.Cond
	name             string
	capacity         int
	recycleThreshold int
	clients          []C
	idle             []C
	spawning         bool
	isClosed         bool
	nextID           int
	factory          func(id int) (C, error)
	onSizeChanged    func(size int)
	logger           func(format string, v ...interface{})
}

// NewProcessPool creates a generic bounded ProcessPool.
func NewProcessPool[C PooledProcessConstraint](cfg ProcessPoolConfig[C]) *ProcessPool[C] {
	capVal := cfg.Capacity
	if capVal <= 0 {
		capVal = 1
	}
	name := cfg.Name
	if name == "" {
		name = "ProcessPool"
	}
	loggerFn := cfg.Logger
	if loggerFn == nil {
		loggerFn = func(string, ...interface{}) {}
	}
	p := &ProcessPool[C]{
		name:             name,
		capacity:         capVal,
		recycleThreshold: cfg.RecycleThreshold,
		clients:          make([]C, 0, capVal),
		idle:             make([]C, 0, capVal),
		nextID:           1,
		factory:          cfg.Factory,
		onSizeChanged:    cfg.OnPoolSizeChanged,
		logger:           loggerFn,
	}
	p.cond = sync.NewCond(&p.mu)
	return p
}

func (p *ProcessPool[C]) reportSizeLocked() {
	if p.onSizeChanged != nil {
		p.onSizeChanged(len(p.clients))
	}
}

func (p *ProcessPool[C]) waitForChangeLocked(ctx context.Context) {
	stopWake := context.AfterFunc(ctx, func() {
		p.mu.Lock()
		p.cond.Broadcast()
		p.mu.Unlock()
	})
	p.cond.Wait()
	stopWake()
}

func (p *ProcessPool[C]) spawnReservedLocked(id int, idle bool) (C, error) {
	var zero C
	p.mu.Unlock()
	client, err := p.factory(id)
	p.mu.Lock()
	p.spawning = false
	defer p.cond.Broadcast()

	if err != nil {
		return zero, err
	}
	if p.isClosed {
		_ = client.ForceClose()
		return zero, fmt.Errorf("%s closed during spawn", p.name)
	}
	p.clients = append(p.clients, client)
	if idle {
		p.idle = append(p.idle, client)
	}
	p.reportSizeLocked()
	return client, nil
}

func (p *ProcessPool[C]) removeClientLocked(target C) {
	for i, c := range p.clients {
		if c == target {
			p.clients = append(p.clients[:i], p.clients[i+1:]...)
			return
		}
	}
}

// Prewarm eagerly spawns up to count resident clients into the idle queue.
func (p *ProcessPool[C]) Prewarm(ctx context.Context, count int) error {
	p.mu.Lock()
	defer p.mu.Unlock()

	if count > p.capacity {
		count = p.capacity
	}
	for len(p.clients) < count {
		if p.isClosed {
			return fmt.Errorf("%s is closed", p.name)
		}
		if err := ctx.Err(); err != nil {
			return err
		}
		if p.spawning {
			p.waitForChangeLocked(ctx)
			continue
		}
		p.spawning = true
		id := p.nextID
		p.nextID++
		if _, err := p.spawnReservedLocked(id, true); err != nil {
			return fmt.Errorf("%s prewarm client-%d failed: %w", p.name, id, err)
		}
	}
	return nil
}

// Acquire returns a healthy client from the idle stack, spawns one within capacity,
// or waits until a client is released or ctx is cancelled.
func (p *ProcessPool[C]) Acquire(ctx context.Context) (C, error) {
	var zero C
	p.mu.Lock()
	defer p.mu.Unlock()

	for {
		if p.isClosed {
			return zero, fmt.Errorf("%s is closed", p.name)
		}
		if err := ctx.Err(); err != nil {
			return zero, err
		}

		if len(p.idle) > 0 {
			client := p.idle[len(p.idle)-1]
			p.idle = p.idle[:len(p.idle)-1]
			if client.IsAlive() {
				return client, nil
			}
			_ = client.ForceClose()
			p.removeClientLocked(client)
			p.reportSizeLocked()
			p.spawning = true
			id := p.nextID
			p.nextID++
			return p.spawnReservedLocked(id, false)
		}

		if len(p.clients) < p.capacity && !p.spawning {
			p.spawning = true
			id := p.nextID
			p.nextID++
			return p.spawnReservedLocked(id, false)
		}

		p.waitForChangeLocked(ctx)
	}
}

// Release returns a client to the pool, recycling it if it died or reached RecycleThreshold.
func (p *ProcessPool[C]) Release(client C) {
	var zero C
	if client == zero {
		return
	}
	p.mu.Lock()
	if p.isClosed {
		p.mu.Unlock()
		_ = client.ForceClose()
		return
	}
	if !client.IsAlive() || (p.recycleThreshold > 0 && client.TaskCount() >= p.recycleThreshold) {
		p.removeClientLocked(client)
		p.reportSizeLocked()
		p.cond.Broadcast()
		p.mu.Unlock()
		_ = client.ForceClose()
		return
	}
	p.idle = append(p.idle, client)
	p.cond.Broadcast()
	p.mu.Unlock()
}

// TrimIdle closes excess idle processes so at most keepIdle remain warm.
func (p *ProcessPool[C]) TrimIdle(keepIdle int) int {
	if keepIdle < 0 {
		keepIdle = 0
	}
	p.mu.Lock()
	var evicted []C
	for len(p.idle) > keepIdle {
		victim := p.idle[len(p.idle)-1]
		p.idle = p.idle[:len(p.idle)-1]
		p.removeClientLocked(victim)
		evicted = append(evicted, victim)
	}
	if len(evicted) > 0 {
		p.reportSizeLocked()
		p.cond.Broadcast()
	}
	p.mu.Unlock()

	for _, victim := range evicted {
		_ = victim.ForceClose()
	}
	return len(evicted)
}

// Size reports the current total number of managed clients (active + idle).
func (p *ProcessPool[C]) Size() int {
	p.mu.Lock()
	defer p.mu.Unlock()
	return len(p.clients)
}

// Close shuts down the pool and terminates all managed processes outside p.mu.
func (p *ProcessPool[C]) Close() error {
	p.mu.Lock()
	p.isClosed = true
	clients := p.clients
	p.clients = nil
	p.idle = nil
	p.reportSizeLocked()
	p.cond.Broadcast()
	p.mu.Unlock()

	for _, c := range clients {
		_ = c.ForceClose()
	}
	return nil
}

var _ PooledProcess = (*DemucsDaemonClient)(nil)
