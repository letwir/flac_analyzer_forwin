package state

// ReadStore defines the read-only persistence port for task state inspection
// (e.g. -check-only preflight and read-only CLI queries).
type ReadStore interface {
	GetTaskState(filePath string, trackNumber int) (TaskState, error)
	CountWaitingTasks() (int64, error)
	Close() error
}

// QueueStore defines the full durable task-queue persistence port used by Dispatcher.
type QueueStore interface {
	ReadStore
	ResetStaleTasks() (int64, error)
	CheckOrInsertBatch(tasks []CheckOrInsertTask) ([]bool, error)
	CheckOrInsertRequiredAnalysisWithRequeue(filePath string, trackNumber int, payloadJSON string, force, requeueCompleted bool) (bool, error)
	ClaimPendingTasksInOrder(limit int, order PendingTaskOrder) ([]QueuedTask, error)
	RequeueRetryableTasks(limit, minAgeSec int) (int64, error)
	ParkTaskForRetry(filePath string, trackNumber int, reason string, delaySec int) error
	UpdateStatus(filePath string, trackNumber int, status TaskStatus, errMsg string) error
	ClaimSingleTask(filePath string, trackNumber int, payloadJSON string, force, recoverActive bool) (bool, error)
	ClaimSingleTaskRequiredAnalysis(filePath string, trackNumber int, payloadJSON string, force, recoverActive bool) (bool, error)
	Flush() error
}

var (
	_ ReadStore  = (*DB)(nil)
	_ QueueStore = (*DB)(nil)
)
