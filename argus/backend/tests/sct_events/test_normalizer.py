import pytest

from argus.backend.plugins.sct.events.normalizer import normalize, scrub

STALL_HEADER = (
    "(DatabaseLogEvent Severity.ERROR) period_type=one-time event_id=eba4ffd2-f5b2-4a18-8568-c5abd7252d50: "
    "type=TOPOLOGY_BARRIER_STALL regex=token_metadata - topology version \\d+ held for line_number=103315 "
    "node=longevity-200k-db-node-9ffdb400-0-{node} build_id=be6abbc749aa2d7e7d0a76323eafe2ed3a65658a\n"
    "2026-12-05T11:22:56.816 longevity-200k-db-node-9ffdb400-0-{node} !WARNING | scylla[17592]  [shard {shard}:sl:d] "
    "token_metadata - topology version 12912 held for 21.961 [s] past expiry, released at: 0x1865d0e 0x1b10871 "
    "/opt/scylladb/libreloc/libc.so.6+0x72c41 (BuildId: be6abbc749aa2d7e7d0a76323eafe2ed3a65658a)\n"
    "Backtrace:\n"
    "[Backtrace #0]\n"
    "void seastar::backtrace<seastar::current_backtrace_tasklocal()::$_0>(seastar::current_backtrace_tasklocal()::$_0&&, "
    "bool) at ././seastar/include/seastar/util/backtrace.hh:86\n"
    " (inlined by) seastar::current_backtrace_tasklocal() at ././seastar/src/util/backtrace.cc:89\n"
    "seastar::current_tasktrace() at ././seastar/src/util/backtrace.cc:126\n"
    "locator::version_tracker::~version_tracker() at ./locator/token_metadata.cc:1228\n"
    " (inlined by) void std::destroy_at<locator::version_tracker>(locator::version_tracker*) at "
    "/usr/include/c++/16/bits/stl_construct.h:88\n"
    "{holder} at ./service/storage_proxy.cc:{line}\n"
    "seastar::reactor::run_tasks(seastar::reactor::task_queue&) at ./seastar/src/core/reactor.cc:2600\n"
)
SHARD_ZERO_START = (
    "seastar::app_template::run(int, char**, std::function<seastar::future<int> ()>&&) at app-template.cc:189\n"
    "scylla_main(int, char**) at ./main.cc:2420\n"
    "main at ./main.cc:2500\n"
    "__libc_start_main@GLIBC_2.2.5 at ??:0\n"
    "_start at ??:0\n"
)
OTHER_SHARD_START = (
    "seastar::smp::configure(seastar::smp_options const&, seastar::reactor_options const&) at smp.cc:400\n"
    "start_thread at ??:0\n"
    "clone at ??:0\n"
)
WRITE_HANDLER = "service::abstract_write_response_handler::timeout_cb()"
REMOTE_WRITE = "seastar::future<void> service::storage_proxy::remote::handle_write(seastar::rpc::client_info const&)"


def stall(holder: str = WRITE_HANDLER, node: int = 2, shard: int = 5, line: int = 100, start: str = OTHER_SHARD_START):
    return STALL_HEADER.format(node=node, shard=shard, holder=holder, line=line) + start


CORE_HEADER = (
    "(CoreDumpEvent Severity.ERROR) period_type=one-time event_id={event_id} {nemesis}"
    "node=Node longevity-200k-db-node-9ffdb400-0-4 [192.0.2.10 | 192.0.2.36] (Type: z3-highmem-8) (rack: RACK0)\n"
    "executable=/opt/scylladb/libexec/scylla executable_version=2027.1.0\n"
)
CORE_STACK = (
    "corefile_url=https://storage.cloud.google.com/scylla-sct-coredumps/core.scylla.102.{pid}.zst\n"
    "backtrace=           PID: {pid} (scylla)\n"
    "        Signal: 6 (ABRT)\n"
    "     Timestamp: Sat 2026-12-05 08:43:20 UTC (5min ago)\n"
    "  Command Line: /usr/bin/scylla --blocked-reactor-notify-ms 25 {options}\n"
    "                Stack trace of thread 4946:\n"
    "                #0  0x0000000043f2611c __pthread_kill_implementation (libc.so.6 + 0x7411c)\n"
    "                #1  0x0000000043eb3818 abort (libc.so.6 + 0x1818)\n"
    "                #2  0x0000000001ae565a _ZN7seastar17on_internal_errorERNS_6loggerE (scylla + 0x18e565a)\n"
    "                #3  0x0000000006b0f5fe {frame} (scylla + 0x690f5fe)\n"
    "                Stack trace of thread 4949:\n"
    "                #0  0x000000000180e1b9 _ZN7seastar6memory10small_pool10deallocateEPv (scylla + 0x160e1b9)\n"
)


def coredump(nemesis: str = "", stack: bool = True, frame: str = "_ZN9row_cache16external_updater7prepareEv",
             pid: int = 4943, options: str = "", event_id: str = "0a59cc15-ca39-4f75-b428-ccd438f29b55") -> str:
    header = CORE_HEADER.format(event_id=event_id, nemesis=f"during_nemesis={nemesis} " if nemesis else "")
    return header + (CORE_STACK.format(pid=pid, options=options, frame=frame) if stack else "")


PYTHON_TRACEBACK = (
    "(DisruptionEvent Severity.ERROR) period_type=end event_id=b5455f84-32a8-4dba-b986-f7d054aedb18 duration=3h4m3s: "
    "nemesis_name=AbortRepairMonkey target_node=Node longevity-200k-db-node-9ffdb400-0-3 errors=Wait for: timeout\n"
    "Traceback (most recent call last):\n"
    '  File "/home/ubuntu/scylla-cluster-tests/sdcm/wait.py", line 71, in wait_for\n'
    "    res = retry(func, **kwargs)\n"
    '  File "/home/ubuntu/scylla-cluster-tests/sdcm/mgmt/cli.py", line {line}, in {function}\n'
    "    return wait.wait_for(\n"
    "tenacity.RetryError: RetryError[<Future at 0x7b3bf01cb0d0 state=finished returned bool>]\n"
)


def test_the_header_gives_the_class_and_the_subtype():
    text = normalize(stall()).text

    assert text.startswith("DatabaseLogEvent TOPOLOGY_BARRIER_STALL ")


def test_a_decoded_backtrace_gives_its_function_names_without_the_skipped_frames():
    text = normalize(stall()).text

    assert text.endswith("| locator version tracker version tracker | service abstract write response handler timeout cb")
    assert "seastar backtrace" not in text
    assert "current tasktrace" not in text
    assert "reactor" not in text
    assert "std destroy at" not in text
    assert "storage_proxy.cc" not in text


def test_one_stall_has_one_fingerprint_on_every_node_and_shard():
    on_shard_five = normalize(stall(node=2, shard=5, line=100))
    on_shard_zero = normalize(stall(node=7, shard=0, line=100, start=SHARD_ZERO_START))

    assert on_shard_five.fingerprint == on_shard_zero.fingerprint
    assert on_shard_five.text == on_shard_zero.text


def test_two_holders_have_two_fingerprints():
    assert normalize(stall(holder=WRITE_HANDLER)).fingerprint != normalize(stall(holder=REMOTE_WRITE)).fingerprint


def test_a_line_number_is_not_part_of_the_fingerprint():
    assert normalize(stall(line=100)).fingerprint == normalize(stall(line=999)).fingerprint


def test_a_coredump_stack_gives_the_frames_of_the_crashing_thread_only():
    text = normalize(coredump()).text

    assert text == (
        "CoreDumpEvent signal=ABRT | abort | ZN7seastar17on internal errorERNS 6loggerE"
        " | ZN9row cache16external updater7prepareEv"
    )


def test_a_coredump_text_leaves_out_the_coredumpctl_header():
    first = normalize(coredump(nemesis="AddRemoveDcNemesis", pid=4943))
    second = normalize(coredump(pid=8812, options="--abort-on-ebadf 1", event_id="8c080136-a5f1-4059-8ec9-03db88997dbe"))

    assert first.text == second.text
    assert first.fingerprint == second.fingerprint
    assert not first.always_original


def test_two_coredump_stacks_have_two_fingerprints():
    assert normalize(coredump()).fingerprint != normalize(coredump(frame="_ZN13deletable_rowD2Ev")).fingerprint


def test_a_coredump_without_a_stack_is_always_an_original():
    event = normalize(coredump(nemesis="AddRemoveDcNemesis", stack=False))

    assert event.always_original
    assert event.text.startswith("CoreDumpEvent during_nemesis=AddRemoveDcNemesis NODE")


def test_a_coredump_stack_without_symbols_counts_as_no_stack():
    unsymbolized = coredump().replace("_ZN9row_cache16external_updater7prepareEv", "n/a")
    unsymbolized = unsymbolized.replace("abort (libc", "n/a (libc").replace(
        "_ZN7seastar17on_internal_errorERNS_6loggerE", "n/a")

    assert normalize(unsymbolized).always_original


def test_a_python_traceback_gives_file_and_function_names():
    event = normalize(PYTHON_TRACEBACK.format(line=374, function="wait_for_status"))

    assert event.text.endswith("| wait py wait for | cli py wait for status")
    assert "tenacity.RetryError: RetryError" in event.text
    assert "retry(func" not in event.text
    assert event.fingerprint == normalize(PYTHON_TRACEBACK.format(line=500, function="wait_for_status")).fingerprint
    assert event.fingerprint != normalize(PYTHON_TRACEBACK.format(line=374, function="run_repair")).fingerprint


def test_a_message_without_frames_is_keyed_on_its_class_and_subtype():
    first = normalize("(DatabaseLogEvent Severity.ERROR) type=RUNTIME_ERROR: disk full on /var/lib/scylla")
    second = normalize("(DatabaseLogEvent Severity.ERROR) type=RUNTIME_ERROR: bad_alloc in compaction")

    assert first.fingerprint == second.fingerprint
    assert first.text != second.text
    assert not first.always_original


def test_an_escaped_line_break_separates_lines():
    escaped = stall().replace("\n", "\\n")

    assert normalize(escaped) == normalize(stall())


@pytest.mark.parametrize(
    ("raw", "scrubbed"),
    [
        ("at 2026-12-05T11:22:56.816 done", "at done"),
        ("at 2026-12-05 11:22:56,816+00:00 done", "at done"),
        ("db::commitlog failed", "db::commitlog failed"),
        ("scylla[17592]: started", "started"),
        ("executable_version=2027.1.0", "executable_version=NUM"),
        ("node 192.0.2.36 and 2001:db8:0:0:8:800:200c:417a", "node IP and IP"),
        ("id 0a59cc15-ca39-4f75-b428-ccd438f29b55", "id ID"),
        ("[shard 5:sl:d] token_metadata", "SHARD token_metadata"),
        ("read /var/lib/scylla/data/ks/cf/me-1-big-Data.db", "read me-1-big-Data.db"),
        ("held 0x1865d0e /opt/libc.so.6+0x72c41", "held"),
        ("sstable 3a5c8e40d2f111ef9b5e", "sstable HEX"),
        ("Node longevity-200k-db-node-9ffdb400-0-4 [192.0.2.10 | 192.0.2.36] down", "NODE down"),
    ],
)
def test_scrub_replaces_each_run_specific_value_once(raw, scrubbed):
    assert scrub(raw) == scrubbed


def test_an_empty_message_gives_an_empty_text():
    assert normalize("0x1234 2026-12-05T11:22:56.816").text == ""
