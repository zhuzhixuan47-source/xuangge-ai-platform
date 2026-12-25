import unittest
from xg_platform.windows_resource_acquisition import (
    ResourceAcquisition, ResourceAcquisitionError, PipeResourceBundle,
    OverlappedOperationBundle, ResourceQuarantineRegistry, PartialOperationRetention,
)

class ResourceAcquisitionTests(unittest.TestCase):
    def test_owner_transfer_and_release_are_single_owner(self):
        resource = object(); token = ResourceAcquisition(resource, "factory")
        self.assertIs(token.resource, resource)
        token.transfer("factory", "adapter")
        self.assertEqual(token.owner, "adapter")
        with self.assertRaises(ResourceAcquisitionError): token.transfer("factory", "other")
        token.release("adapter")
        self.assertTrue(token.released)
        with self.assertRaises(ResourceAcquisitionError): token.release("adapter")

    def test_pipe_bundle_is_stable_resource_for_operation(self):
        api = object(); pipe = PipeResourceBundle(44, api)
        operation = OverlappedOperationBundle(pipe, 55, object(), bytearray(b"abc"), "write")
        self.assertIs(pipe.acquisition.resource, pipe)
        self.assertIs(operation.acquisition.resource, operation)
        self.assertIn(operation.operation_id, pipe.active_operations)
        operation.mark_terminal("completion_observed")
        self.assertIn(operation.operation_id, pipe.active_operations)
        operation.mark_event_closed()
        pipe.release_operation(operation.operation_id)
        self.assertNotIn(operation.operation_id, pipe.active_operations)

    def test_quarantine_retains_entire_operation_and_parent_pipe(self):
        pipe = PipeResourceBundle(46, object())
        operation = OverlappedOperationBundle(pipe, 57, object(), bytearray(b"payload"), "read")
        operation.quarantine("adapter")
        self.assertIs(pipe.unresolved_operations[operation.operation_id], operation)
        self.assertIs(operation.pipe, pipe)
        self.assertIsNotNone(operation.overlapped)
        self.assertIsNotNone(operation.buffer)
        self.assertEqual(operation.acquisition.owner, "adapter")
        self.assertIn(operation.operation_id, pipe.active_operations)

    def test_mismatched_operation_token_is_rejected(self):
        pipe = PipeResourceBundle(48, object())
        other = object()
        with self.assertRaises(ResourceAcquisitionError):
            OverlappedOperationBundle(pipe, 59, object(), bytearray(), "connect", acquisition=ResourceAcquisition(other, "transport"))

    def test_pipe_and_operation_native_identity_fields_are_immutable(self):
        pipe = PipeResourceBundle(51, object())
        operation = OverlappedOperationBundle(pipe, 52, object(), bytearray(b"x"), "read")
        for name, value in (("pipe_handle", 99), ("api", object()), ("logical_id", "changed"),
                            ("generation", 2), ("acquisition", ResourceAcquisition(pipe, "other"))):
            with self.subTest(name=name), self.assertRaises(AttributeError):
                setattr(pipe, name, value)
        for name, value in (("pipe", PipeResourceBundle(53, object())), ("event_handle", 54),
                            ("overlapped", object()), ("buffer", bytearray(b"y")),
                            ("operation", "write"), ("operation_id", "changed"),
                            ("acquisition", ResourceAcquisition(operation, "other"))):
            with self.subTest(name=name), self.assertRaises(AttributeError):
                setattr(operation, name, value)
        operation.mark_terminal("drained")
        self.assertIn(operation.operation_id, pipe.active_operations)
        operation.mark_event_closed()
        pipe.release_operation(operation.operation_id)
        self.assertNotIn(operation.operation_id, pipe.active_operations)

    def test_none_identity_fields_are_write_once_after_initialization(self):
        pipe = PipeResourceBundle(70, object())
        operation = OverlappedOperationBundle(pipe, 71, None, None, "connect")
        with self.assertRaises(AttributeError):
            operation.overlapped = object()
        with self.assertRaises(AttributeError):
            operation.buffer = bytearray(b"late")
        with self.assertRaises(AttributeError):
            operation.acquisition = ResourceAcquisition(operation, "other")

    def test_registry_maintenance_retries_event_close_without_losing_terminal_state(self):
        pipe = PipeResourceBundle(72, object())
        operation = OverlappedOperationBundle(pipe, 73, object(), None, "connect")
        registry = ResourceQuarantineRegistry()
        registry.register(operation)
        drain_calls = []
        close_calls = []
        def drain(item):
            drain_calls.append(item.operation_id)
            item.mark_terminal("drained")
            return True
        def close_event(item):
            close_calls.append(item.event_handle)
            return len(close_calls) > 1
        self.assertEqual(registry.retry_pending(drain, close_event), 1)
        self.assertEqual(operation.state, "drained")
        self.assertFalse(operation.event_closed)
        self.assertFalse(operation.acquisition.released)
        self.assertEqual(registry.retry_pending(drain, close_event), 0)
        self.assertEqual(len(drain_calls), 1)
        self.assertEqual(len(close_calls), 2)
        self.assertTrue(operation.event_closed)
        self.assertTrue(operation.acquisition.released)
        self.assertFalse(pipe.active_operations)
        self.assertFalse(pipe.unresolved_operations)

    def test_adapter_quarantine_registry_requires_terminal_and_event_close_before_release(self):
        pipe = PipeResourceBundle(71, object())
        operation = OverlappedOperationBundle(pipe, 72, object(), bytearray(b"payload"), "read")
        registry = ResourceQuarantineRegistry()
        registry.register(operation)
        self.assertEqual(operation.acquisition.owner, "adapter")
        self.assertEqual(registry.for_pipe(71), (operation,))
        self.assertFalse(registry.discard_confirmed(operation.operation_id))
        operation.mark_terminal("drained")
        self.assertFalse(registry.discard_confirmed(operation.operation_id))
        operation.mark_event_closed()
        self.assertTrue(registry.discard_confirmed(operation.operation_id))
        self.assertTrue(operation.acquisition.released)
        self.assertEqual(registry.snapshot(), ())
        self.assertFalse(pipe.active_operations)
        self.assertFalse(pipe.unresolved_operations)

    def test_registry_round_robin_prevents_pending_entries_from_starving_later_items(self):
        registry = ResourceQuarantineRegistry()
        pipes = [PipeResourceBundle(80 + i, object()) for i in range(3)]
        operations = [OverlappedOperationBundle(pipes[i], 90 + i, object(), None, "connect") for i in range(3)]
        for operation in operations:
            registry.register(operation)
        drained = []
        def drain(item):
            drained.append(item.operation_id)
            if item is operations[2]:
                item.mark_terminal("drained")
                return True
            return False  # first two remain permanently pending for this probe
        def close_event(item):
            return True
        self.assertEqual(registry.retry_pending(drain, close_event, max_operations=2), 3)
        self.assertEqual(drained, [operations[0].operation_id, operations[1].operation_id])
        self.assertEqual(registry.retry_pending(drain, close_event, max_operations=2), 2)
        self.assertIn(operations[2].operation_id, drained)
        self.assertTrue(operations[2].acquisition.released)
        self.assertEqual({item.operation_id for item in registry.snapshot()}, {operations[0].operation_id, operations[1].operation_id})

    def test_close_fence_and_operation_registration_are_atomic(self):
        import threading
        for iteration in range(40):
            pipe = PipeResourceBundle(200 + iteration, object())
            barrier = threading.Barrier(3)
            registered = []
            closed = []
            def register():
                barrier.wait()
                try:
                    pipe.register_operation("op")
                    registered.append(True)
                except ResourceAcquisitionError:
                    registered.append(False)
            def request_close():
                barrier.wait()
                closed.append(pipe.request_close())
            a = threading.Thread(target=register)
            b = threading.Thread(target=request_close)
            a.start(); b.start(); barrier.wait(); a.join(1); b.join(1)
            self.assertFalse(a.is_alive() or b.is_alive())
            self.assertEqual(len(registered), 1)
            self.assertEqual(len(closed), 1)
            if registered[0]:
                self.assertFalse(closed[0])
                self.assertIn("op", pipe.active_operations)
            else:
                self.assertTrue(closed[0])
                self.assertFalse(pipe.active_operations)
            with self.assertRaises(ResourceAcquisitionError):
                pipe.register_operation("late-op")

    def test_partial_operation_holds_parent_pipe_until_event_cleanup(self):
        pipe = PipeResourceBundle(199, object())
        registry = ResourceQuarantineRegistry()
        class Api:
            def close_handle(self, handle): return True
        partial = __import__("xg_platform.windows_resource_acquisition", fromlist=["PartialOperationRetention"]).PartialOperationRetention(
            pipe, Api(), None, "read", 299, object())
        registry.register_partial(partial)
        self.assertIn(partial.retention_id, pipe.active_operations)
        self.assertFalse(pipe.request_close())
        with self.assertRaises(ResourceAcquisitionError):
            pipe.register_operation("late")
        self.assertEqual(registry.retry_partial_pending(), 0)
        self.assertNotIn(partial.retention_id, pipe.active_operations)
        self.assertTrue(pipe.request_close())

    def test_discard_partial_waits_for_maintenance_event_close_before_releasing_pipe(self):
        import threading
        pipe = PipeResourceBundle(300, object())
        registry = ResourceQuarantineRegistry()
        class BlockingApi:
            def __init__(self):
                self.entered = threading.Event()
                self.release = threading.Event()
                self.close_calls = 0
            def close_handle(self, handle):
                self.close_calls += 1
                self.entered.set()
                self.release.wait(2)
                return True
        api = BlockingApi()
        partial = PartialOperationRetention(pipe, api, None, "read", 301, object())
        registry.register_partial(partial)
        retry_results = []
        discard_results = []
        discard_done = threading.Event()
        retry_thread = threading.Thread(target=lambda: retry_results.append(registry.retry_partial_pending()))
        retry_thread.start()
        self.assertTrue(api.entered.wait(1))
        discard_thread = threading.Thread(target=lambda: (discard_results.append(registry.discard_partial(partial.retention_id)), discard_done.set()))
        discard_thread.start()
        self.assertFalse(discard_done.wait(0.05))
        # The parent Pipe reservation must remain live until Event CloseHandle returns.
        self.assertIn(partial.retention_id, pipe.active_operations)
        self.assertFalse(pipe.request_close())
        api.release.set()
        retry_thread.join(2); discard_thread.join(2)
        self.assertFalse(retry_thread.is_alive() or discard_thread.is_alive())
        self.assertEqual(retry_results, [0])
        self.assertEqual(discard_results, [False])
        self.assertEqual(api.close_calls, 1)
        self.assertFalse(pipe.active_operations)
        self.assertTrue(pipe.request_close())

    def test_invalid_operation_kind_is_rejected(self):
        pipe = PipeResourceBundle(49, object())
        with self.assertRaises(ValueError):
            OverlappedOperationBundle(pipe, 60, object(), bytearray(), "delete")

if __name__ == "__main__": unittest.main()
