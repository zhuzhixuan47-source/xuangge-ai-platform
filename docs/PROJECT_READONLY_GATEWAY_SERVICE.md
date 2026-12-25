# Project Read-only Gateway Service Composition

Status: COMPOSED / TESTED LOCALLY / NOT ACTIVATED.

## Purpose

`project_readonly_gateway_service.py` is the explicit composition root for the three bounded project read-only tools. It composes the existing `Win32GatewayHostAdapter`, `GatewayServiceHost`, `GatewayServiceHostExecutor`, and `ToolGateway` through the trusted `create_project_readonly_gateway()` factory.

## Closed capability set

- `project.list_directory` → `xg_platform.project_readonly_handlers:list_directory`
- `project.read_text` → `xg_platform.project_readonly_handlers:read_text`
- `project.read_test_result` → `xg_platform.project_readonly_handlers:read_test_result`

The Gateway Host handler allowlist is derived only from these three static HandlerRefs. ToolGateway continues to enforce `project.read`, exact input schemas, one-use approval tickets, audit-first execution, and bounded outputs.

## Activation boundary

The composition root hard-codes `allow_process_creation=False` and exposes no activation override. Importing or composing it does not install/register a Windows service, create a Worker, open a Pipe, start a listener, or create a network endpoint. It establishes the pinned service identity using the existing trusted factory. Worker process creation remains unavailable until a separate reviewed activation path is designed and approved.

The returned `ProjectReadonlyGatewayService.shutdown()` delegates to Guardian cleanup. It does not install or control the Windows Service Control Manager (SCM).

## Verification

The four composition tests use an injected fake OS adapter and verify exact three-tool closure, exact three-handler allowlist, service identity establishment, hard-disabled process creation, absence of an activation override, and an end-to-end approval → audit → Gateway Host → fake Worker Pipe lifecycle → cleanup flow. They do not prove native Windows service identity, real Pipe authentication, or production Worker execution.

## Remaining gates

1. SCM service installation and service-account provisioning remain NOT IMPLEMENTED.
2. Real Windows service identity and Pipe ACL/peer authentication remain NOT TESTED by this composition test.
3. Real Worker process creation remains DISABLED.
4. AgentRuntime integration remains NOT IMPLEMENTED.
5. Independent read-only audit remains pending.

