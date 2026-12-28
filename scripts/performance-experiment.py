import argparse
import collections
import difflib
import hashlib
import io
import json
import os
from pathlib import Path
import random
import re
import signal
import subprocess
import time
import urllib.request
import xml.etree.ElementTree as ET
import zipfile


SOURCE_SHA = "5251a1962fb8d77352e13123610a772111b4d132"
PROFILER_SHA = "b76be98d4b8a589e561d4a9b60f2314026d23c28"
PROFILER_VERSION = "1.0.0-alpha-1"
VARIANTS = {
    "baseline": ({}, []),
    "c1-maven": ({"MAVEN_OPTS": "-XX:TieredStopAtLevel=1"}, []),
    "c1-children": (
        {
            "JAVA_TOOL_OPTIONS": "-XX:TieredStopAtLevel=1",
            "MAVEN_OPTS": "-XX:TieredStopAtLevel=4",
        },
        [],
    ),
    "c1-all": ({"JAVA_TOOL_OPTIONS": "-XX:TieredStopAtLevel=1"}, []),
    "reactor-1c": ({}, ["-T1C"]),
    "forks-2": ({}, ["-DforkCount=2"]),
    "parallel-gc": ({"JAVA_TOOL_OPTIONS": "-XX:+UseParallelGC"}, []),
}


def capture(command):
    result = subprocess.run(command, text=True, capture_output=True)
    return (result.stdout + result.stderr).strip()


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def java_processes():
    processes = {}
    for line in capture(["jps", "-lv"]).splitlines():
        fields = line.split(" ", 1)
        if len(fields) == 2 and fields[0].isdigit() and "sun.tools.jps.Jps" not in fields[1]:
            processes[int(fields[0])] = fields[1]
    return processes


def tests(root, started):
    totals = collections.Counter()
    suites = []
    for directory in ("surefire-reports", "failsafe-reports"):
        for report in sorted(root.glob(f"**/target/{directory}/TEST-*.xml")):
            if report.stat().st_mtime < started:
                continue
            suite = ET.parse(report).getroot()
            counts = {key: int(suite.get(key, "0")) for key in ("tests", "failures", "errors", "skipped")}
            totals.update(counts)
            suites.append({"path": str(report.relative_to(root)), **counts})
    identities = "\n".join(f"{row['path']}:{row['tests']}" for row in suites)
    return {
        **dict(totals),
        "suites": len(suites),
        "suiteCountSha256": hashlib.sha256(identities.encode()).hexdigest(),
        "bySuite": suites,
    }


def combine(names):
    environment = {}
    arguments = []
    for name in names.split(","):
        env, args = VARIANTS[name]
        for key, value in env.items():
            environment[key] = (environment.get(key, "") + " " + value).strip()
        arguments.extend(args)
    return environment, arguments


def measure(root, output, label, names, repository, settings, offline=True, profiled=True):
    destination = output / label
    destination.mkdir()
    environment = os.environ.copy()
    for key in ("MAVEN_OPTS", "JAVA_TOOL_OPTIONS", "JDK_JAVA_OPTIONS", "MAVEN_ARGS"):
        environment.pop(key, None)
    overrides, extra = combine(names)
    environment.update(overrides)
    command = [
        str(root / "mvnw"), "-B", "-ntp", "-V", "-Dstyle.color=never",
        f"-Dmaven.repo.local={repository}",
        f"-Dmvnlens.outputDirectory={destination / 'mvnlens'}",
        f"-Dmvnlens.jfr.settings={settings}",
    ]
    if offline:
        command.append("--offline")
    if not profiled:
        command.append("-Dmvnlens.disabled=true")
    command.extend(extra + ["clean", "verify"])
    before = java_processes()
    started = time.time()
    monotonic = time.perf_counter()
    with (destination / "maven.log").open("w", encoding="utf-8") as log:
        process = subprocess.run(command, cwd=root, env=environment, stdout=log, stderr=subprocess.STDOUT)
    external_seconds = time.perf_counter() - monotonic
    after = java_processes()
    test_results = tests(root, started)
    write_json(destination / "tests.json", test_results)
    measurement = {
        "label": label,
        "variant": names,
        "profiled": profiled,
        "offline": offline,
        "command": command,
        "environmentOverrides": overrides,
        "startEpochSeconds": started,
        "externalWallSeconds": external_seconds,
        "exitCode": process.returncode,
        "tests": {key: value for key, value in test_results.items() if key != "bySuite"},
        "javaProcessesBefore": before,
        "javaProcessesAfter": after,
        "stoppedKotlinDaemonPids": [],
    }
    log_text = (destination / "maven.log").read_text(encoding="utf-8", errors="replace")
    times = re.findall(r"Total time:\s+([0-9.]+)\s+s", log_text)
    if times:
        measurement["loggedMavenSeconds"] = float(times[-1])
    model_path = destination / "mvnlens" / "model.json"
    if model_path.exists():
        model = json.loads(model_path.read_text(encoding="utf-8"))
        measurement["session"] = model.get("session", {})
        measurement["modelEnvironment"] = model.get("environment", {})
        compilation = collections.defaultdict(lambda: {"count": 0, "durationMs": 0})
        for event in model.get("jit", []):
            compiler = "C2" if event.get("level", 0) >= 4 else "C1"
            key = f"{event.get('jvm', 'unknown')}|{compiler}"
            compilation[key]["count"] += 1
            compilation[key]["durationMs"] += event.get("durationMs", 0)
        measurement["dashboardCompilation"] = dict(compilation)
    for pid, command_line in after.items():
        if pid not in before and "org.jetbrains.kotlin.daemon.KotlinCompileDaemon" in command_line:
            os.kill(pid, signal.SIGTERM)
            measurement["stoppedKotlinDaemonPids"].append(pid)
    write_json(destination / "measurement.json", measurement)
    print(
        f"{label}: exit={process.returncode}, wall={external_seconds:.3f}s, "
        f"tests={test_results.get('tests', 0)}, failures={test_results.get('failures', 0)}, "
        f"errors={test_results.get('errors', 0)}",
        flush=True,
    )
    recordings = sorted((destination / "mvnlens").glob("jfr/**/*.jfr"))
    if recordings:
        extractor = Path(__file__).with_name("SummarizeJfr.java")
        result = subprocess.run(
            ["java", str(extractor), *map(str, recordings)],
            capture_output=True, text=True, check=True,
        )
        (destination / "jfr-summary.json").write_text(result.stdout, encoding="utf-8")
    if process.returncode:
        print("\n".join(log_text.splitlines()[-90:]), flush=True)
    if profiled and process.returncode == 0 and not model_path.exists():
        raise RuntimeError(f"No mvn-lens model for successful build {label}")
    return measurement


def add_reactor_dependency(root, output):
    relative = "assertj-tests/assertj-integration-tests/assertj-core-spring-boot/pom.xml"
    pom = root / relative
    before = pom.read_text(encoding="utf-8")
    dependency = (
        "  <dependencies>\n"
        "    <dependency>\n"
        "      <groupId>org.assertj</groupId>\n"
        "      <artifactId>assertj-core</artifactId>\n"
        "      <scope>test</scope>\n"
        "    </dependency>"
    )
    after, count = re.subn(r"(?m)^  <dependencies>$", dependency, before, count=1)
    if count != 1:
        raise RuntimeError("Could not locate the Spring Boot module's direct dependencies")
    ET.fromstring(after)
    pom.write_text(after, encoding="utf-8")
    patch = "".join(difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True),
        fromfile=f"a/{relative}", tofile=f"b/{relative}",
    ))
    (output / "spring-boot-reactor-edge.patch").write_text(patch, encoding="utf-8")
    return {
        "path": relative,
        "originalSha256": hashlib.sha256(before.encode()).hexdigest(),
        "patchedSha256": hashlib.sha256(after.encode()).hexdigest(),
        "reason": "Declare the existing transitive AssertJ test dependency as a reactor ordering edge.",
        "appliedTo": "Every sample in the parallel suite, including its baselines.",
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--block", type=int, required=True)
    parser.add_argument("--suite", choices=["screen", "confirm", "parallel"], default="screen")
    parser.add_argument("--candidate", default="c1-children")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    root = Path.cwd()
    output = args.output.resolve()
    output.mkdir(parents=True)
    source_patches = [add_reactor_dependency(root, output)] if args.suite == "parallel" else []
    repository = Path(os.environ["RUNNER_TEMP"]) / "assertj-benchmark-m2"
    if repository.exists():
        raise RuntimeError("The benchmark requires a fresh, isolated dependency repository")
    repository.mkdir()
    extension = root / ".mvn" / "extensions.xml"
    extension.write_text(
        extension.read_text(encoding="utf-8").replace("0.1.0-SNAPSHOT", PROFILER_VERSION),
        encoding="utf-8",
    )
    url = (
        "https://repo.maven.apache.org/maven2/io/github/mvn-perf/mvn-lens-jfr-control/"
        f"{PROFILER_VERSION}/mvn-lens-jfr-control-{PROFILER_VERSION}.jar"
    )
    settings_artifact = urllib.request.urlopen(url, timeout=60).read()
    with zipfile.ZipFile(io.BytesIO(settings_artifact)) as artifact:
        source_settings = artifact.read("mvnlens.jfc")
    configuration = ET.fromstring(source_settings)
    for setting in configuration.findall("./event[@name='jdk.Compilation']/setting[@name='threshold']"):
        setting.text = "0 ms"
    settings = output / "all-compilations.jfc"
    ET.ElementTree(configuration).write(settings, encoding="utf-8", xml_declaration=True)
    environment = {
        "sourceSha": capture(["git", "rev-parse", "HEAD"]),
        "expectedSourceSha": SOURCE_SHA,
        "harnessSha": os.environ.get("GITHUB_SHA"),
        "profilerVersion": PROFILER_VERSION,
        "profilerSha": PROFILER_SHA,
        "profilerSettingsArtifact": url,
        "profilerSettingsArtifactSha256": hashlib.sha256(settings_artifact).hexdigest(),
        "sourcePatches": source_patches,
        "stockJfcSha256": hashlib.sha256(source_settings).hexdigest(),
        "experimentJfcSha256": hashlib.sha256(settings.read_bytes()).hexdigest(),
        "block": args.block,
        "suite": args.suite,
        "java": capture(["java", "-version"]),
        "cpu": json.loads(capture(["lscpu", "--json"])),
        "memory": capture(["free", "-b"]),
        "os": capture(["uname", "-a"]),
        "runnerImage": os.environ.get("ImageOS"),
        "runnerImageVersion": os.environ.get("ImageVersion"),
        "runId": os.environ.get("GITHUB_RUN_ID"),
        "runAttempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
    }
    if environment["sourceSha"] != SOURCE_SHA:
        raise RuntimeError("Unexpected AssertJ source revision")
    write_json(output / "environment.json", environment)
    results = []
    cold = measure(root, output, "cold", "baseline", repository, settings, offline=False)
    results.append(cold)
    if cold["exitCode"]:
        raise RuntimeError("The cold baseline must pass before comparing optimizations")
    if args.suite == "screen":
        order = [name for name in VARIANTS if name != "baseline"]
        random.Random(20261227 + args.block).shuffle(order)
        order = ["baseline-start", *order, "baseline-end"]
        write_json(output / "order.json", order)
        for label in order:
            variant = "baseline" if label.startswith("baseline-") else label
            results.append(measure(root, output, label, variant, repository, settings))
    else:
        if args.suite == "parallel":
            order = [
                ("baseline", "baseline"),
                ("reactor", "reactor-1c"),
                ("combined", "c1-children,reactor-1c"),
            ]
        else:
            order = [("baseline", "baseline"), ("candidate", args.candidate)]
        if args.block % 2 == 0:
            order.reverse()
        write_json(output / "order.json", order)
        for label, variant in order:
            results.append(measure(root, output, f"profiled-{label}", variant, repository, settings))
        for label, variant in reversed(order):
            results.append(
                measure(root, output, f"unprofiled-{label}", variant, repository, settings, profiled=False)
            )
    write_json(output / "measurements.json", results)
    if any(row["exitCode"] for row in results):
        raise RuntimeError("At least one variant failed; its timing is not a valid optimization result")
    baseline_tests = cold["tests"]
    for result in results:
        if result["tests"] != baseline_tests:
            raise RuntimeError(f"Test coverage/counts changed in {result['label']}")


if __name__ == "__main__":
    main()
