"""Public observation inputs for the Garden-authored loopback corpus."""

import platform
import socket
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timezone
from time import monotonic, sleep

import dns.flags
import dns.message
import dns.rrset

from scripts.network_baseline import write_json

ADDRESS = "127.0.0.1"
ENVIRONMENT = "network-corpus-v1"
LOCATION = "local-loopback"
HEALTH = "health.corpus.test."
TERMINAL = {"completed", "cancelled", "interrupted", "failed"}


def utc():
    return datetime.now(timezone.utc).isoformat()


def api(client, method, path, payload=None):
    response = client.request(method, f"/api/network/{path}", json=payload)
    response.raise_for_status()
    return response.json()


def bind(stack, *, address=ADDRESS, kind=socket.SOCK_STREAM):
    family = socket.AF_INET6 if address == "::1" else socket.AF_INET
    server = stack.enter_context(socket.socket(family, kind))
    server.bind((address, 0))
    server.settimeout(8)
    if kind == socket.SOCK_STREAM:
        server.listen()
    return server


def port(server):
    return server.getsockname()[1]


def confirmed_source(client, address):
    source = api(
        client,
        "POST",
        "sources/previews",
        dict(
            kind="csv",
            name="corpus-addresses",
            environment=ENVIRONMENT,
            location=LOCATION,
            csv=f"address\n{address}\n",
        ),
    )
    return api(client, "POST", "sources", dict(preview_id=source["id"]))


def scoped_request(source, specs):
    return dict(
        environment=ENVIRONMENT, location=LOCATION, source_ids=[source["id"]], endpoints=specs
    )


def endpoint(server, *, protocol="tcp", service=None, dns_name=None):
    return dict(
        address=server.getsockname()[0],
        port=port(server),
        protocol=protocol,
        purpose="service" if service else "endpoint",
        expected_service=service,
        dns_name=dns_name,
    )


def wait_run(client, run_id):
    deadline = monotonic() + 65
    while True:
        run = api(client, "GET", f"runs/{run_id}")
        if run["status"] in TERMINAL:
            return run
        if monotonic() >= deadline:
            raise TimeoutError(f"网络运行 {run_id} 未在预算内结束")
        sleep(0.025)


def start(client, plan):
    return api(client, "POST", "runs", dict(preview_id=plan["id"]))["id"]


def drain_tcp(server):
    count = 0
    server.setblocking(False)
    while True:
        try:
            peer, _ = server.accept()
        except BlockingIOError:
            return count
        peer.close()
        count += 1


def serve_dns(server, answer):
    wire, peer = server.recvfrom(2048)
    query = dns.message.from_wire(wire)
    assert query.question[0].to_text() == f"{HEALTH} IN A"
    assert not query.flags & dns.flags.RD
    if answer:
        reply = dns.message.make_response(query)
        reply.answer.append(dns.rrset.from_text(HEALTH, 30, "IN", "A", ADDRESS))
        server.sendto(reply.to_wire(), peer)
    return dict(received=1, answered=int(answer), question=query.question[0].to_text())


def serve_service(server, selection, wire):
    peer, _ = server.accept()
    with peer:
        peer.settimeout(4)
        if selection == "http":
            request = bytearray()
            while b"\r\n\r\n" not in request:
                chunk = peer.recv(1024)
                assert chunk and len(request) < 4096
                request.extend(chunk)
            assert request.startswith(b"HEAD / HTTP/1.1\r\n")
        peer.sendall(wire)
    return dict(connections=1, declared_bytes=len(wire))


def raw_run(client, output, source, configured, collect_counter, *, closed_port):
    specs = [endpoint(server, **options) for _, server, options in configured if server]
    specs.insert(1, dict(address=ADDRESS, port=closed_port))
    plan = api(client, "POST", "previews", scoped_request(source, specs))
    run = wait_run(client, start(client, plan))
    output["runs"]["main"] = run
    output["platform"]["primary"] = dict(
        plan=plan,
        run_id=run["id"],
        read_back=api(client, "GET", f"runs/{run['id']}") == run,
    )
    by_port = {(item["protocol"], item["port"]): item for item in run["endpoints"]}
    for key, server, spec in configured:
        number = port(server) if server else closed_port
        item = by_port.get((spec.get("protocol", "tcp"), number))
        output["cases"][key] = dict(observation=item, planned=item is not None, port=number)
    collect_counter()


def winsock_refusal_control(target_port):
    results = []
    for seconds in (2, 3):
        with socket.socket() as probe:
            probe.settimeout(seconds)
            started = monotonic()
            try:
                probe.connect((ADDRESS, target_port))
            except TimeoutError:
                result = "timeout"
                error_number = None
            except ConnectionRefusedError as error:
                result = "refused"
                error_number = error.errno
            else:
                result = "connected"
                error_number = None
            results.append(
                dict(
                    timeout_seconds=seconds,
                    seconds=monotonic() - started,
                    result=result,
                    errno=error_number,
                )
            )
    return results


def compare_nmap(binary, output, raw, open_port, closed_port):
    xml = output.resolve() / "nmap-loopback.xml"
    cmd = [
        str(binary.resolve()),
        "-sT",
        "-Pn",
        "-n",
        "-p",
        f"{open_port},{closed_port}",
        "-oX",
        str(xml),
        ADDRESS,
    ]
    version = subprocess.run(
        [cmd[0], "--version"],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    ).stdout.splitlines()[0]
    begin = utc()
    comparison = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    write_json(
        output / "nmap-loopback.json",
        dict(
            tool=version,
            command=cmd,
            returncode=comparison.returncode,
            started_at=begin,
            finished_at=utc(),
            stdout=comparison.stdout,
            stderr=comparison.stderr,
            scope=dict(address=ADDRESS, location=LOCATION, tcp_ports=[open_port, closed_port]),
            garden_run_id=raw["runs"]["main"]["id"],
        ),
    )


def record_layer_disagreement(client, output):
    case = output["cases"]["layer-conflict"]
    item = case["observation"]
    subject = dict(
        schema_version="system-record-v1",
        environment=ENVIRONMENT,
        address=ADDRESS,
        observed_at=utc(),
    )
    own = subject | dict(
        object_id="container-fixture",
        layer="container",
        source="container-fixture-declaration",
        family="Linux",
    )
    host = subject | dict(
        object_id="host-fixture", layer="host", source="host-fixture-declaration", family="Windows"
    )
    path = f"runs/{item['run_id']}/endpoints/{item['position']}/system-records"
    api(client, "POST", path, dict(record=host))
    assessed = api(client, "POST", path, dict(record=own, same_object=True))
    case["observation"] = assessed["endpoints"][item["position"]]
    case["scope_results"] = [
        row["result"] for row in case["observation"]["os_assessment"]["comparisons"]
    ]


def record_sources(client, output, source):
    linux = platform.system() == "Linux"
    response = client.post(
        "/api/network/sources/previews",
        json=dict(
            kind="neighbors",
            environment=ENVIRONMENT,
            name="native-ipv4-neighbors",
        ),
    )
    body = response.json()
    if response.is_success:
        body = api(client, "POST", "sources", dict(preview_id=body["id"]))
        # Count actual entries without copying the runner's unrelated addresses.
        neighbor_count = len(body["entries"])
        neighbor = dict(
            kind=body["kind"],
            captured_at=body["captured_at"],
            imported_at=body["imported_at"],
            count=neighbor_count,
        )
    else:
        neighbor = body
    page = client.get("/network/hosts", params=dict(environment=ENVIRONMENT))
    page.raise_for_status()
    ui_form = 'name="kind" value="neighbors"' in page.text
    output["platform"]["sources"] = dict(
        csv=source,
        neighbors_status=response.status_code,
        neighbor=neighbor,
        ui_neighbor_form=ui_form,
        ui_csv_form='name="kind" value="csv"' in page.text,
        ui_limitation=("本机邻居读取支持 Linux IPv4" in page.text) if not linux else None,
    )


def record_ipv6(client, output):
    with ExitStack() as stack:
        try:
            server = bind(stack, address="::1")
        except OSError as error:
            output["platform"]["ipv6"] = dict(
                status="unverified", errno=error.errno, reason=str(error)
            )
            return
        plan = api(
            client,
            "POST",
            "previews",
            dict(address="::1", port=port(server), environment=ENVIRONMENT, location=LOCATION),
        )
        result = wait_run(client, start(client, plan))
        output["runs"]["ipv6"] = result
        output["platform"]["ipv6"] = dict(
            status=result["endpoints"][0]["state"], received=drain_tcp(server), run_id=result["id"]
        )


def record_cancel(client, output, source):
    with ExitStack() as stack:
        first = bind(stack)
        stalled = bind(stack, kind=socket.SOCK_DGRAM)
        last = bind(stack)
        plan = api(
            client,
            "POST",
            "previews",
            scoped_request(
                source,
                [
                    endpoint(first),
                    endpoint(stalled, protocol="udp", dns_name=HEALTH),
                    endpoint(last),
                ],
            ),
        )
        run_id = start(client, plan)
        packet = serve_dns(stalled, False)
        cancelled = api(client, "POST", f"runs/{run_id}/cancel")
        replay = start(client, plan)
        counters = [drain_tcp(first), packet["received"], drain_tcp(last)]
    output["runs"]["cancel"] = cancelled
    output["platform"]["cancel"] = dict(
        run_id=run_id,
        replay=replay,
        counters=counters,
        status=cancelled["status"],
        reasons=[item["reason"] for item in cancelled["endpoints"]],
        states=[item["state"] for item in cancelled["endpoints"]],
    )
    for i, case in enumerate(("cancel-first", "cancel-in-flight", "cancel-unattempted")):
        output["cases"][case] = dict(
            observation=cancelled["endpoints"][i], planned=True, fixture_received=counters[i]
        )


def collect(client, output, output_dir, nmap):
    source = confirmed_source(client, ADDRESS)
    native_family = {"Darwin": "macOS", "Linux": "Linux", "Windows": "Windows"}[platform.system()]
    with ExitStack() as stack:
        ready = bind(stack)
        excluded = bind(stack)
        dns_ready = bind(stack, kind=socket.SOCK_DGRAM)
        dns_silent = bind(stack, kind=socket.SOCK_DGRAM)
        udp_unselected = bind(stack, kind=socket.SOCK_DGRAM)
        socket_cases = [
            (
                "http-native",
                "http",
                (f"HTTP/1.1 200 OK\r\nServer: CorpusHttp/4.2 ({native_family})\r\n\r\n").encode(),
            ),
            ("ssh-explicit", "ssh", b"SSH-2.0-CorpusSSH_7.8\r\n"),
            ("ssh-hidden", "ssh", b"SSH-2.0-CorpusSSH\r\n"),
            ("layer-conflict", "http", b"HTTP/1.1 200 OK\r\nServer: PodWeb/2.4 (Linux)\r\n\r\n"),
            ("holdout-http", "http", b"HTTP/1.0 204 No Content\r\nServer: AuditEdge/8.1\r\n\r\n"),
            ("holdout-type", "http", b"HTTP-LIKE 200 OK\r\nServer: Generic (Windows)\r\n\r\n"),
            ("holdout-ssh", "ssh", b"Service greeting\r\nSSH-2.0-ReviewSSH_1.5\r\n"),
        ]
        # Reserve a port before releasing it to get a normal local connection refusal.
        released = stack.enter_context(socket.socket())
        released.bind((ADDRESS, 0))
        closed = port(released)
        configured = [
            ("tcp-ready", ready, {}),
            ("tcp-refusal", None, {}),
            ("dns-answer", dns_ready, dict(protocol="udp", dns_name=HEALTH)),
            ("dns-silence", dns_silent, dict(protocol="udp", dns_name=HEALTH)),
            ("udp-no-health", udp_unselected, dict(protocol="udp")),
        ]
        with ThreadPoolExecutor(max_workers=12) as fixtures:
            dns_futures = {
                "dns-answer": fixtures.submit(serve_dns, dns_ready, True),
                "dns-silence": fixtures.submit(serve_dns, dns_silent, False),
            }
            service_futures = {}
            for case, selection, wire in socket_cases:
                server = bind(stack)
                configured.append((case, server, dict(service=selection)))
                service_futures[case] = fixtures.submit(serve_service, server, selection, wire)

            def counters():
                output["cases"]["outside-plan"] = dict(
                    observation=None,
                    planned=False,
                    port=port(excluded),
                    fixture_received=drain_tcp(excluded),
                )
                output["cases"]["tcp-ready"]["fixture_received"] = drain_tcp(ready)
                for case, future in dns_futures.items():
                    output["cases"][case]["fixture"] = future.result(timeout=9)
                    output["cases"][case]["fixture_received"] = output["cases"][case]["fixture"][
                        "received"
                    ]
                for case, future in service_futures.items():
                    output["cases"][case]["fixture"] = future.result(timeout=9)
                    output["cases"][case]["fixture_received"] = output["cases"][case]["fixture"][
                        "connections"
                    ]
                udp_unselected.setblocking(False)
                try:
                    udp_unselected.recvfrom(2048)
                except BlockingIOError:
                    output["cases"]["udp-no-health"]["fixture_received"] = 0
                else:
                    output["cases"]["udp-no-health"]["fixture_received"] = 1

            released.close()
            raw_run(client, output, source, configured, counters, closed_port=closed)
        if platform.system() == "Windows":
            output["platform"]["refusal_control"] = winsock_refusal_control(closed)
        if nmap:
            # Independent optional observer against exactly our existing TCP fixture and release.
            compare_nmap(nmap, output_dir, output, port(ready), closed)
            output["platform"]["nmap_extra_open_connections"] = drain_tcp(ready)

    record_layer_disagreement(client, output)
    record_cancel(client, output, source)
    record_sources(client, output, source)
    record_ipv6(client, output)
