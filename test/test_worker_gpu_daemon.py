from unittest.mock import patch, call, Mock
import torch
from worker import worker_gpu_daemon

def test_handle_cleanup_gpu():
    with patch('worker.worker_gpu_daemon.gc.collect') as mock_gc, \
         patch('worker.worker_gpu_daemon.torch.cuda.is_available', return_value=True) as mock_is_avail, \
         patch('worker.worker_gpu_daemon.torch.cuda.synchronize') as mock_sync, \
         patch('worker.worker_gpu_daemon._clear_cufft_plan_cache') as mock_clear_cufft, \
         patch('worker.worker_gpu_daemon.torch.cuda.empty_cache') as mock_empty_cache:

        device = torch.device('cuda')

        manager = Mock()
        manager.attach_mock(mock_gc, 'gc')
        manager.attach_mock(mock_sync, 'sync')
        manager.attach_mock(mock_clear_cufft, 'clear_cufft')
        manager.attach_mock(mock_empty_cache, 'empty_cache')

        res = worker_gpu_daemon.handle_cleanup_gpu(device)

        assert res["status"] == "success"

        manager.assert_has_calls([
            call.gc(),
            call.sync(device),
            call.clear_cufft(),
            call.empty_cache()
        ])


def test_configure_cuda_caches_caps_cufft_plan_cache():
    fake_cache = Mock(max_size=4096)
    with patch.object(worker_gpu_daemon.torch.backends.cuda, 'cufft_plan_cache', fake_cache):
        worker_gpu_daemon._configure_cuda_caches()
    assert fake_cache.max_size == worker_gpu_daemon._CUFFT_PLAN_CACHE_MAX_SIZE


def test_should_recycle_after_cleanup_on_high_reserved_vram():
    device = torch.device('cuda')
    with patch('worker.worker_gpu_daemon.torch.cuda.is_available', return_value=True), \
         patch('worker.worker_gpu_daemon.torch.cuda.memory_reserved', return_value=worker_gpu_daemon._MAX_POST_CLEANUP_RESERVED_BYTES + 1):
        assert worker_gpu_daemon._should_recycle_after_cleanup(device) is True

    with patch('worker.worker_gpu_daemon.torch.cuda.is_available', return_value=True), \
         patch('worker.worker_gpu_daemon.torch.cuda.memory_reserved', return_value=worker_gpu_daemon._MAX_POST_CLEANUP_RESERVED_BYTES):
        assert worker_gpu_daemon._should_recycle_after_cleanup(device) is False
