import json
import unittest

from xg_platform.guardian_ipc_contract import (
    GuardianIpcContractError, GuardianOperation, GuardianRequestStatus,
    GuardianResultCode, GuardianRpcRequest, GuardianRpcResponse,
    MAX_MESSAGE_BYTES, PROTOCOL_MAJOR, negotiate_protocol,
)

SID = "a" * 32
REQ = "b" * 32
MSG = "c" * 32
NONCE = "d" * 32
EPOCH = "e" * 32
GENERATION = 7
POLICY = "f" * 64


def make_request(**overrides):
    values = dict(
        session_id=SID, request_id=REQ, message_id=MSG, issued_at_ms=1000,
        expires_at_ms=6000, nonce=NONCE, operation=GuardianOperation.CREATE_REQUEST,
        handler_id="echo", capability="worker.execute", payload={"text": "hello"},
        policy_fingerprint=POLICY, authorization_ticket="opaque-test-ticket",
    )
    values.update(overrides)
    return GuardianRpcRequest.create(**values)


class GuardianIpcContractTests(unittest.TestCase):
    def test_request_round_trip_is_canonical_and_data_only(self):
        request = make_request()
        decoded = GuardianRpcRequest.from_json(request.to_json())
        self.assertEqual(decoded, request)
        self.assertNotIn("process_handle", request.to_json())
        self.assertNotIn("native_handle", request.to_json())

    def test_response_round_trip_contains_logical_ids_only(self):
        response = GuardianRpcResponse(
            PROTOCOL_MAJOR, 0, SID, REQ, MSG, EPOCH, GENERATION, GuardianResultCode.OK,
            GuardianRequestStatus.PREPARED, ("1" * 32,), False, 7,
        )
        self.assertEqual(GuardianRpcResponse.from_json(response.to_json()), response)
        self.assertNotIn("process_handle", response.to_json())
        payload = json.loads(response.to_json())
        self.assertEqual(payload["guardian_instance_id"], EPOCH)
        self.assertEqual(payload["owner_generation"], GENERATION)
        self.assertNotIn("guardian_epoch", payload)

    def test_payload_digest_is_bound_to_canonical_payload(self):
        raw = json.loads(make_request().to_json())
        raw["payload"]["text"] = "changed"
        with self.assertRaises(GuardianIpcContractError):
            GuardianRpcRequest.from_json(json.dumps(raw))

    def test_payload_rejects_native_handle_fields_recursively(self):
        for payload in ({"process_handle": 123}, {"nested": {"raw-handle": 1}}, {"items": [{"ptr": 5}]}, {"processHandle": 7}, {"overlappedPointer": 8}):
            with self.subTest(payload=payload), self.assertRaises(GuardianIpcContractError):
                make_request(payload=payload)

    def test_native_resource_field_names_are_rejected_across_casing_and_separators(self):
        forbidden_keys = (
            "HANDLE", "NATIVE_HANDLE", "PROCESS_HANDLE", "JobHandle",
            "nativeHandle", "process-handle", "native-handle",
            "PROCESS-HANDLE", "pointer", "POINTER", "Ptr", "PTR",
            "overlappedPointer", "HANDLE_VALUE", "PROCESSHANDLE",
            "POINTER_VALUE", "PTR_VALUE",
            "NATIVEHANDLEVALUE", "PROCESSHANDLEVALUE",
            "NATIVEPOINTERVALUE", "PROCESSPOINTERVALUE",
            "NATIVEPTRVALUE", "PROCESSPTRVALUE",
            "RESOURCEHANDLEVALUE", "RESOURCEPOINTERADDRESS",
            "RESOURCEPTRVALUE", "nAtIvEhAnDlEvAlUe",
            "PrOcEsShAnDlEvAlUe", "nativePointerValue",
            "processPtrValue",
        )
        for key in forbidden_keys:
            with self.subTest(key=key), self.assertRaises(GuardianIpcContractError):
                make_request(payload={key: 1})

    def test_native_resource_field_names_are_rejected_recursively(self):
        nested_payloads = (
            {"outer": {"HANDLE": 1}},
            {"outer": [{"NATIVE_HANDLE": 2}]},
            {"outer": {"inner-object": {"ProcessHandle": 3}}},
            {"items": [{"resource": {"native-handle": 4}}]},
            {"outer": {"deeper": [{"PTR": 5}]}},
            {"outer": [{"native": {"NATIVEHANDLEVALUE": 6}}]},
            {"outer": {"inner": [{"RESOURCEPOINTERADDRESS": 7}]}},
            {"items": [{"PROCESSPTRVALUE": 8}]},
        )
        for payload in nested_payloads:
            with self.subTest(payload=payload), self.assertRaises(GuardianIpcContractError):
                make_request(payload=payload)

    def test_ordinary_handler_fields_are_not_misclassified_as_handles(self):
        request = make_request(payload={"handler": "echo", "handler_id": "worker.echo"})
        self.assertEqual(GuardianRpcRequest.from_json(request.to_json()), request)

    def test_duplicate_json_keys_are_rejected(self):
        raw = make_request().to_json()
        duplicate = raw[:-1] + ',"request_id":"' + ("9" * 32) + '"}'
        with self.assertRaises(GuardianIpcContractError):
            GuardianRpcRequest.from_json(duplicate)

    def test_unknown_request_fields_are_rejected(self):
        raw = json.loads(make_request().to_json())
        raw["native_handle"] = 123
        with self.assertRaises(GuardianIpcContractError):
            GuardianRpcRequest.from_json(json.dumps(raw))

    def test_invalid_identifier_and_boolean_timestamp_are_rejected(self):
        with self.assertRaises(GuardianIpcContractError):
            make_request(request_id="not-an-id")
        with self.assertRaises(GuardianIpcContractError):
            make_request(issued_at_ms=True)

    def test_request_lifetime_is_bounded(self):
        with self.assertRaises(GuardianIpcContractError):
            make_request(expires_at_ms=400000)

    def test_protocol_negotiation_chooses_highest_exact_common_version(self):
        self.assertEqual(negotiate_protocol([(1, 0), (1, 1)], [(1, 0), (1, 1)]), (1, 1))
        with self.assertRaises(GuardianIpcContractError):
            negotiate_protocol([(1, 0)], [(2, 0)])
        with self.assertRaises(GuardianIpcContractError):
            negotiate_protocol([(0, 9)], [(0, 9)])

    def test_message_size_is_bounded(self):
        with self.assertRaises(GuardianIpcContractError):
            GuardianRpcRequest.from_json(b" " * (MAX_MESSAGE_BYTES + 1))

    def test_non_finite_payload_number_is_rejected(self):
        with self.assertRaises(GuardianIpcContractError):
            make_request(payload={"number": float("nan")})


    def test_payload_complexity_and_size_are_bounded(self):
        with self.assertRaises(GuardianIpcContractError):
            make_request(payload={"large": "x" * 8193})
        with self.assertRaises(GuardianIpcContractError):
            make_request(payload={f"field{i}": "x" * 8192 for i in range(5)})
        nested = {}
        cursor = nested
        for _ in range(10):
            cursor["next"] = {}
            cursor = cursor["next"]
        with self.assertRaises(GuardianIpcContractError):
            make_request(payload=nested)

    def test_invalid_utf8_and_non_object_root_are_rejected(self):
        with self.assertRaises(GuardianIpcContractError):
            GuardianRpcRequest.from_json(b"\\xff")
        with self.assertRaises(GuardianIpcContractError):
            GuardianRpcRequest.from_json("[]")

    def test_duplicate_nested_payload_keys_are_rejected(self):
        raw = make_request().to_json()
        raw = raw.replace('"payload":{"text":"hello"}', '"payload":{"text":"hello","text":"again"}')
        with self.assertRaises(GuardianIpcContractError):
            GuardianRpcRequest.from_json(raw)

    def test_response_rejects_legacy_epoch_and_invalid_owner_generation(self):
        response = GuardianRpcResponse(
            PROTOCOL_MAJOR, 0, SID, REQ, MSG, EPOCH, GENERATION, GuardianResultCode.OK,
            GuardianRequestStatus.CLOSED, (), False, 1,
        )
        legacy = json.loads(response.to_json())
        legacy["guardian_epoch"] = legacy.pop("guardian_instance_id")
        legacy.pop("owner_generation")
        with self.assertRaises(GuardianIpcContractError):
            GuardianRpcResponse.from_json(json.dumps(legacy))
        for invalid in (True, 0, -1, "7"):
            malformed = json.loads(response.to_json())
            malformed["owner_generation"] = invalid
            with self.subTest(owner_generation=invalid), self.assertRaises(GuardianIpcContractError):
                GuardianRpcResponse.from_json(json.dumps(malformed))

    def test_response_rejects_native_resource_field(self):
        raw = json.loads(GuardianRpcResponse(
            PROTOCOL_MAJOR, 0, SID, REQ, MSG, EPOCH, GENERATION, GuardianResultCode.OK,
            GuardianRequestStatus.CLOSED, (), False, 1,
        ).to_json())
        raw["process_handle"] = 99
        with self.assertRaises(GuardianIpcContractError):
            GuardianRpcResponse.from_json(json.dumps(raw))


if __name__ == "__main__":
    unittest.main()
